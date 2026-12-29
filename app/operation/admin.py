import asyncio
import warnings
from datetime import UTC, datetime as dt

from sqlalchemy.exc import IntegrityError

from app import notification
from app.db import AsyncSession
from app.db.crud.admin import (
    build_admin_details,
    create_admin,
    find_admins_by_telegram_id,
    get_admin_by_id,
    get_admin_usages,
    get_admins,
    get_admins_count,
    get_admins_simple,
    get_child_admins_count,
    lock_admins,
    remove_admins,
    remove_admins_and_move_users,
    remove_admins_and_users,
    reset_admin_usage,
    update_admin,
)
from app.db.crud.admin_role import get_role
from app.db.crud.bulk import activate_all_disabled_users, disable_all_active_users
from app.db.crud.user import (
    get_admin_users_for_node_sync,
    get_users,
    get_users_count_by_admin,
    lock_admin_quota_row,
    remove_users,
)
from app.db.models import Admin, AdminRole, AdminStatus
from app.models.admin import (
    AdminCreate,
    AdminDetails,
    AdminListQuery,
    AdminModify,
    AdminRemovalOptions,
    AdminSimple,
    AdminSimpleListQuery,
    AdminsResponse,
    AdminsSimpleResponse,
    AdminUsageQuery,
    AdminUsersAction,
    BulkAdminRemove,
    BulkAdminsActionResponse,
    BulkAdminSelection,
    RemoveAdminsResponse,
)
from app.models.admin_role import RoleAccess, RoleFeatures, RoleLimits, RolePermissions
from app.models.stats import USAGE_RECORD_GRANULARITY, Period, UserUsageStatsList
from app.models.user import UserListQuery
from app.node.sync import remove_user as sync_remove_user, remove_users as sync_remove_users, sync_users
from app.operation import BaseOperation
from app.operation.admin_sync import (
    admin_users_sync_blocked,
    sync_admin_users_for_block_transition,
    sync_moved_users,
)
from app.operation.permissions import (
    PermissionDenied,
    apply_role_access,
    enforce_permission,
    get_effective_limits,
    get_scope_admin_id,
    is_admin_in_scope,
    is_scope_all,
    is_within_privileges,
    merge_limits,
)
from app.operation.user import UserOperation
from app.utils.logger import get_logger

logger = get_logger("admin-operation")

_CUSTOM_KEY_SELF_MODIFY_DENIED = "An API key with custom permissions cannot modify its own admin"


def _hide_webhook(details: AdminDetails, viewer: AdminDetails) -> AdminDetails:
    """A Discord webhook URL is a credential: without `admins.update` an admin may only read their own."""
    if details.id == viewer.id:
        return details
    try:
        enforce_permission(viewer, "admins", "update")
    except PermissionDenied:
        return details.model_copy(update={"discord_webhook": None})
    if not is_admin_in_scope(viewer, "update", details):
        return details.model_copy(update={"discord_webhook": None})
    return details


def _set_limits(limits: RoleLimits | None) -> dict:
    """The limits that are actually set; no overrides and all-null overrides are the same."""
    return limits.model_dump(exclude_none=True) if limits is not None else {}


class AdminOperation(BaseOperation):
    @staticmethod
    def _is_owner_admin(db_admin: Admin) -> bool:
        return db_admin.role_id == 1

    async def _ensure_owner_target_access(self, db_admin: Admin, current_admin: AdminDetails) -> None:
        if not current_admin.is_owner and self._is_owner_admin(db_admin):
            await self.raise_error(message="Owner account is not accessible.", code=403)

    async def _ensure_target_access(
        self, db_admin: Admin, current_admin: AdminDetails, action: str, db: AsyncSession | None = None
    ) -> None:
        """The owner is not accessible, and with scope OWN an admin of someone else does not exist."""
        await self._ensure_owner_target_access(db_admin, current_admin)
        if not is_admin_in_scope(current_admin, action, db_admin):
            await self.raise_error(message="Admin not found", code=404, db=db)

    async def _ensure_extra_action(
        self, db_admin: Admin, current_admin: AdminDetails, action: str, db: AsyncSession | None = None
    ) -> None:
        """Check an action that is part of another request, such as the status in an update."""
        try:
            enforce_permission(current_admin, "admins", action)
        except PermissionDenied as exc:
            await self.raise_error(message=str(exc), code=403, db=db)
        if not is_admin_in_scope(current_admin, action, db_admin):
            await self.raise_error(message=f"Permission denied: admins.{action} (scope: own)", code=403, db=db)

    @staticmethod
    async def _load_role(db: AsyncSession, db_admin: Admin) -> AdminRole | None:
        # Use the eagerly loaded role when present: a lazy load is not allowed in async sessions.
        if "role" in db_admin.__dict__:
            return db_admin.role
        return await get_role(db, db_admin.role_id)

    @staticmethod
    def _is_role_within(
        current_admin: AdminDetails,
        role: AdminRole,
        overrides: RoleLimits | dict | None,
        data_limit: int | None,
    ) -> bool:
        if isinstance(overrides, dict):
            overrides = RoleLimits.model_validate(overrides)
        return is_within_privileges(
            current_admin,
            is_owner=bool(role.is_owner),
            permissions=RolePermissions.model_validate(role.permissions or {}),
            limits=merge_limits(RoleLimits.model_validate(role.limits or {}), overrides),
            features=RoleFeatures.model_validate(role.features or {}),
            access=RoleAccess.model_validate(role.access or {}),
            data_limit=data_limit,
        )

    async def _ensure_manageable_target(self, db: AsyncSession, db_admin: Admin, current_admin: AdminDetails) -> None:
        """A non-owner admin may only change admins that hold no more privileges than it does."""
        if current_admin.is_owner or (current_admin.id is not None and db_admin.id == current_admin.id):
            return
        role = await self._load_role(db, db_admin)
        if role is None or not self._is_role_within(
            current_admin, role, db_admin.permission_overrides, db_admin.data_limit
        ):
            await self.raise_error(
                message="You're not allowed to manage an admin with more privileges than yours.", code=403, db=db
            )

    async def _ensure_assignable(
        self,
        db: AsyncSession,
        current_admin: AdminDetails,
        role_id: int,
        overrides: RoleLimits | dict | None,
        data_limit: int | None,
    ) -> None:
        """A non-owner admin may only give a role, limits and data limit that it holds itself."""
        if current_admin.is_owner:
            return
        role = await get_role(db, role_id)
        if role is None:
            await self.raise_error(message="Role not found", code=404, db=db)
        if not self._is_role_within(current_admin, role, overrides, data_limit):
            await self.raise_error(
                message="You're not allowed to grant more privileges than your own.", code=403, db=db
            )

    async def _ensure_role_allowed(self, db: AsyncSession, current_admin: AdminDetails, role_id: int) -> None:
        if not apply_role_access(current_admin, [role_id]):
            await self.raise_error(message="You're not allowed to assign this role.", code=403, db=db)

    async def _ensure_parent(
        self, db: AsyncSession, current_admin: AdminDetails, parent_id: int | None, admin_id: int | None = None
    ) -> None:
        """Only the owner decides which admin another admin belongs to."""
        if not current_admin.is_owner:
            await self.raise_error(
                message="Only the owner can change which admin this admin belongs to.", code=403, db=db
            )
        if parent_id is None:
            return
        if parent_id == admin_id:
            await self.raise_error(message="An admin cannot belong to itself.", code=400, db=db)
        if await get_admin_by_id(db, parent_id, load_users=False, load_usage_logs=False) is None:
            await self.raise_error(message="Parent admin not found", code=404, db=db)

    async def _enforce_admins_quota(self, db: AsyncSession, admin: AdminDetails) -> None:
        if admin.is_owner:
            return
        max_admins = get_effective_limits(admin).max_admins
        if max_admins is None:
            return
        await lock_admin_quota_row(db, admin.id)
        if await get_child_admins_count(db, admin.id) >= max_admins:
            await self.raise_error(message=f"Admin limit reached ({max_admins})", code=400, db=db)

    async def create_admin(self, db: AsyncSession, new_admin: AdminCreate, admin: AdminDetails) -> AdminDetails:
        """Create a new admin."""
        if new_admin.role_id == 1:
            await self.raise_error(
                message="Owner role cannot be assigned via this endpoint. Use the setup flow.", code=403
            )

        await self._ensure_assignable(
            db, admin, new_admin.role_id, new_admin.permission_overrides, new_admin.data_limit
        )
        await self._ensure_role_allowed(db, admin, new_admin.role_id)

        # A new admin belongs to its creator, unless the owner chooses another one (0 for none).
        parent_id = admin.id if new_admin.parent_id is None else new_admin.parent_id or None
        if parent_id != admin.id:
            await self._ensure_parent(db, admin, parent_id)

        if new_admin.telegram_id is not None:
            existing_admins = await find_admins_by_telegram_id(db, new_admin.telegram_id, limit=1)
            if existing_admins:
                await self.raise_error(message="Telegram ID is already assigned to another admin.", code=409, db=db)

        await self._enforce_admins_quota(db, admin)

        try:
            db_admin = await create_admin(db, new_admin.model_copy(update={"parent_id": parent_id}))
        except IntegrityError:
            await self.raise_error(message="Admin already exists", code=409, db=db)

        logger.info(f'New admin "{db_admin.username}" with id "{db_admin.id}" added by admin "{admin.username}"')
        new_admin_details = build_admin_details(db_admin, include_loaded_metrics=True)
        asyncio.create_task(notification.create_admin(new_admin_details, admin.username))
        return db_admin

    async def modify_admin(
        self, db: AsyncSession, username: str, modified_admin: AdminModify, current_admin: AdminDetails
    ) -> AdminDetails:
        warnings.warn(
            "modify_admin(username, ...) is deprecated. Use modify_admin_by_id(admin_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_admin = await self.get_validated_admin(db, username=username)
        await self._ensure_target_access(db_admin, current_admin, "update")
        return await self._modify_admin(db, db_admin, modified_admin, current_admin)

    async def _modify_admin(
        self, db: AsyncSession, db_admin: Admin, modified_admin: AdminModify, current_admin: AdminDetails
    ) -> AdminDetails:
        """Modify an existing admin's details."""
        # Owner can only be modified by themselves via normal routes.
        is_owner_target = self._is_owner_admin(db_admin)
        is_self = current_admin.id is not None and db_admin.id == current_admin.id

        # The admin holds more than this key does: setting its password or Telegram ID would hand over the rest.
        if is_self and current_admin.custom_api_key_id is not None:
            await self.raise_error(message=_CUSTOM_KEY_SELF_MODIFY_DENIED, code=403, db=db)

        if is_owner_target and not is_self:
            await self.raise_error(message="Owner cannot be modified via this endpoint. Use the setup flow.", code=403)

        if modified_admin.role_id == 1 and not (is_owner_target and is_self and db_admin.role_id == 1):
            await self.raise_error(
                message="Owner role cannot be assigned via this endpoint. Use the setup flow.", code=403
            )

        if is_owner_target and modified_admin.role_id is not None and modified_admin.role_id != db_admin.role_id:
            await self.raise_error(
                message="Owner role cannot be changed via this endpoint. Use the setup flow.", code=403
            )

        if (
            not current_admin.is_owner
            and is_self
            and modified_admin.role_id is not None
            and modified_admin.role_id != db_admin.role_id
        ):
            await self.raise_error(message="You're not allowed to change your own role.", code=403)

        if (
            not current_admin.is_owner
            and is_self
            and modified_admin.status is not None
            and modified_admin.status == AdminStatus.disabled
        ):
            await self.raise_error(message="You're not allowed to disable your own account.", code=403)

        # A limited admin must not be able to lift its own quota or role limits.
        if not current_admin.is_owner and is_self:
            new_overrides = modified_admin.permission_overrides
            # The dashboard always sends the overrides object, with nulls when none are set, while
            # an admin without overrides has None: compare the values that are actually set.
            if new_overrides is not None and _set_limits(new_overrides) != _set_limits(
                current_admin.permission_overrides
            ):
                await self.raise_error(message="You're not allowed to change your own limits.", code=403)
            if modified_admin.data_limit is not None and (modified_admin.data_limit or 0) != (
                current_admin.data_limit or 0
            ):
                await self.raise_error(message="You're not allowed to change your own data limit.", code=403)

        if not current_admin.is_owner and not is_self:
            # The admin as it is now, then as it would be after this change.
            await self._ensure_manageable_target(db, db_admin, current_admin)
            await self._ensure_assignable(
                db,
                current_admin,
                modified_admin.role_id if modified_admin.role_id is not None else db_admin.role_id,
                modified_admin.permission_overrides
                if modified_admin.permission_overrides is not None
                else db_admin.permission_overrides,
                modified_admin.data_limit if modified_admin.data_limit is not None else db_admin.data_limit,
            )

            if modified_admin.role_id is not None and modified_admin.role_id != db_admin.role_id:
                await self._ensure_role_allowed(db, current_admin, modified_admin.role_id)

        if modified_admin.status is not None and modified_admin.status != db_admin.status:
            await self._ensure_extra_action(db_admin, current_admin, "set_status", db=db)

        if modified_admin.parent_id is not None and (modified_admin.parent_id or None) != db_admin.parent_id:
            if is_owner_target:
                await self.raise_error(message="The owner cannot belong to another admin.", code=400, db=db)
            await self._ensure_parent(db, current_admin, modified_admin.parent_id or None, db_admin.id)

        if modified_admin.telegram_id:
            existing_admins = await find_admins_by_telegram_id(
                db, modified_admin.telegram_id, exclude_admin_id=db_admin.id, limit=1
            )
            if existing_admins:
                await self.raise_error(message="Telegram ID is already assigned to another admin.", code=409, db=db)

        old_users_sync_blocked = await admin_users_sync_blocked(db_admin)
        db_admin = await update_admin(db, db_admin, modified_admin)

        # Sync users to nodes if this admin's role/status starts or stops blocking user sync.
        await sync_admin_users_for_block_transition(db, db_admin, old_users_sync_blocked)

        logger.info(f'Admin "{db_admin.username}" with id "{db_admin.id}" modified by admin "{current_admin.username}"')

        modified_admin_details = build_admin_details(db_admin, include_loaded_metrics=True)
        asyncio.create_task(notification.modify_admin(modified_admin_details, current_admin.username))
        return modified_admin_details

    async def modify_admin_by_id(
        self, db: AsyncSession, admin_id: int, modified_admin: AdminModify, current_admin: AdminDetails
    ) -> AdminDetails:
        db_admin = await self.get_validated_admin_by_id(db, admin_id)
        await self._ensure_target_access(db_admin, current_admin, "update")
        return await self._modify_admin(db, db_admin, modified_admin, current_admin)

    async def remove_admin(
        self,
        db: AsyncSession,
        username: str,
        current_admin: AdminDetails | None = None,
        options: AdminRemovalOptions | None = None,
    ):
        warnings.warn(
            "remove_admin(username, ...) is deprecated. Use remove_admin_by_id(admin_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_admin = await self.get_validated_admin(db, username=username)
        if current_admin is not None:
            await self._ensure_target_access(db_admin, current_admin, "delete")
        await self._remove_admins(db, [db_admin.id], options or AdminRemovalOptions(), current_admin)

    async def remove_admin_by_id(
        self,
        db: AsyncSession,
        admin_id: int,
        current_admin: AdminDetails | None = None,
        options: AdminRemovalOptions | None = None,
    ):
        # The admin's users are handled with bulk statements, so they are not loaded here.
        db_admin = await get_admin_by_id(db, admin_id, load_users=False, load_usage_logs=False)
        if not db_admin:
            await self.raise_error(message="Admin not found", code=404)
        if current_admin is not None:
            await self._ensure_target_access(db_admin, current_admin, "delete")
        await self._remove_admins(db, [db_admin.id], options or AdminRemovalOptions(), current_admin)

    async def _ensure_can_move_users(
        self, db: AsyncSession, db_admins: list[Admin], target: Admin, current_admin: AdminDetails, *, disable: bool
    ) -> None:
        """The users belong to someone else, so moving and disabling them needs those permissions on all users.

        With scope OWN they may only move between the admin itself and its own admins, within max_users.
        """
        among_own = all(current_admin.id in (db_admin.id, db_admin.parent_id) for db_admin in (*db_admins, target))
        for action in ("set_owner", "update") if disable else ("set_owner",):
            if is_scope_all(current_admin, "users", action):
                continue
            if not among_own or get_scope_admin_id(current_admin, "users", action) is None:
                await self.raise_error(message=f"Permission denied: users.{action} (scope: all)", code=403, db=db)

        if is_scope_all(current_admin, "users", "set_owner"):
            return
        max_users = get_effective_limits(build_admin_details(target)).max_users
        if max_users is None:
            return
        users_count = await get_users_count_by_admin(db, target.id)
        for db_admin in db_admins:
            users_count += await get_users_count_by_admin(db, db_admin.id)
        if users_count > max_users:
            await self.raise_error(
                message=f'Admin "{target.username}" would exceed its user limit ({max_users})', code=400, db=db
            )

    async def _ensure_no_users_left(
        self, db: AsyncSession, db_admins: list[Admin], current_admin: AdminDetails
    ) -> None:
        """Users without an owner count for nobody's limits, so with scope OWN an admin cannot leave them behind."""
        if get_scope_admin_id(current_admin, "admins", "delete") is None:
            return
        for db_admin in db_admins:
            if await get_users_count_by_admin(db, db_admin.id):
                await self.raise_error(
                    message=f'Move or delete the users of admin "{db_admin.username}" first.', code=400, db=db
                )

    async def _remove_admins(
        self,
        db: AsyncSession,
        admin_ids: list[int],
        options: AdminRemovalOptions,
        current_admin: AdminDetails | None = None,
    ) -> int:
        """Delete admins and apply options.users_action to their users. Returns the number of affected users."""
        if not admin_ids:
            return 0
        moves_users = options.users_action == AdminUsersAction.transfer
        if moves_users and options.transfer_to in admin_ids:
            await self.raise_error(message="Users cannot be moved to an admin that is being deleted", code=400)

        locked = await lock_admins(db, [*admin_ids, options.transfer_to] if moves_users else admin_ids)
        # Checked on the locked rows: an admin may have been deleted or have got another role a moment ago.
        db_admins = [locked[admin_id] for admin_id in admin_ids if admin_id in locked]
        if len(db_admins) != len(admin_ids):
            await self.raise_error(message="Admin not found", code=404, db=db)
        if any(self._is_owner_admin(db_admin) for db_admin in db_admins):
            await self.raise_error(
                message="Owner cannot be deleted via this endpoint. Use the setup flow.", code=403, db=db
            )
        if current_admin is not None:
            for db_admin in db_admins:
                await self._ensure_target_access(db_admin, current_admin, "delete", db=db)
                await self._ensure_manageable_target(db, db_admin, current_admin)
                if options.users_action == AdminUsersAction.delete:
                    await self._ensure_extra_action(db_admin, current_admin, "delete_users", db=db)
            if options.users_action == AdminUsersAction.keep:
                await self._ensure_no_users_left(db, db_admins, current_admin)

        usernames = [db_admin.username for db_admin in db_admins]
        by_note = f' by admin "{current_admin.username}"' if current_admin else ""
        users_note = ""
        users_count = 0
        if moves_users:
            target = locked.get(options.transfer_to)
            if target is None:
                await self.raise_error(message="The admin that receives the users was not found", code=404, db=db)
            if current_admin is not None:
                await self._ensure_owner_target_access(target, current_admin)
                await self._ensure_can_move_users(db, db_admins, target, current_admin, disable=options.disable_users)
            # Which users the nodes serve now decides who must be added or removed after the move.
            blocked = {admin_id: await admin_users_sync_blocked(db_admin) for admin_id, db_admin in locked.items()}
            users_note = f'moved to admin "{target.username}"' + (" and disabled" if options.disable_users else "")
            moved = await remove_admins_and_move_users(
                db, admin_ids, options.transfer_to, disable_users=options.disable_users
            )
            await sync_moved_users(db, target, moved, blocked)
            users_count = moved.count
        elif options.users_action == AdminUsersAction.delete:
            users_count, served = await remove_admins_and_users(db, admin_ids)
            await sync_remove_users(served)
            users_note = "deleted"
        else:
            await remove_admins(db, admin_ids)

        for username in usernames:
            logger.info(f'Admin "{username}" deleted{by_note}')
            if current_admin:
                asyncio.create_task(notification.remove_admin(username, current_admin.username))
        if users_count:
            logger.info(f"{users_count} users of {', '.join(usernames)} were {users_note}{by_note}")
        return users_count

    async def get_admins(self, db: AsyncSession, query: AdminListQuery, admin: AdminDetails) -> AdminsResponse:
        """Retrieve a list of admins with optional filters and pagination."""
        admins, total, active, disabled, limited = await get_admins(
            db,
            query,
            return_with_count=True,
            compact=True,
            include_owner=admin.is_owner,
            scope_admin_id=get_scope_admin_id(admin, "admins", "read"),
        )
        admins = [_hide_webhook(listed, admin) for listed in admins]
        return AdminsResponse(admins=admins, total=total, active=active, disabled=disabled, limited=limited)

    async def get_admins_simple(
        self, db: AsyncSession, query: AdminSimpleListQuery, admin: AdminDetails
    ) -> AdminsSimpleResponse:
        """Get lightweight admin list with only id and username."""
        rows, total = await get_admins_simple(
            db=db,
            query=query,
            include_owner=admin.is_owner,
            scope_admin_id=get_scope_admin_id(admin, "admins", "read_simple"),
        )
        admins = [AdminSimple(id=row[0], username=row[1]) for row in rows]
        return AdminsSimpleResponse(admins=admins, total=total)

    async def get_admins_count(self, db: AsyncSession) -> int:
        return await get_admins_count(db)

    async def disable_all_active_users(self, db: AsyncSession, username: str, admin: AdminDetails):
        warnings.warn(
            "disable_all_active_users(username, ...) is deprecated. Use disable_all_active_users_by_id(admin_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_admin = await self.get_validated_admin(db, username=username)
        await self._ensure_target_access(db_admin, admin, "set_users_status")
        await self._ensure_manageable_target(db, db_admin, admin)
        await self._disable_all_active_users_for_admin(db, db_admin, admin)

    async def _disable_all_active_users_for_admin(self, db: AsyncSession, db_admin: Admin, admin: AdminDetails):
        """Disable all active users under a specific admin."""
        await disable_all_active_users(db=db, admin=db_admin)
        users = await get_admin_users_for_node_sync(db, db_admin.id)
        await sync_users(users)
        logger.info(f'Admin "{db_admin.username}" users has been disabled by admin "{admin.username}"')

    async def disable_all_active_users_by_id(self, db: AsyncSession, admin_id: int, admin: AdminDetails):
        db_admin = await self.get_validated_admin_by_id(db, admin_id)
        await self._ensure_target_access(db_admin, admin, "set_users_status")
        await self._ensure_manageable_target(db, db_admin, admin)
        await self._disable_all_active_users_for_admin(db, db_admin, admin)

    async def activate_all_disabled_users(self, db: AsyncSession, username: str, admin: AdminDetails):
        warnings.warn(
            "activate_all_disabled_users(username, ...) is deprecated. Use activate_all_disabled_users_by_id(admin_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_admin = await self.get_validated_admin(db, username=username)
        await self._ensure_target_access(db_admin, admin, "set_users_status")
        await self._ensure_manageable_target(db, db_admin, admin)
        await self._activate_all_disabled_users_for_admin(db, db_admin, admin)

    async def _activate_all_disabled_users_for_admin(self, db: AsyncSession, db_admin: Admin, admin: AdminDetails):
        """Activate all disabled users under a specific admin."""
        await activate_all_disabled_users(db=db, admin=db_admin)
        users = await get_admin_users_for_node_sync(db, db_admin.id)
        await sync_users(users)
        logger.info(f'Admin "{db_admin.username}" users has been activated by admin "{admin.username}"')

    async def activate_all_disabled_users_by_id(self, db: AsyncSession, admin_id: int, admin: AdminDetails):
        db_admin = await self.get_validated_admin_by_id(db, admin_id)
        await self._ensure_target_access(db_admin, admin, "set_users_status")
        await self._ensure_manageable_target(db, db_admin, admin)
        await self._activate_all_disabled_users_for_admin(db, db_admin, admin)

    async def remove_all_users(self, db: AsyncSession, username: str, admin: AdminDetails) -> int:
        warnings.warn(
            "remove_all_users(username, ...) is deprecated. Use remove_all_users_by_id(admin_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_admin = await self.get_validated_admin(db, username=username)
        await self._ensure_target_access(db_admin, admin, "delete_users")
        await self._ensure_manageable_target(db, db_admin, admin)
        return await self._remove_all_users_for_admin(db, db_admin, admin)

    async def _remove_all_users_for_admin(self, db: AsyncSession, db_admin: Admin, admin: AdminDetails) -> int:
        """Delete all users that belong to the specified admin."""
        users = await get_users(db, query=UserListQuery(), admin=db_admin, load_admin_role=True)
        if not users:
            return 0

        user_operation = UserOperation(self.operator_type)
        serialized_users = [await user_operation.validate_user(user) for user in users]

        await remove_users(db, users)
        for user in serialized_users:
            await sync_remove_user(user)
        asyncio.create_task(notification.bulk_remove_users(serialized_users, admin))

        logger.info(
            f'Admin "{admin.username}" deleted {len(serialized_users)} users belonging to admin "{db_admin.username}"'
        )
        return len(serialized_users)

    async def remove_all_users_by_id(self, db: AsyncSession, admin_id: int, admin: AdminDetails) -> int:
        db_admin = await self.get_validated_admin_by_id(db, admin_id)
        await self._ensure_target_access(db_admin, admin, "delete_users")
        await self._ensure_manageable_target(db, db_admin, admin)
        return await self._remove_all_users_for_admin(db, db_admin, admin)

    async def reset_admin_usage(self, db: AsyncSession, username: str, admin: AdminDetails) -> AdminDetails:
        warnings.warn(
            "reset_admin_usage(username, ...) is deprecated. Use reset_admin_usage_by_id(admin_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_admin = await self.get_validated_admin(db, username=username)
        await self._ensure_target_access(db_admin, admin, "reset_usage")
        await self._ensure_manageable_target(db, db_admin, admin)
        return await self._reset_admin_usage(db, db_admin, admin)

    async def _reset_admin_usage(self, db: AsyncSession, db_admin: Admin, admin: AdminDetails) -> AdminDetails:
        """Reset an admin's traffic usage and log the action."""
        if not admin.is_owner and admin.id is not None and db_admin.id == admin.id:
            await self.raise_error(message="You're not allowed to reset your own usage.", code=403)
        old_status = db_admin.status
        db_admin = await reset_admin_usage(db, db_admin=db_admin)

        # If admin was limited and is now active, re-sync all users to nodes
        if old_status == AdminStatus.limited and db_admin.status == AdminStatus.active:
            await sync_admin_users_for_block_transition(db, db_admin, was_blocked=True)

        logger.info(f'Admin "{db_admin.username}" usage has been reset by admin "{admin.username}"')
        reseted_admin_details = build_admin_details(db_admin, include_loaded_metrics=True)
        asyncio.create_task(notification.admin_usage_reset(reseted_admin_details, admin.username))
        return _hide_webhook(reseted_admin_details, admin)

    async def reset_admin_usage_by_id(self, db: AsyncSession, admin_id: int, admin: AdminDetails) -> AdminDetails:
        db_admin = await self.get_validated_admin_by_id(db, admin_id)
        await self._ensure_target_access(db_admin, admin, "reset_usage")
        await self._ensure_manageable_target(db, db_admin, admin)
        return await self._reset_admin_usage(db, db_admin, admin)

    async def get_admin_usage(
        self, db: AsyncSession, username: str, admin: AdminDetails, query: AdminUsageQuery
    ) -> UserUsageStatsList:
        warnings.warn(
            "get_admin_usage(username, ...) is deprecated. Use get_admin_usage_by_id(admin_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_admin = await self.get_validated_admin(db, username=username)
        await self._ensure_owner_target_access(db_admin, admin)
        return await self._get_admin_usage(
            db,
            db_admin,
            admin,
            start=query.start,
            end=query.end,
            period=query.period,
            node_id=query.node_id,
            group_by_node=query.group_by_node,
        )

    async def _get_admin_usage(
        self,
        db: AsyncSession,
        db_admin: Admin,
        admin: AdminDetails,
        start: dt | None = None,
        end: dt | None = None,
        period: Period = Period.hour,
        node_id: int | None = None,
        group_by_node: bool = False,
    ) -> UserUsageStatsList:
        """Get aggregated usage for an admin's users."""
        start, end = await self.validate_dates(start, end, True, period=period, granularity=USAGE_RECORD_GRANULARITY)

        is_self = db_admin.username == admin.username
        if not is_self:
            # Non-self access requires admins.read permission
            try:
                enforce_permission(admin, "admins", "read")
            except PermissionDenied:
                await self.raise_error(message="You're not allowed", code=403)
            if not is_admin_in_scope(admin, "read", db_admin):
                await self.raise_error(message="Admin not found", code=404)
        else:
            # Self-access: restrict to own data only (no cross-node filtering)
            node_id = None
            group_by_node = False

        return await get_admin_usages(
            db=db,
            admin_id=db_admin.id,
            start=start,
            end=end,
            period=period,
            node_id=node_id,
            group_by_node=group_by_node,
        )

    async def get_admin_usage_by_id(
        self, db: AsyncSession, admin_id: int, admin: AdminDetails, query: AdminUsageQuery
    ) -> UserUsageStatsList:
        db_admin = await self.get_validated_admin_by_id(db, admin_id)
        await self._ensure_owner_target_access(db_admin, admin)
        return await self._get_admin_usage(
            db,
            db_admin,
            admin,
            start=query.start,
            end=query.end,
            period=query.period,
            node_id=query.node_id,
            group_by_node=query.group_by_node,
        )

    async def bulk_remove_admins(
        self, db: AsyncSession, bulk_admins: BulkAdminRemove, admin: AdminDetails
    ) -> RemoveAdminsResponse:
        """Remove multiple admins by ID, applying users_action to their users."""
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, admin, "delete")
        usernames = [a.username for a in db_admins]
        users_count = await self._remove_admins(db, [db_admin.id for db_admin in db_admins], bulk_admins, admin)
        return RemoveAdminsResponse(
            admins=usernames, count=len(db_admins), users_action=bulk_admins.users_action, users_count=users_count
        )

    @staticmethod
    def _build_bulk_action_response(admins: list) -> BulkAdminsActionResponse:
        usernames = [a.username for a in admins]
        return BulkAdminsActionResponse(admins=usernames, count=len(usernames))

    async def _get_validated_bulk_admins(
        self, db: AsyncSession, ids: list[int] | set[int], current_admin: AdminDetails, action: str
    ) -> list[Admin]:
        if not ids:
            return []

        ids_list = list(ids)

        admins = await get_admins(db, AdminListQuery(ids=ids_list, limit=len(ids_list)))

        # Verify every requested ID was found (mirrors the 404 in get_validated_admin_by_id)
        found_ids = {a.id for a in admins}
        missing = set(ids_list) - found_ids
        if missing:
            await self.raise_error(message="Admin not found", code=404)

        for db_admin in admins:
            await self._ensure_target_access(db_admin, current_admin, action)
        # Every bulk action changes the selected admins: check all of them before touching any.
        for db_admin in admins:
            await self._ensure_manageable_target(db, db_admin, current_admin)

        return admins

    async def bulk_set_admins_disabled(
        self, db: AsyncSession, bulk_admins: BulkAdminSelection, current_admin: AdminDetails, *, is_disabled: bool
    ) -> BulkAdminsActionResponse:
        """Enable or disable selected admins in bulk."""
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, current_admin, "set_status")
        target_status = AdminStatus.disabled if is_disabled else AdminStatus.active

        for db_admin in db_admins:
            if is_disabled and db_admin.username == current_admin.username:
                await self.raise_error(message="You're not allowed to disable your own account.", code=403)

        admins_to_update = [a for a in db_admins if a.status != target_status]
        old_sync_blocked = {a.id: await admin_users_sync_blocked(a) for a in admins_to_update}
        for db_admin in admins_to_update:
            db_admin.status = target_status
            db_admin.last_status_change = dt.now(UTC)
        await db.commit()

        for db_admin in admins_to_update:
            await sync_admin_users_for_block_transition(db, db_admin, old_sync_blocked[db_admin.id])
            modified_admin = build_admin_details(db_admin, include_loaded_metrics=True)
            asyncio.create_task(notification.modify_admin(modified_admin, current_admin.username))
            logger.info(
                f'Admin "{db_admin.username}" bulk {"disabled" if is_disabled else "enabled"} by admin "{current_admin.username}"'
            )

        return self._build_bulk_action_response(admins_to_update)

    async def bulk_reset_admins_usage(
        self, db: AsyncSession, bulk_admins: BulkAdminSelection, admin: AdminDetails
    ) -> BulkAdminsActionResponse:
        """Reset usage for selected admins by ID."""
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, admin, "reset_usage")
        if not admin.is_owner and admin.id is not None and any(db_admin.id == admin.id for db_admin in db_admins):
            await self.raise_error(message="You're not allowed to reset your own usage.", code=403)
        for db_admin in db_admins:
            old_users_sync_blocked = await admin_users_sync_blocked(db_admin)
            db_admin = await reset_admin_usage(db, db_admin=db_admin)
            await sync_admin_users_for_block_transition(db, db_admin, old_users_sync_blocked)
            reseted_admin = build_admin_details(db_admin, include_loaded_metrics=True)
            asyncio.create_task(notification.admin_usage_reset(reseted_admin, admin.username))
            logger.info(f'Admin "{db_admin.username}" usage has been reset by admin "{admin.username}"')
        return self._build_bulk_action_response(db_admins)

    async def bulk_disable_all_active_users_for_admins(
        self, db: AsyncSession, bulk_admins: BulkAdminSelection, admin: AdminDetails
    ) -> BulkAdminsActionResponse:
        """Disable all active users under selected admins."""
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, admin, "set_users_status")
        for db_admin in db_admins:
            await self._disable_all_active_users_for_admin(db, db_admin, admin)
        return self._build_bulk_action_response(db_admins)

    async def bulk_activate_all_disabled_users_for_admins(
        self, db: AsyncSession, bulk_admins: BulkAdminSelection, admin: AdminDetails
    ) -> BulkAdminsActionResponse:
        """Activate all disabled users under selected admins."""
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, admin, "set_users_status")
        for db_admin in db_admins:
            await self._activate_all_disabled_users_for_admin(db, db_admin, admin)
        return self._build_bulk_action_response(db_admins)

    async def bulk_remove_all_users_for_admins(
        self, db: AsyncSession, bulk_admins: BulkAdminSelection, admin: AdminDetails
    ) -> BulkAdminsActionResponse:
        """Remove all users under selected admins."""
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, admin, "delete_users")
        for db_admin in db_admins:
            await self._remove_all_users_for_admin(db, db_admin, admin)
        return self._build_bulk_action_response(db_admins)
