import asyncio
import warnings
from datetime import datetime as dt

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
    remove_admins_with_users,
    reset_admin_usage,
    update_admin,
)
from app.db.crud.bulk import activate_all_disabled_users, disable_all_active_users
from app.db.crud.user import get_admin_users_for_node_sync, get_users, remove_users
from app.db.models import Admin, AdminStatus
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
from app.models.admin_role import RoleLimits
from app.models.stats import USAGE_RECORD_GRANULARITY, Period, UserUsageStatsList
from app.models.user import UserListQuery
from app.node.sync import remove_user as sync_remove_user, remove_users as sync_remove_users, sync_users
from app.operation import BaseOperation
from app.operation.admin_sync import (
    admin_users_sync_blocked,
    sync_admin_users_for_block_transition,
    sync_transferred_users,
)
from app.operation.permissions import PermissionDenied, enforce_permission, is_scope_all
from app.operation.user import UserOperation
from app.utils.logger import get_logger

logger = get_logger("admin-operation")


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

    async def create_admin(self, db: AsyncSession, new_admin: AdminCreate, admin: AdminDetails) -> AdminDetails:
        """Create a new admin."""
        if new_admin.role_id == 1:
            await self.raise_error(
                message="Owner role cannot be assigned via this endpoint. Use the setup flow.", code=403
            )

        if new_admin.telegram_id is not None:
            existing_admins = await find_admins_by_telegram_id(db, new_admin.telegram_id, limit=1)
            if existing_admins:
                await self.raise_error(message="Telegram ID is already assigned to another admin.", code=409, db=db)

        try:
            db_admin = await create_admin(db, new_admin)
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
        await self._ensure_owner_target_access(db_admin, current_admin)
        return await self._modify_admin(db, db_admin, modified_admin, current_admin)

    async def _modify_admin(
        self, db: AsyncSession, db_admin: Admin, modified_admin: AdminModify, current_admin: AdminDetails
    ) -> AdminDetails:
        """Modify an existing admin's details."""
        # Owner can only be modified by themselves via normal routes.
        is_owner_target = self._is_owner_admin(db_admin)
        is_self = current_admin.id is not None and db_admin.id == current_admin.id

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
        await self._ensure_owner_target_access(db_admin, current_admin)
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
            await self._ensure_owner_target_access(db_admin, current_admin)
        await self._remove_admins(db, [db_admin], options or AdminRemovalOptions(), current_admin)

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
            await self._ensure_owner_target_access(db_admin, current_admin)
        await self._remove_admins(db, [db_admin], options or AdminRemovalOptions(), current_admin)

    async def _check_users_action_permission(self, current_admin: AdminDetails, action: AdminUsersAction) -> None:
        """Deleting admins needs admins.delete (checked by the route); some users actions need more."""
        if action == AdminUsersAction.transfer:
            # The users belong to another admin, so moving them needs set_owner on all users.
            if not is_scope_all(current_admin, "users", "set_owner"):
                await self.raise_error(message="Permission denied: users.set_owner (scope: all)", code=403)
        elif action == AdminUsersAction.disable:
            # Same permission as disabling all users of an admin.
            try:
                enforce_permission(current_admin, "admins", "update")
            except PermissionDenied as exc:
                await self.raise_error(message=exc.detail, code=403)

    async def _get_transfer_target(
        self, db: AsyncSession, target_id: int, db_admins: list[Admin], current_admin: AdminDetails | None
    ) -> Admin:
        if target_id in {db_admin.id for db_admin in db_admins}:
            await self.raise_error(message="Users cannot be transferred to an admin that is being deleted", code=400)
        target = await get_admin_by_id(db, target_id, load_users=False, load_usage_logs=False)
        if not target:
            await self.raise_error(message="Transfer target admin not found", code=404)
        if current_admin is not None:
            await self._ensure_owner_target_access(target, current_admin)
        return target

    async def _remove_admins(
        self,
        db: AsyncSession,
        db_admins: list[Admin],
        options: AdminRemovalOptions,
        current_admin: AdminDetails | None = None,
    ) -> int:
        """Delete admins and apply options.users_action to their users. Returns the number of affected users."""
        if any(self._is_owner_admin(db_admin) for db_admin in db_admins):
            await self.raise_error(message="Owner cannot be deleted via this endpoint. Use the setup flow.", code=403)
        if not db_admins:
            return 0

        action = options.users_action
        if current_admin is not None:
            await self._check_users_action_permission(current_admin, action)

        target = None
        target_was_blocked = False
        sources_blocked: dict[int, bool] = {}
        if action == AdminUsersAction.transfer:
            target = await self._get_transfer_target(db, options.transfer_to, db_admins, current_admin)
            # Node state before the move decides which transferred users must be added or removed.
            target_was_blocked = await admin_users_sync_blocked(target)
            sources_blocked = {db_admin.id: await admin_users_sync_blocked(db_admin) for db_admin in db_admins}

        # Read before the commit, which expires the loaded admins.
        usernames = [db_admin.username for db_admin in db_admins]
        target_username = target.username if target is not None else None

        removal = await remove_admins_with_users(db, [db_admin.id for db_admin in db_admins], action, target)

        # Nodes are updated once the database change is committed.
        if removal.node_removals:
            await sync_remove_users(removal.node_removals)
        if target is not None and removal.transferred_user_ids:
            await sync_transferred_users(db, target, target_was_blocked, sources_blocked, removal.transferred_user_ids)

        by_note = f' by admin "{current_admin.username}"' if current_admin else ""
        for username in usernames:
            logger.info(f'Admin "{username}" deleted{by_note}')
            if current_admin:
                asyncio.create_task(notification.remove_admin(username, current_admin.username))
        if removal.users_count:
            target_note = f' to admin "{target_username}"' if target_username else ""
            logger.info(
                f"Users action '{action.value}' applied to {removal.users_count} users of deleted admin(s) "
                f"{', '.join(usernames)}{target_note}{by_note}"
            )
        return removal.users_count

    async def get_admins(self, db: AsyncSession, query: AdminListQuery, admin: AdminDetails) -> AdminsResponse:
        """Retrieve a list of admins with optional filters and pagination."""
        admins, total, active, disabled, limited = await get_admins(
            db,
            query,
            return_with_count=True,
            compact=True,
            include_owner=admin.is_owner,
        )
        return AdminsResponse(admins=admins, total=total, active=active, disabled=disabled, limited=limited)

    async def get_admins_simple(
        self, db: AsyncSession, query: AdminSimpleListQuery, admin: AdminDetails
    ) -> AdminsSimpleResponse:
        """Get lightweight admin list with only id and username."""
        rows, total = await get_admins_simple(db=db, query=query, include_owner=admin.is_owner)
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
        await self._ensure_owner_target_access(db_admin, admin)
        await self._disable_all_active_users_for_admin(db, db_admin, admin)

    async def _disable_all_active_users_for_admin(self, db: AsyncSession, db_admin: Admin, admin: AdminDetails):
        """Disable all active users under a specific admin."""
        await disable_all_active_users(db=db, admin=db_admin)
        users = await get_admin_users_for_node_sync(db, db_admin.id)
        await sync_users(users)
        logger.info(f'Admin "{db_admin.username}" users has been disabled by admin "{admin.username}"')

    async def disable_all_active_users_by_id(self, db: AsyncSession, admin_id: int, admin: AdminDetails):
        db_admin = await self.get_validated_admin_by_id(db, admin_id)
        await self._ensure_owner_target_access(db_admin, admin)
        await self._disable_all_active_users_for_admin(db, db_admin, admin)

    async def activate_all_disabled_users(self, db: AsyncSession, username: str, admin: AdminDetails):
        warnings.warn(
            "activate_all_disabled_users(username, ...) is deprecated. Use activate_all_disabled_users_by_id(admin_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_admin = await self.get_validated_admin(db, username=username)
        await self._ensure_owner_target_access(db_admin, admin)
        await self._activate_all_disabled_users_for_admin(db, db_admin, admin)

    async def _activate_all_disabled_users_for_admin(self, db: AsyncSession, db_admin: Admin, admin: AdminDetails):
        """Activate all disabled users under a specific admin."""
        await activate_all_disabled_users(db=db, admin=db_admin)
        users = await get_admin_users_for_node_sync(db, db_admin.id)
        await sync_users(users)
        logger.info(f'Admin "{db_admin.username}" users has been activated by admin "{admin.username}"')

    async def activate_all_disabled_users_by_id(self, db: AsyncSession, admin_id: int, admin: AdminDetails):
        db_admin = await self.get_validated_admin_by_id(db, admin_id)
        await self._ensure_owner_target_access(db_admin, admin)
        await self._activate_all_disabled_users_for_admin(db, db_admin, admin)

    async def remove_all_users(self, db: AsyncSession, username: str, admin: AdminDetails) -> int:
        warnings.warn(
            "remove_all_users(username, ...) is deprecated. Use remove_all_users_by_id(admin_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_admin = await self.get_validated_admin(db, username=username)
        await self._ensure_owner_target_access(db_admin, admin)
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
        await self._ensure_owner_target_access(db_admin, admin)
        return await self._remove_all_users_for_admin(db, db_admin, admin)

    async def reset_admin_usage(self, db: AsyncSession, username: str, admin: AdminDetails) -> AdminDetails:
        warnings.warn(
            "reset_admin_usage(username, ...) is deprecated. Use reset_admin_usage_by_id(admin_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_admin = await self.get_validated_admin(db, username=username)
        await self._ensure_owner_target_access(db_admin, admin)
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
        return reseted_admin_details

    async def reset_admin_usage_by_id(self, db: AsyncSession, admin_id: int, admin: AdminDetails) -> AdminDetails:
        db_admin = await self.get_validated_admin_by_id(db, admin_id)
        await self._ensure_owner_target_access(db_admin, admin)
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
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, admin)
        usernames = [a.username for a in db_admins]
        users_count = await self._remove_admins(db, db_admins, bulk_admins, admin)
        return RemoveAdminsResponse(
            admins=usernames, count=len(db_admins), users_action=bulk_admins.users_action, users_count=users_count
        )

    @staticmethod
    def _build_bulk_action_response(admins: list) -> BulkAdminsActionResponse:
        usernames = [a.username for a in admins]
        return BulkAdminsActionResponse(admins=usernames, count=len(usernames))

    async def _get_validated_bulk_admins(
        self, db: AsyncSession, ids: list[int] | set[int], current_admin: AdminDetails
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
            await self._ensure_owner_target_access(db_admin, current_admin)

        return admins

    async def bulk_set_admins_disabled(
        self, db: AsyncSession, bulk_admins: BulkAdminSelection, current_admin: AdminDetails, *, is_disabled: bool
    ) -> BulkAdminsActionResponse:
        """Enable or disable selected admins in bulk."""
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, current_admin)
        target_status = AdminStatus.disabled if is_disabled else AdminStatus.active

        for db_admin in db_admins:
            if is_disabled and db_admin.username == current_admin.username:
                await self.raise_error(message="You're not allowed to disable your own account.", code=403)

        admins_to_update = [a for a in db_admins if a.status != target_status]
        old_sync_blocked = {a.id: await admin_users_sync_blocked(a) for a in admins_to_update}
        for db_admin in admins_to_update:
            db_admin.status = target_status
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
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, admin)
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
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, admin)
        for db_admin in db_admins:
            await self._disable_all_active_users_for_admin(db, db_admin, admin)
        return self._build_bulk_action_response(db_admins)

    async def bulk_activate_all_disabled_users_for_admins(
        self, db: AsyncSession, bulk_admins: BulkAdminSelection, admin: AdminDetails
    ) -> BulkAdminsActionResponse:
        """Activate all disabled users under selected admins."""
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, admin)
        for db_admin in db_admins:
            await self._activate_all_disabled_users_for_admin(db, db_admin, admin)
        return self._build_bulk_action_response(db_admins)

    async def bulk_remove_all_users_for_admins(
        self, db: AsyncSession, bulk_admins: BulkAdminSelection, admin: AdminDetails
    ) -> BulkAdminsActionResponse:
        """Remove all users under selected admins."""
        db_admins = await self._get_validated_bulk_admins(db, bulk_admins.ids, admin)
        for db_admin in db_admins:
            await self._remove_all_users_for_admin(db, db_admin, admin)
        return self._build_bulk_action_response(db_admins)
