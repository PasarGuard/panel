import asyncio
import re
import secrets
import warnings
from collections import Counter
from datetime import UTC, datetime, datetime as dt, timedelta as td
from typing import Literal

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from app import notification
from app.db import AsyncSession
from app.db.crud.admin import get_admin, lock_admins
from app.db.crud.bulk import (
    BulkUserUpdateConflict,
    count_bulk_datalimit_targets,
    count_bulk_expire_targets,
    get_bulk_user_limit_targets,
    reset_all_users_data_usage,
    update_users_datalimit,
    update_users_expire,
)
from app.db.crud.hwid import get_user_hwid_count
from app.db.crud.user import (
    begin_group_edit,
    build_revoked_proxy_settings,
    bulk_reset_user_data_usage,
    bulk_revoke_user_sub,
    bulk_set_owner,
    create_user,
    create_users_bulk,
    get_all_users_usages,
    get_existing_usernames,
    get_expired_users,
    get_user_count_metric_stats,
    get_user_usages,
    get_users,
    get_users_by_ids,
    get_users_by_usernames,
    get_users_count_by_admin,
    get_users_simple,
    get_users_sub_update_list,
    get_users_subscription_agent_stats,
    get_users_usage_totals,
    load_user_attrs,
    lock_admin_quota_row,
    lock_users,
    modify_user as crud_modify_user,
    move_users_to_admin,
    ownerless_users,
    reload_user_access,
    remove_expired_users,
    remove_user,
    remove_users,
    reset_user_by_next,
    reset_user_data_usage,
    revoke_user_sub,
    set_owner,
)
from app.db.models import NextPlan, User, UserStatus, UserTemplate
from app.models.admin import AdminDetails
from app.models.admin_role import RoleLimits
from app.models.proxy import ProxyTable
from app.models.stats import (
    USAGE_RECORD_GRANULARITY,
    Period,
    UserCountMetric,
    UserCountMetricStatsList,
    UserUsageStatsList,
    UserUsageTotalsList,
    validate_user_count_metric_scope,
)
from app.models.user import (
    BulkOperationDryRunResponse,
    BulkUser,
    BulkUsersActionResponse,
    BulkUsersApplyTemplate,
    BulkUsersCreateResponse,
    BulkUsersFromTemplate,
    BulkUsersSelection,
    BulkUsersSetOwner,
    CreateUserFromTemplate,
    ExpiredUsersQuery,
    ModifyUserByTemplate,
    MovedUsersResponse,
    MoveOwnerlessUsers,
    NextPlanModel,
    RemoveUsersResponse,
    UserCreate,
    UserListQuery,
    UserModify,
    UsernameGenerationStrategy,
    UserNotificationResponse,
    UserResponse,
    UserSimple,
    UserSimpleListQuery,
    UserSortField,
    UsersResponse,
    UsersSimpleResponse,
    UserStatusToggle,
    UserSubscriptionUpdateChart,
    UserSubscriptionUpdateChartSegment,
    UserSubscriptionUpdateChartStat,
    UserSubscriptionUpdateList,
    UsersUsageBreakdownQuery,
    UsersUsageQuery,
    UsersUsageTotalsQuery,
    UserUsageQuery,
)
from app.node.sync import remove_user as sync_remove_user, remove_users as sync_remove_users, sync_user, sync_users
from app.node.user import node_payload_signature
from app.operation import BaseOperation, OperatorType
from app.operation.admin_sync import admin_users_sync_blocked, sync_moved_users, sync_users_for_owner_change
from app.operation.permissions import (
    PermissionDenied,
    apply_template_access,
    enforce_permission,
    get_effective_limits,
    get_scope_admin_id,
    is_scope_all,
)
from app.settings import general_settings, hwid_settings, subscription_settings
from app.utils.helpers import fix_datetime_timezone
from app.utils.hwid import resolve_effective_hwid_limit, resolve_effective_hwid_settings
from app.utils.jwt import create_subscription_token
from app.utils.logger import get_logger
from app.utils.mtproto import prepare_mtproto_secret
from app.utils.performance import phase
from app.utils.system import readable_duration, readable_size
from app.utils.wireguard import (
    ensure_unique_wireguard_public_keys,
    prepare_wireguard_keys,
    user_has_wireguard_access,
)
from config import subscription_env_settings


def _has_permission(admin: AdminDetails, resource: str, action: str) -> bool:
    """Return True if admin has the given resource+action permission (no scope check)."""
    try:
        enforce_permission(admin, resource, action)
        return True
    except PermissionDenied:
        return False


def _is_same_next_plan(stored: NextPlan | None, sent: NextPlanModel | None) -> bool:
    """True when an edit resends the stored plan. Null and 0 are the same value: unlimited."""
    if stored is None or sent is None:
        return False
    return all((getattr(stored, name) or 0) == (getattr(sent, name) or 0) for name in NextPlanModel.model_fields)


async def _resolve_users_usage_admins_filter(
    operation: BaseOperation,
    db: AsyncSession,
    admin: AdminDetails,
    requested_admins: list[str] | None,
) -> list[str] | None:
    """Resolve admin username filters for aggregate user usage endpoints."""
    can_read_all_users = is_scope_all(admin, "users", "read")
    if not requested_admins:
        return None if can_read_all_users else [admin.username]

    admins_filter = list(dict.fromkeys(requested_admins))
    if can_read_all_users or all(username == admin.username for username in admins_filter):
        return admins_filter

    if not _has_permission(admin, "admins", "read"):
        await operation.raise_error(message="You're not allowed", code=403)

    for username in admins_filter:
        if username == admin.username:
            continue
        db_admin = await get_admin(db, username, load_users=False, load_usage_logs=False)
        if not db_admin:
            await operation.raise_error(message="Admin not found", code=404)

    return admins_filter


logger = get_logger("user-operation")

_USER_AGENT_SPLIT_RE = re.compile(r"[;/\s\(\)]+")
_VERSION_TOKEN_RE = re.compile(r"v?\d+(?:\.\d+)*", re.IGNORECASE)


def _duplicate_wireguard_public_key_usernames(users: list[UserCreate]) -> tuple[str, list[str]] | None:
    owners: dict[str, list[str]] = {}
    for user in users:
        public_key = user.proxy_settings.wireguard.public_key
        if public_key:
            owners.setdefault(public_key, []).append(user.username)
    for public_key, usernames in owners.items():
        if len(usernames) > 1:
            return public_key, usernames
    return None


def _resolve_enabled_user_status(user: User) -> UserStatus:
    now = dt.now(UTC)
    expire = user.expire
    if expire is not None and expire.replace(tzinfo=UTC) <= now:
        return UserStatus.expired
    if user.data_limit is not None and user.data_limit > 0 and user.used_traffic >= user.data_limit:
        return UserStatus.limited
    if user.on_hold_expire_duration is not None:
        return UserStatus.on_hold
    return UserStatus.active


BULK_EXPIRE_AMOUNT_BOUND = 10**10
BULK_DATA_LIMIT_AMOUNT_BOUND = 2**62


class UserOperation(BaseOperation):
    @staticmethod
    def _apply_explicit_null_hwid_limit(db_user: User, modified_user: UserModify) -> None:
        if "hwid_limit" in modified_user.model_fields_set and modified_user.hwid_limit is None:
            db_user.hwid_limit = None

    @staticmethod
    def _format_validation_errors(error: ValidationError) -> str:
        return "; ".join(
            [f"{'.'.join(str(loc_part) for loc_part in err['loc'])}: {err['msg']}" for err in error.errors()]
        )

    @staticmethod
    async def generate_subscription_url(user: UserNotificationResponse):
        salt = secrets.token_hex(8)
        settings = await subscription_settings()
        url_prefix = (
            user.admin.sub_domain.replace("*", salt)
            if user.admin and user.admin.sub_domain
            else (settings.url_prefix).replace("*", salt)
        )
        token = await create_subscription_token(user.id)
        return f"{url_prefix}/{subscription_env_settings.path}/{token}"

    async def _generate_usernames(
        self,
        base_username: str | None,
        count: int,
        strategy: UsernameGenerationStrategy,
        start_number: int | None = None,
        username_prefix: str | None = None,
        username_suffix: str | None = None,
    ) -> list[str]:
        def _apply_affixes(candidate: str) -> str:
            return (
                f"{username_prefix if username_prefix else ''}{candidate}{username_suffix if username_suffix else ''}"
            )

        if count <= 0:
            await self.raise_error(message="count must be greater than zero", code=400)
        if start_number is not None and start_number < 0:
            await self.raise_error(message="start_number must be zero or greater", code=400)

        if strategy == UsernameGenerationStrategy.random:
            if base_username not in (None, ""):
                await self.raise_error(message="username must be null when strategy is 'random'", code=400)
            if start_number is not None:
                await self.raise_error(message="start_number is only supported for sequence strategy", code=400)

            generated: list[str] = []
            seen: set[str] = set()
            max_attempts = max(100, count * 20)
            attempts = 0
            while len(generated) < count:
                attempts += 1
                if attempts > max_attempts:
                    await self.raise_error(message="unable to generate unique usernames", code=500)
                candidate = _apply_affixes(secrets.token_hex(6))
                if candidate in seen:
                    continue
                seen.add(candidate)
                generated.append(candidate)
            return generated

        if strategy == UsernameGenerationStrategy.sequence:
            if not base_username:
                await self.raise_error(message="base username is required for sequence strategy", code=400)

            sequence_base_username = _apply_affixes(base_username)

            if not (3 <= len(sequence_base_username) <= 128):
                await self.raise_error(
                    message="base username with affixes must be between 3 and 128 characters", code=400
                )

            width = 0
            inferred_start_number = 1

            generated: list[str] = []
            current = start_number if start_number is not None else inferred_start_number
            for _ in range(count):
                suffix = str(current)
                if width:
                    suffix = suffix.zfill(width)
                generated.append(f"{sequence_base_username}{suffix}")
                current += 1
            return generated

        await self.raise_error(message="unsupported username generation strategy", code=400)

    def _build_bulk_user_models(self, candidate_usernames: list[str], builder):
        users: list[UserCreate] = []
        seen: set[str] = set()

        for username in candidate_usernames:
            if username in seen:
                continue
            seen.add(username)

            try:
                user_model = builder(username)
            except HTTPException:
                continue
            except ValidationError:
                continue

            if user_model is not None:
                users.append(user_model)

        return users

    async def _enforce_bulk_create_quota(
        self, db: AsyncSession, admin: AdminDetails, users_to_create_count: int
    ) -> None:
        if admin.is_owner or users_to_create_count <= 0:
            return

        limits = get_effective_limits(admin)
        if limits.max_users is None:
            return

        await lock_admin_quota_row(db, admin.id)
        current_count = await get_users_count_by_admin(db, admin.id)
        if current_count + users_to_create_count > limits.max_users:
            await self.raise_error(message=f"Bulk create would exceed user limit ({limits.max_users})", code=400, db=db)

    async def _persist_bulk_users(
        self,
        db: AsyncSession,
        admin: AdminDetails,
        db_admin,
        users_to_create: list[UserCreate],
        groups: list,
        *,
        skip_per_user_limits: bool = False,
        commit: bool = True,
        sync: bool = True,
    ) -> list[str]:
        if not users_to_create:
            return []

        existing_usernames = await get_existing_usernames(db, [user.username for user in users_to_create])
        if existing_usernames:
            await self.raise_error(message="User already exists", code=409, db=db)

        await self._enforce_bulk_create_quota(db, admin, len(users_to_create))

        if not skip_per_user_limits:
            for user_to_create in users_to_create:
                await self._enforce_user_limits(
                    db,
                    admin,
                    data_limit=user_to_create.data_limit,
                    expire=user_to_create.expire,
                    status=user_to_create.status,
                    on_hold_expire_duration=user_to_create.on_hold_expire_duration,
                    on_hold_timeout=user_to_create.on_hold_timeout,
                    hwid_limit=user_to_create.hwid_limit,
                    data_limit_reset_strategy=user_to_create.data_limit_reset_strategy,
                    next_plan=user_to_create.next_plan,
                )

        # every user here gets the same groups, so WireGuard access is the same for all of them
        wireguard_access = await user_has_wireguard_access(db, groups)
        for user_to_create in users_to_create:
            # peer IPs are never taken from input; the subnet pool assigns them at creation
            user_to_create.proxy_settings.wireguard.peer_ips = []
            user_to_create.proxy_settings = await self._prepare_user_proxy_settings(
                db,
                groups,
                user_to_create.proxy_settings,
                wireguard_access=wireguard_access,
            )

        duplicate_key = _duplicate_wireguard_public_key_usernames(users_to_create)
        if duplicate_key is not None:
            public_key, usernames = duplicate_key
            await self.raise_error(
                message=(
                    f"wireguard public_key {public_key} is assigned to multiple new users: {', '.join(usernames[:2])}"
                ),
                code=400,
                db=db,
            )
        try:
            await ensure_unique_wireguard_public_keys(db, [user.proxy_settings for user in users_to_create])
        except ValueError as exc:
            await self.raise_error(message=str(exc), code=400, db=db)

        try:
            db_users = await create_users_bulk(db, users_to_create, groups, db_admin, commit=commit)
        except ValueError as exc:  # WireGuard subnet exhausted
            await self.raise_error(message=str(exc), code=400, db=db)
        if not commit:
            # One batched load for the whole batch instead of a few lazy loads per user
            db_users = await get_users_by_ids(db, [user.id for user in db_users], load_admin_role=True)
        if sync:
            await sync_users(db_users)

        users_list = []
        for db_user in db_users:
            users_list.append(await self.validate_user(db_user))

        return [user.subscription_url for user in users_list]

    async def validate_user(self, db_user: User, include_subscription_url: bool = True) -> UserNotificationResponse:
        lifetime_used_traffic = db_user.lifetime_used_traffic
        group_ids = list(db_user.group_ids or [])
        group_names = list(db_user.group_names or [])
        user = UserNotificationResponse.model_validate(db_user)
        user.lifetime_used_traffic = lifetime_used_traffic
        user.group_ids = group_ids
        user.group_names = group_names
        if include_subscription_url:
            user.subscription_url = await self.generate_subscription_url(user)
        return user

    @staticmethod
    def notification_snapshot(db_user: User) -> UserNotificationResponse | None:
        """The user's fields as a modify notification compares them, read before the modify.

        Lifetime usage is left out (it needs a query). Returns None when groups or the next plan are not loaded,
        so the notification shows the current state instead of a wrong diff.
        """
        if "groups" not in db_user.__dict__ or "next_plan" not in db_user.__dict__:
            return None
        next_plan = db_user.next_plan
        return UserNotificationResponse(
            id=db_user.id,
            username=db_user.username,
            status=db_user.status,
            used_traffic=db_user.used_traffic,
            data_limit=db_user.data_limit,
            data_limit_reset_strategy=db_user.data_limit_reset_strategy,
            expire=db_user.expire,
            note=db_user.note,
            on_hold_expire_duration=db_user.on_hold_expire_duration,
            on_hold_timeout=db_user.on_hold_timeout,
            created_at=db_user.created_at,
            online_at=db_user.online_at,
            group_names=list(db_user.group_names),
            next_plan=NextPlanModel(
                user_template_id=next_plan.user_template_id,
                data_limit=next_plan.data_limit,
                expire=next_plan.expire,
                add_remaining_traffic=next_plan.add_remaining_traffic,
            )
            if next_plan
            else None,
        )

    @classmethod
    def _notification_snapshots(cls, db_users: list[User]) -> dict[int, UserNotificationResponse]:
        """Snapshots by user id for a bulk modify; users whose relations are not loaded are left out."""
        snapshots = {db_user.id: cls.notification_snapshot(db_user) for db_user in db_users}
        return {user_id: snapshot for user_id, snapshot in snapshots.items() if snapshot is not None}

    async def update_user(self, db_user: User, include_subscription_url: bool = True) -> UserNotificationResponse:
        await sync_user(db_user)

        user = await self.validate_user(
            db_user,
            include_subscription_url=include_subscription_url,
        )
        return user

    async def _prepare_user_proxy_settings(
        self,
        db: AsyncSession,
        groups: list,
        proxy_settings: ProxyTable,
        *,
        exclude_user_id: int | None = None,
        current_mtproto_secret: str | None = None,
        wireguard_access: bool | None = None,
    ) -> ProxyTable:
        try:
            proxy_settings = await prepare_wireguard_keys(
                db,
                proxy_settings,
                groups,
                exclude_user_id=exclude_user_id,
                wireguard_access=wireguard_access,
            )
            return await prepare_mtproto_secret(
                db,
                proxy_settings,
                current_secret=current_mtproto_secret,
                exclude_user_id=exclude_user_id,
            )
        except ValueError as exc:
            await self.raise_error(message=str(exc), code=400, db=db)

    async def _prepare_revoked_proxy_settings(self, db: AsyncSession, db_user: User) -> ProxyTable:
        groups = db_user.__dict__.get("groups")
        if groups is None:
            groups = await db_user.awaitable_attrs.groups

        return await self._prepare_user_proxy_settings(
            db,
            groups,
            ProxyTable.model_validate(build_revoked_proxy_settings(db_user)),
            exclude_user_id=db_user.id,
        )

    async def _get_validated_template_with_access(
        self, db: AsyncSession, template_id: int, admin: AdminDetails
    ) -> UserTemplate:
        """Fetch a user template and verify the admin is allowed to access it via allowed_template_ids."""
        allowed = apply_template_access(admin, [template_id])
        if allowed is not None and template_id not in allowed:
            await self.raise_error("User Template not found", 404)
        return await self.get_validated_user_template(db, template_id)

    async def _enforce_user_limits(
        self,
        db: AsyncSession,
        admin: AdminDetails,
        *,
        data_limit: int | None = None,
        expire: dt | int | None = None,
        status: UserStatus | None = None,
        on_hold_expire_duration: int | None = None,
        on_hold_timeout: dt | int | None = None,
        hwid_limit: int | None = None,
        data_limit_reset_strategy=None,
        next_plan=None,
        check_max_users: bool = False,
        require_finite_data_limit: bool = True,
        require_finite_expire: bool = True,
        require_finite_on_hold_timeout: bool = True,
        require_finite_hwid_limit: bool = True,
        check_next_plan_limits: bool = True,
        reference_time: dt | None = None,
    ) -> None:
        """Enforce role-level limits and feature flags. No-op for owner."""
        if admin.is_owner:
            return

        limits = get_effective_limits(admin)

        if check_max_users and limits.max_users is not None:
            await lock_admin_quota_row(db, admin.id)
            current_count = await get_users_count_by_admin(db, admin.id)
            if current_count >= limits.max_users:
                await self.raise_error(message=f"User limit reached ({limits.max_users})", code=400, db=db)

        if limits.data_limit_max is not None and require_finite_data_limit and (data_limit is None or data_limit <= 0):
            await self.raise_error(
                message=f"Data limit cannot be unlimited; maximum is {readable_size(limits.data_limit_max)}",
                code=400,
                db=db,
            )

        if data_limit is not None and data_limit > 0:
            if limits.data_limit_min is not None and data_limit < limits.data_limit_min:
                await self.raise_error(
                    message=f"Data limit must be at least {readable_size(limits.data_limit_min)}", code=400, db=db
                )
            if limits.data_limit_max is not None and data_limit > limits.data_limit_max:
                await self.raise_error(
                    message=f"Data limit cannot exceed {readable_size(limits.data_limit_max)}", code=400, db=db
                )

        status_value = getattr(status, "value", status)
        uses_on_hold_duration = status_value == UserStatus.on_hold.value

        if limits.expire_max is not None and require_finite_expire:
            if uses_on_hold_duration:
                if on_hold_expire_duration is None or on_hold_expire_duration <= 0:
                    await self.raise_error(
                        message=(
                            f"On-hold duration cannot be unlimited; maximum is {readable_duration(limits.expire_max)}"
                        ),
                        code=400,
                        db=db,
                    )
            elif expire is None or expire == 0:
                await self.raise_error(
                    message=f"Expire cannot be unlimited; maximum is {readable_duration(limits.expire_max)} from now",
                    code=400,
                    db=db,
                )

        if expire is not None and expire != 0:
            expire_dt = fix_datetime_timezone(expire)
            seconds = (expire_dt - (reference_time or datetime.now(UTC))).total_seconds()
            if limits.expire_min is not None and seconds < limits.expire_min:
                await self.raise_error(
                    message=f"Expire must be at least {readable_duration(limits.expire_min)} from now",
                    code=400,
                    db=db,
                )
            if limits.expire_max is not None and seconds > limits.expire_max:
                await self.raise_error(
                    message=f"Expire cannot exceed {readable_duration(limits.expire_max)} from now",
                    code=400,
                    db=db,
                )

        if on_hold_expire_duration is not None and on_hold_expire_duration != 0:
            if limits.expire_min is not None and on_hold_expire_duration < limits.expire_min:
                await self.raise_error(
                    message=f"On-hold duration must be at least {readable_duration(limits.expire_min)}",
                    code=400,
                    db=db,
                )
            if limits.expire_max is not None and on_hold_expire_duration > limits.expire_max:
                await self.raise_error(
                    message=f"On-hold duration cannot exceed {readable_duration(limits.expire_max)}",
                    code=400,
                    db=db,
                )

        if (
            limits.on_hold_timeout_max is not None
            and require_finite_on_hold_timeout
            and (on_hold_timeout is None or on_hold_timeout == 0)
        ):
            await self.raise_error(
                message=f"On-hold timeout cannot be unlimited; maximum is {readable_duration(limits.on_hold_timeout_max)} from now",
                code=400,
                db=db,
            )

        if on_hold_timeout is not None and on_hold_timeout != 0:
            if isinstance(on_hold_timeout, dt):
                timeout_seconds = (fix_datetime_timezone(on_hold_timeout) - datetime.now(UTC)).total_seconds()
            else:
                timeout_seconds = on_hold_timeout

            if limits.on_hold_timeout_min is not None and timeout_seconds < limits.on_hold_timeout_min:
                await self.raise_error(
                    message=f"On-hold timeout must be at least {readable_duration(limits.on_hold_timeout_min)}",
                    code=400,
                    db=db,
                )
            if limits.on_hold_timeout_max is not None and timeout_seconds > limits.on_hold_timeout_max:
                await self.raise_error(
                    message=f"On-hold timeout cannot exceed {readable_duration(limits.on_hold_timeout_max)}",
                    code=400,
                    db=db,
                )

        if (
            limits.max_hwid_per_user is not None
            and require_finite_hwid_limit
            and (hwid_limit is None or hwid_limit <= 0)
        ):
            await self.raise_error(
                message=f"HWID limit cannot be unlimited; maximum is {limits.max_hwid_per_user}",
                code=400,
                db=db,
            )

        if hwid_limit is not None:
            if limits.min_hwid_per_user is not None and hwid_limit < limits.min_hwid_per_user:
                await self.raise_error(
                    message=f"HWID limit must be at least {limits.min_hwid_per_user}", code=400, db=db
                )
            if limits.max_hwid_per_user is not None and hwid_limit > limits.max_hwid_per_user:
                await self.raise_error(message=f"HWID limit cannot exceed {limits.max_hwid_per_user}", code=400, db=db)

        features = admin.role.features if admin.role else None
        if features is not None:
            if data_limit_reset_strategy is not None and not features.can_use_reset_strategy:
                strategy_val = getattr(data_limit_reset_strategy, "value", str(data_limit_reset_strategy))
                if strategy_val != "no_reset":
                    await self.raise_error(message="Reset strategy is not allowed for your role", code=403, db=db)
            if next_plan is not None and not features.can_use_next_plan:
                await self.raise_error(message="Next plan is not allowed for your role", code=403, db=db)

        # A template plan takes its limits from the template, which has its own access check.
        if next_plan is not None and next_plan.user_template_id is None and check_next_plan_limits:
            await self._enforce_next_plan_limits(db, limits, next_plan)

    async def _enforce_next_plan_limits(self, db: AsyncSession, limits: RoleLimits, next_plan: NextPlanModel) -> None:
        """Hold a manual next plan to the same data and expire limits as the user itself."""
        # A data limit of 0 is refused even with add_remaining_traffic: with nothing left to carry over it is unlimited.
        for name, value, minimum, maximum, readable in (
            ("data limit", next_plan.data_limit or 0, limits.data_limit_min, limits.data_limit_max, readable_size),
            ("expire", next_plan.expire or 0, limits.expire_min, limits.expire_max, readable_duration),
        ):
            if value <= 0:
                if maximum is not None:
                    await self.raise_error(
                        message=f"Next plan {name} cannot be unlimited; maximum is {readable(maximum)}", code=400, db=db
                    )
                continue
            if minimum is not None and value < minimum:
                await self.raise_error(
                    message=f"Next plan {name} must be at least {readable(minimum)}", code=400, db=db
                )
            if maximum is not None and value > maximum:
                await self.raise_error(message=f"Next plan {name} cannot exceed {readable(maximum)}", code=400, db=db)

    async def _enforce_template_hwid_limit(
        self, db: AsyncSession, admin: AdminDetails, user_template: UserTemplate
    ) -> None:
        """Hold a template's device limit to the role's per-user HWID limits, like a manual write."""
        if admin.is_owner:
            return
        effective_hwid_conf = resolve_effective_hwid_settings(
            await hwid_settings(),
            admin.role.hwid if admin.role is not None else None,
        )
        await self._enforce_user_limits(
            db,
            admin,
            hwid_limit=resolve_effective_hwid_limit(user_template.hwid_limit, effective_hwid_conf),
            require_finite_data_limit=False,
            require_finite_expire=False,
            require_finite_on_hold_timeout=False,
        )

    async def _enforce_manual_user_write_access(self, admin: AdminDetails, db: AsyncSession) -> None:
        if admin.is_owner or admin.role is None:
            return
        if admin.role.access.require_template:
            await self.raise_error(message="Manual user create/modify is not allowed for your role", code=403, db=db)

    async def create_user(
        self, db: AsyncSession, new_user: UserCreate, admin: AdminDetails, *, skip_role_limits: bool = False
    ) -> UserResponse:
        if not skip_role_limits:
            await self._enforce_manual_user_write_access(admin, db)

        global_hwid_conf = await hwid_settings()
        effective_hwid_conf = resolve_effective_hwid_settings(
            global_hwid_conf,
            admin.role.hwid if admin.role is not None else None,
        )

        effective_hwid_limit = resolve_effective_hwid_limit(new_user.hwid_limit, effective_hwid_conf)

        if not skip_role_limits:
            await self._enforce_user_limits(
                db,
                admin,
                data_limit=new_user.data_limit,
                expire=new_user.expire,
                status=new_user.status,
                on_hold_expire_duration=new_user.on_hold_expire_duration,
                on_hold_timeout=new_user.on_hold_timeout,
                hwid_limit=effective_hwid_limit,
                data_limit_reset_strategy=new_user.data_limit_reset_strategy,
                next_plan=new_user.next_plan,
                check_max_users=True,
            )

        if effective_hwid_limit is not None and not admin.is_owner and effective_hwid_conf is not None:
            if effective_hwid_conf.min_limit is not None and effective_hwid_limit < effective_hwid_conf.min_limit:
                await self.raise_error(
                    message=f"HWID limit cannot be less than {effective_hwid_conf.min_limit}", code=400, db=db
                )
            if (
                effective_hwid_conf.max_limit is not None
                and effective_hwid_conf.max_limit > 0
                and (effective_hwid_limit > effective_hwid_conf.max_limit or effective_hwid_limit == 0)
            ):
                await self.raise_error(
                    message=f"HWID limit cannot exceed {effective_hwid_conf.max_limit}", code=400, db=db
                )

        if new_user.next_plan is not None and new_user.next_plan.user_template_id is not None:
            await self._get_validated_template_with_access(db, new_user.next_plan.user_template_id, admin)

        all_groups = await self.validate_all_groups(db, new_user, admin)
        db_admin = await get_admin(db, admin.username, load_users=False, load_usage_logs=False)
        # peer IPs are never taken from input; the subnet pool assigns them at creation
        new_user.proxy_settings.wireguard.peer_ips = []
        new_user.proxy_settings = await self._prepare_user_proxy_settings(db, all_groups, new_user.proxy_settings)

        try:
            db_user = await create_user(db, new_user, all_groups, db_admin)
        except IntegrityError:
            await self.raise_error(message="User already exists", code=409, db=db)
        except ValueError as exc:  # WireGuard subnet exhausted
            await self.raise_error(message=str(exc), code=400, db=db)

        user = await self.update_user(db_user)

        logger.info(f'New user "{db_user.username}" with id "{db_user.id}" added by admin "{admin.username}"')

        asyncio.create_task(notification.create_user(user, admin))

        return user

    async def _prepare_modified_user(
        self,
        db: AsyncSession,
        db_user: User,
        modified_user: UserModify,
        admin: AdminDetails,
        *,
        skip_role_limits: bool = False,
    ):
        modified_fields = modified_user.model_fields_set
        hwid_limit_was_changed = "hwid_limit" in modified_fields
        effective_hwid_conf = None
        effective_hwid_limit = modified_user.hwid_limit
        if hwid_limit_was_changed:
            global_hwid_conf = await hwid_settings()
            effective_hwid_conf = resolve_effective_hwid_settings(
                global_hwid_conf,
                admin.role.hwid if admin.role is not None else None,
            )
            effective_hwid_limit = resolve_effective_hwid_limit(modified_user.hwid_limit, effective_hwid_conf)

        if hwid_limit_was_changed and effective_hwid_limit is not None and effective_hwid_limit > 0:
            current_count = await get_user_hwid_count(db, db_user.id)
            if current_count > effective_hwid_limit:
                await self.raise_error(
                    message=f"Cannot lower HWID limit below current device count ({current_count}). Remove devices first.",
                    code=400,
                    db=db,
                )

        if not skip_role_limits:
            data_limit_was_changed = "data_limit" in modified_fields and modified_user.data_limit is not None
            expire_was_changed = "expire" in modified_fields and modified_user.expire is not None
            status_was_changed = modified_user.status is not None
            modified_status_value = getattr(modified_user.status, "value", modified_user.status)
            status_requires_finite_expire = modified_status_value in {
                UserStatus.active.value,
                UserStatus.on_hold.value,
            }
            on_hold_duration_was_changed = (
                "on_hold_expire_duration" in modified_fields and modified_user.on_hold_expire_duration is not None
            )
            expire_requires_finite_limit = (
                expire_was_changed
                or (status_was_changed and status_requires_finite_expire)
                or on_hold_duration_was_changed
            )
            on_hold_timeout_was_changed = "on_hold_timeout" in modified_fields
            on_hold_timeout_requires_finite_limit = on_hold_timeout_was_changed or (
                status_was_changed and modified_status_value == UserStatus.on_hold.value
            )

            effective_status = modified_user.status if modified_user.status is not None else db_user.status
            effective_expire = modified_user.expire
            effective_on_hold_expire_duration = modified_user.on_hold_expire_duration
            if status_was_changed and status_requires_finite_expire:
                if modified_status_value == UserStatus.on_hold.value:
                    effective_expire = None
                    if effective_on_hold_expire_duration is None:
                        effective_on_hold_expire_duration = db_user.on_hold_expire_duration
                elif effective_expire is None:
                    effective_expire = db_user.expire

            await self._enforce_user_limits(
                db,
                admin,
                data_limit=modified_user.data_limit,
                expire=effective_expire,
                status=effective_status,
                on_hold_expire_duration=effective_on_hold_expire_duration,
                on_hold_timeout=modified_user.on_hold_timeout,
                hwid_limit=effective_hwid_limit,
                data_limit_reset_strategy=modified_user.data_limit_reset_strategy,
                next_plan=modified_user.next_plan,
                # The dashboard resends the stored plan on every save, and an owner may have set a larger one.
                check_next_plan_limits=not _is_same_next_plan(db_user.next_plan, modified_user.next_plan),
                require_finite_data_limit=data_limit_was_changed,
                require_finite_expire=expire_requires_finite_limit,
                require_finite_on_hold_timeout=on_hold_timeout_requires_finite_limit,
                require_finite_hwid_limit=hwid_limit_was_changed,
            )

        if (
            hwid_limit_was_changed
            and effective_hwid_limit is not None
            and not admin.is_owner
            and effective_hwid_conf is not None
        ):
            if effective_hwid_conf.min_limit is not None and effective_hwid_limit < effective_hwid_conf.min_limit:
                await self.raise_error(
                    message=f"HWID limit cannot be less than {effective_hwid_conf.min_limit}", code=400, db=db
                )
            if (
                effective_hwid_conf.max_limit is not None
                and effective_hwid_conf.max_limit > 0
                and (effective_hwid_limit > effective_hwid_conf.max_limit or effective_hwid_limit == 0)
            ):
                await self.raise_error(
                    message=f"HWID limit cannot exceed {effective_hwid_conf.max_limit}", code=400, db=db
                )

        validated_groups = None
        if modified_user.group_ids is not None:
            validated_groups = await self.validate_all_groups(
                db,
                modified_user,
                admin,
                existing_group_ids={group.id for group in db_user.groups},
            )

        if modified_user.next_plan is not None and modified_user.next_plan.user_template_id is not None:
            await self._get_validated_template_with_access(db, modified_user.next_plan.user_template_id, admin)

        effective_groups = validated_groups if validated_groups is not None else db_user.groups
        current_proxy_settings = ProxyTable.model_validate(db_user.proxy_settings)
        current_proxy_settings_data = current_proxy_settings.dict()
        proxy_settings_to_prepare = (
            ProxyTable.model_validate(modified_user.proxy_settings.dict())
            if modified_user.proxy_settings is not None
            else ProxyTable.model_validate(current_proxy_settings_data)
        )

        # peer IPs are pool-managed: whatever the client sent, keep the stored allocation
        proxy_settings_to_prepare.wireguard.peer_ips = list(current_proxy_settings.wireguard.peer_ips or [])

        prepared_proxy_settings = await self._prepare_user_proxy_settings(
            db,
            effective_groups,
            proxy_settings_to_prepare,
            exclude_user_id=db_user.id,
            current_mtproto_secret=current_proxy_settings.mtproto.secret,
        )
        if modified_user.proxy_settings is not None or prepared_proxy_settings.dict() != current_proxy_settings_data:
            modified_user.proxy_settings = prepared_proxy_settings

        return validated_groups

    async def _apply_modified_user(
        self,
        db: AsyncSession,
        db_user: User,
        modified_user: UserModify,
        admin: AdminDetails,
        *,
        validated_groups=None,
        before: tuple | None = None,
    ) -> UserNotificationResponse:
        old_status = db_user.status
        last_status_change = db_user.last_status_change
        previous = self.notification_snapshot(db_user)
        if before is None:
            before = await node_payload_signature(db_user)

        if modified_user.group_ids is not None:
            await begin_group_edit(db)
        self._apply_explicit_null_hwid_limit(db_user, modified_user)
        # Another edit or a revoke can have changed the user and the nodes after `before` was read
        changed_meanwhile = await reload_user_access(db, db_user, modified_user)
        try:
            db_user = await crud_modify_user(db, db_user, modified_user, groups=validated_groups)
        except ValueError as exc:  # WireGuard subnet exhausted
            await self.raise_error(message=str(exc), code=400, db=db)
        # The review job can end the user while this edit runs, which takes it off the nodes. `before` was read
        # earlier and does not show that, so the user has to be sent again even if the payload looks the same.
        changed_meanwhile = changed_meanwhile or db_user.last_status_change != last_status_change
        if not changed_meanwhile and await node_payload_signature(db_user) == before:
            # Nothing a node receives changed (credentials, inbounds from
            # enabled groups, status incl. implicit flips): no fan-out to nodes.
            user = await self.validate_user(db_user)
        else:
            user = await self.update_user(db_user)

        logger.info(f'User "{user.username}" with id "{db_user.id}" modified by admin "{admin.username}"')

        asyncio.create_task(notification.modify_user(user, admin, previous))

        if user.status != old_status:
            asyncio.create_task(notification.user_status_change(user, admin))

            old_status_value = getattr(old_status, "value", old_status)
            new_status_value = getattr(user.status, "value", user.status)
            logger.info(f'User "{db_user.username}" status changed from "{old_status_value}" to "{new_status_value}"')

        return user

    async def _set_user_disabled(
        self,
        db: AsyncSession,
        db_user: User,
        toggle: UserStatusToggle,
        admin: AdminDetails,
    ) -> UserResponse:
        old_status = db_user.status
        new_status = UserStatus.disabled if toggle.disabled else _resolve_enabled_user_status(db_user)

        if db_user.status != new_status:
            changed_at = dt.now(UTC)
            if new_status == UserStatus.on_hold:
                # Back on hold: like an edit, it makes earlier traffic not count as coming online.
                db_user.edit_at = changed_at
            db_user.status = new_status
            db_user.last_status_change = changed_at
            await db.commit()
            await load_user_attrs(db_user, load_admin_role=True)

        user = await self.update_user(db_user)

        if user.status != old_status:
            asyncio.create_task(notification.user_status_change(user, admin))
            old_status_value = getattr(old_status, "value", old_status)
            new_status_value = getattr(user.status, "value", user.status)
            logger.info(f'User "{user.username}" status changed from "{old_status_value}" to "{new_status_value}"')

        return user

    async def _modify_user(
        self,
        db: AsyncSession,
        db_user: User,
        modified_user: UserModify,
        admin: AdminDetails,
        *,
        skip_role_limits: bool = False,
    ) -> UserNotificationResponse:
        if not skip_role_limits:
            await self._enforce_manual_user_write_access(admin, db)

        # Canonical node payload before anything is prepared or written.
        before = await node_payload_signature(db_user)
        validated_groups = await self._prepare_modified_user(
            db, db_user, modified_user, admin, skip_role_limits=skip_role_limits
        )
        return await self._apply_modified_user(
            db, db_user, modified_user, admin, validated_groups=validated_groups, before=before
        )

    async def modify_user(
        self, db: AsyncSession, username: str, modified_user: UserModify, admin: AdminDetails
    ) -> UserNotificationResponse:
        warnings.warn(
            "modify_user(username, ...) is deprecated and will be removed in v6.0.0. "
            "Use modify_user_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_user = await self.get_validated_user(db, username, admin, scope_action="update")

        return await self._modify_user(db, db_user, modified_user, admin)

    async def modify_user_by_id(
        self, db: AsyncSession, user_id: int, modified_user: UserModify, admin: AdminDetails
    ) -> UserResponse:
        db_user = await self.get_validated_user_by_id(db, user_id, admin, scope_action="update")
        return await self._modify_user(db, db_user, modified_user, admin)

    async def set_user_disabled(
        self, db: AsyncSession, username: str, toggle: UserStatusToggle, admin: AdminDetails
    ) -> UserResponse:
        warnings.warn(
            "set_user_disabled(username, ...) is deprecated and will be removed in v6.0.0. "
            "Use set_user_disabled_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_user = await self.get_validated_user(db, username, admin, scope_action="update")
        return await self._set_user_disabled(db, db_user, toggle, admin)

    async def set_user_disabled_by_id(
        self, db: AsyncSession, user_id: int, toggle: UserStatusToggle, admin: AdminDetails
    ) -> UserResponse:
        db_user = await self.get_validated_user_by_id(db, user_id, admin, scope_action="update")
        return await self._set_user_disabled(db, db_user, toggle, admin)

    async def _remove_user(self, db: AsyncSession, db_user: User, admin: AdminDetails) -> dict:
        user = await self.validate_user(db_user, include_subscription_url=False)
        await remove_user(db, db_user)
        await sync_remove_user(user)

        asyncio.create_task(notification.remove_user(user, admin))
        logger.info(f'User "{db_user.username}" with id "{db_user.id}" deleted by admin "{admin.username}"')
        return {}

    async def remove_user(self, db: AsyncSession, username: str, admin: AdminDetails):
        warnings.warn(
            "remove_user(username, ...) is deprecated and will be removed in v6.0.0. "
            "Use remove_user_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_user = await self.get_validated_user(db, username, admin, scope_action="delete")
        return await self._remove_user(db, db_user, admin)

    async def remove_user_by_id(self, db: AsyncSession, user_id: int, admin: AdminDetails):
        db_user = await self.get_validated_user_by_id(db, user_id, admin, scope_action="delete")
        return await self._remove_user(db, db_user, admin)

    async def _get_validated_users_by_ids(
        self,
        db: AsyncSession,
        user_ids: list[int] | set[int],
        admin: AdminDetails,
        *,
        load_admin: bool = True,
        load_next_plan: bool = True,
        load_usage_logs: bool = True,
        load_groups: bool = True,
        load_admin_role: bool = False,
        scope_action: str = "read",
    ) -> list[User]:
        """Validate the entire selection against scope, using aggregates when history is omitted."""
        if not user_ids:
            return []

        ids_list = list(user_ids)

        # Replicate the scope filter that get_validated_user_by_id applies per-user.
        scope_admin_id = get_scope_admin_id(admin, "users", scope_action)
        query = UserListQuery(
            ids=ids_list,
            admin_ids=[scope_admin_id] if scope_admin_id is not None else None,
            limit=len(ids_list),
        )
        users = await get_users(
            db,
            query=query,
            load_admin_role=load_admin_role,
            load_usage_logs=load_usage_logs,
            load_lifetime_used_traffic=not load_usage_logs,
        )

        # Verify every requested ID was found (mirrors the 404 in get_validated_user_by_id)
        found_ids = {user.id for user in users}
        missing = set(ids_list) - found_ids
        if missing:
            await self.raise_error(message="User not found", code=404)

        return users

    @staticmethod
    def _build_bulk_action_response(users: list[User | UserNotificationResponse]) -> BulkUsersActionResponse:
        """Summarize the users returned by a completed bulk action."""
        usernames = [user.username for user in users]
        return BulkUsersActionResponse(users=usernames, count=len(usernames))

    async def _load_users_by_ids(self, db: AsyncSession, user_ids: list[int]) -> list[User]:
        """Refresh bulk results and node-sync relationships without materializing reset history."""
        return await get_users_by_ids(
            db,
            user_ids,
            load_admin_role=True,
            load_group_inbounds=True,
            load_usage_logs=False,
            load_lifetime_used_traffic=True,
            populate_existing=True,
        )

    async def _load_users_by_usernames(self, db: AsyncSession, usernames: list[str]) -> list[User]:
        """Load bulk results by username with their administrators' roles."""
        return await get_users_by_usernames(db, usernames, load_admin_role=True)

    async def bulk_remove_users(
        self, db: AsyncSession, bulk_users: BulkUsersSelection, admin: AdminDetails
    ) -> RemoveUsersResponse:
        db_users = await self._get_validated_users_by_ids(db, bulk_users.ids, admin, scope_action="delete")
        users = [await self.validate_user(db_user, include_subscription_url=False) for db_user in db_users]

        await remove_users(db, db_users)

        for user in users:
            await sync_remove_user(user)
            logger.info(f'User "{user.username}" with id "{user.id}" deleted by admin "{admin.username}"')
        asyncio.create_task(notification.bulk_remove_users(users, admin))

        return RemoveUsersResponse(users=[user.username for user in users], count=len(users))

    async def _reset_user_data_usage(
        self,
        db: AsyncSession,
        db_user: User,
        admin: AdminDetails,
        *,
        clean_chart_data: bool | None = None,
        emit_status_change_notification: bool = True,
    ):
        old_status = db_user.status
        reset_traffic = db_user.used_traffic

        if clean_chart_data is None:
            clean_chart_data = (await general_settings()).usage.reset_usage_clean_chart_data

        db_user = await reset_user_data_usage(db=db, db_user=db_user, clean_chart_data=clean_chart_data)
        user = await self.update_user(db_user)

        if emit_status_change_notification and user.status != old_status:
            asyncio.create_task(notification.user_status_change(user, admin))

        asyncio.create_task(notification.reset_user_data_usage(user, admin, reset_traffic))

        logger.info(f'User "{db_user.username}" usage was reset by admin "{admin.username}"')

        return user

    async def reset_user_data_usage(self, db: AsyncSession, username: str, admin: AdminDetails):
        warnings.warn(
            "reset_user_data_usage(username, ...) is deprecated and will be removed in v6.0.0. "
            "Use reset_user_data_usage_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_user = await self.get_validated_user(db, username, admin, scope_action="reset_usage")

        return await self._reset_user_data_usage(db, db_user, admin)

    async def reset_user_data_usage_by_id(self, db: AsyncSession, user_id: int, admin: AdminDetails):
        db_user = await self.get_validated_user_by_id(db, user_id, admin, scope_action="reset_usage")
        return await self._reset_user_data_usage(db, db_user, admin)

    async def bulk_reset_user_data_usage(
        self, db: AsyncSession, bulk_users: BulkUsersSelection, admin: AdminDetails
    ) -> BulkUsersActionResponse:
        db_users = await self._get_validated_users_by_ids(
            db, bulk_users.ids, admin, load_usage_logs=False, scope_action="reset_usage"
        )
        old_statuses = {user.id: user.status for user in db_users}
        reset_traffic = {user.id: user.used_traffic for user in db_users}

        db_users = await bulk_reset_user_data_usage(
            db,
            db_users,
            clean_chart_data=(await general_settings()).usage.reset_usage_clean_chart_data,
        )
        await sync_users(db_users)

        users = [await self.validate_user(db_user) for db_user in db_users]
        changed = [user for user in users if user.status != old_statuses[user.id]]
        asyncio.create_task(notification.bulk_user_status_change(changed, admin))
        asyncio.create_task(notification.bulk_reset_user_data_usage(users, admin, reset_traffic))
        for user in users:
            logger.info(f'User "{user.username}" usage was reset by admin "{admin.username}"')

        return self._build_bulk_action_response(users)

    async def _revoke_user_sub(self, db: AsyncSession, db_user: User, admin: AdminDetails) -> UserResponse:
        proxy_settings = await self._prepare_revoked_proxy_settings(db, db_user)
        db_user = await revoke_user_sub(db=db, db_user=db_user, proxy_settings=proxy_settings.dict())
        user = await self.update_user(db_user)

        asyncio.create_task(notification.user_subscription_revoked(user, admin))
        logger.info(f'User "{db_user.username}" subscription was revoked by admin "{admin.username}"')

        return user

    async def revoke_user_sub(self, db: AsyncSession, username: str, admin: AdminDetails) -> UserResponse:
        warnings.warn(
            "revoke_user_sub(username, ...) is deprecated and will be removed in v6.0.0. "
            "Use revoke_user_sub_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_user = await self.get_validated_user(db, username, admin, scope_action="revoke_sub")
        return await self._revoke_user_sub(db, db_user, admin)

    async def revoke_user_sub_by_id(self, db: AsyncSession, user_id: int, admin: AdminDetails) -> UserResponse:
        db_user = await self.get_validated_user_by_id(
            db, user_id, admin, load_usage_logs=False, scope_action="revoke_sub"
        )
        return await self._revoke_user_sub(db, db_user, admin)

    async def bulk_revoke_user_sub(
        self, db: AsyncSession, bulk_users: BulkUsersSelection, admin: AdminDetails
    ) -> BulkUsersActionResponse:
        db_users = await self._get_validated_users_by_ids(
            db, bulk_users.ids, admin, load_usage_logs=False, scope_action="revoke_sub"
        )

        proxy_settings_by_user_id = {
            db_user.id: (await self._prepare_revoked_proxy_settings(db, db_user)).dict() for db_user in db_users
        }
        db_users = await bulk_revoke_user_sub(db, db_users, proxy_settings_by_user_id=proxy_settings_by_user_id)
        await sync_users(db_users)

        users = [await self.validate_user(db_user) for db_user in db_users]
        for user in users:
            asyncio.create_task(notification.user_subscription_revoked(user, admin))
            logger.info(f'User "{user.username}" subscription was revoked by admin "{admin.username}"')

        return self._build_bulk_action_response(users)

    async def _bulk_set_users_disabled(
        self, db: AsyncSession, db_users: list[User], disabled: bool, admin: AdminDetails
    ) -> list[UserNotificationResponse]:
        if not db_users:
            return []

        changed_user_ids: list[int] = []
        original_statuses: dict[int, UserStatus] = {}
        changed_at = dt.now(UTC)

        try:
            for db_user in db_users:
                new_status = UserStatus.disabled if disabled else _resolve_enabled_user_status(db_user)
                if db_user.status == new_status:
                    continue
                if db_user.id is None:
                    continue
                original_statuses[db_user.id] = db_user.status
                if new_status == UserStatus.on_hold:
                    # Back on hold: like an edit, it makes earlier traffic not count as coming online.
                    db_user.edit_at = changed_at
                db_user.status = new_status
                db_user.last_status_change = changed_at
                changed_user_ids.append(db_user.id)

            await db.commit()
        except Exception:
            await db.rollback()
            raise

        if changed_user_ids:
            changed_db_users = await self._load_users_by_ids(db, changed_user_ids)
            await sync_users(changed_db_users)
            users = [await self.validate_user(db_user) for db_user in changed_db_users]
        else:
            users = []

        status_changed: list[UserNotificationResponse] = []
        for user in users:
            original_status = original_statuses.get(user.id)
            if original_status is None or user.status == original_status:
                continue
            status_changed.append(user)
            old_status_value = getattr(original_status, "value", original_status)
            new_status_value = getattr(user.status, "value", user.status)
            logger.info(f'User "{user.username}" status changed from "{old_status_value}" to "{new_status_value}"')
        asyncio.create_task(notification.bulk_user_status_change(status_changed, admin))

        return users

    async def bulk_disable_users(
        self, db: AsyncSession, bulk_users: BulkUsersSelection, admin: AdminDetails
    ) -> BulkUsersActionResponse:
        db_users = await self._get_validated_users_by_ids(
            db, bulk_users.ids, admin, load_usage_logs=False, scope_action="update"
        )
        users_to_disable = [db_user for db_user in db_users if db_user.status != UserStatus.disabled]

        users = await self._bulk_set_users_disabled(db, users_to_disable, True, admin)

        return self._build_bulk_action_response(users)

    async def bulk_enable_users(
        self, db: AsyncSession, bulk_users: BulkUsersSelection, admin: AdminDetails
    ) -> BulkUsersActionResponse:
        db_users = await self._get_validated_users_by_ids(
            db, bulk_users.ids, admin, load_usage_logs=False, scope_action="update"
        )
        users_to_enable = [db_user for db_user in db_users if db_user.status == UserStatus.disabled]

        users = await self._bulk_set_users_disabled(db, users_to_enable, False, admin)

        return self._build_bulk_action_response(users)

    async def reset_users_data_usage(self, db: AsyncSession, admin: AdminDetails):
        """Reset all users data usage — requires scope=all, resets every user."""
        await reset_all_users_data_usage(
            db=db,
            admin=None,  # None = all admins, not filtered by owner
            clean_chart_data=(await general_settings()).usage.reset_usage_clean_chart_data,
        )

    async def _active_next_plan(self, db: AsyncSession, db_user: User, admin: AdminDetails) -> UserResponse:
        if db_user is None or db_user.next_plan is None:
            await self.raise_error(message="User doesn't have next plan", code=404)

        old_status = db_user.status
        db_user = await reset_user_by_next(
            db=db,
            db_user=db_user,
            clean_chart_data=(await general_settings()).usage.reset_usage_clean_chart_data,
        )
        user = await self.update_user(db_user)

        if user.status != old_status:
            asyncio.create_task(notification.user_status_change(user, admin))

        asyncio.create_task(notification.user_data_reset_by_next(user, admin))
        logger.info(f'User "{db_user.username}"\'s usage was reset by next plan by admin "{admin.username}"')
        return user

    async def active_next_plan(self, db: AsyncSession, username: str, admin: AdminDetails) -> UserResponse:
        """Reset user by next plan"""
        warnings.warn(
            "active_next_plan(username, ...) is deprecated and will be removed in v6.0.0. "
            "Use active_next_plan_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_user = await self.get_validated_user(db, username, admin, scope_action="activate_next_plan")
        return await self._active_next_plan(db, db_user, admin)

    async def active_next_plan_by_id(self, db: AsyncSession, user_id: int, admin: AdminDetails) -> UserResponse:
        db_user = await self.get_validated_user_by_id(db, user_id, admin, scope_action="activate_next_plan")
        return await self._active_next_plan(db, db_user, admin)

    @staticmethod
    async def _owner_blocks_sync(db_user: User) -> bool:
        owner = await db_user.awaitable_attrs.admin
        return bool(owner) and await admin_users_sync_blocked(owner)

    async def _set_owner(self, db: AsyncSession, db_user: User, new_admin, admin: AdminDetails) -> UserResponse:
        was_blocked = await self._owner_blocks_sync(db_user)
        db_user = await set_owner(db, db_user, new_admin)
        user = await self.validate_user(db_user)
        # The new owner's status and role policy may grant or deny node access differently. This runs after
        # the response is built: the node-sync load replaces the user's loaded attributes in the session.
        await sync_users_for_owner_change(db, [db_user.id], was_blocked, await admin_users_sync_blocked(new_admin))
        logger.info(
            f'User "{user.username}" owner successfully set to "{new_admin.username}" by admin "{admin.username}"'
        )
        return user

    async def set_owner(
        self, db: AsyncSession, username: str, admin_username: str, admin: AdminDetails
    ) -> UserResponse:
        """Set a new owner (admin) for a user."""
        warnings.warn(
            "set_owner(username, ...) is deprecated and will be removed in v6.0.0. Use set_owner_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        new_admin = await self.get_validated_admin(db, username=admin_username)
        db_user = await self.get_validated_user(db, username, admin, scope_action="set_owner")
        return await self._set_owner(db, db_user, new_admin, admin)

    async def set_owner_by_id(
        self, db: AsyncSession, user_id: int, admin_username: str, admin: AdminDetails
    ) -> UserResponse:
        new_admin = await self.get_validated_admin(db, username=admin_username)
        db_user = await self.get_validated_user_by_id(db, user_id, admin, scope_action="set_owner")
        return await self._set_owner(db, db_user, new_admin, admin)

    async def bulk_set_owner(
        self, db: AsyncSession, bulk_users: BulkUsersSetOwner, admin: AdminDetails
    ) -> BulkUsersActionResponse:
        new_admin = await self.get_validated_admin(db, username=bulk_users.admin_username)
        db_users = await self._get_validated_users_by_ids(
            db, bulk_users.ids, admin, load_usage_logs=False, scope_action="set_owner"
        )

        user_ids_by_block_state: dict[bool, list[int]] = {True: [], False: []}
        for db_user in db_users:
            user_ids_by_block_state[await self._owner_blocks_sync(db_user)].append(db_user.id)

        db_users = await bulk_set_owner(db, db_users, new_admin)
        users = [await self.validate_user(db_user) for db_user in db_users]
        # The new owner's status and role policy may grant or deny node access differently (after the
        # responses are built, as in _set_owner).
        is_blocked = await admin_users_sync_blocked(new_admin)
        for was_blocked, user_ids in user_ids_by_block_state.items():
            await sync_users_for_owner_change(db, user_ids, was_blocked, is_blocked)
        for user in users:
            logger.info(
                f'User "{user.username}" owner successfully set to "{new_admin.username}" by admin "{admin.username}"'
            )

        return self._build_bulk_action_response(users)

    async def _get_user_usage(
        self,
        db: AsyncSession,
        db_user: User,
        admin: AdminDetails,
        start: dt | None = None,
        end: dt | None = None,
        period: Period = Period.hour,
        node_id: int | None = None,
        group_by_node: bool = False,
    ) -> UserUsageStatsList:
        start, end = await self.validate_dates(start, end, True, period=period, granularity=USAGE_RECORD_GRANULARITY)

        if not _has_permission(admin, "nodes", "stats"):
            node_id = None
            group_by_node = False

        return await get_user_usages(db, db_user.id, start, end, period, node_id=node_id, group_by_node=group_by_node)

    async def get_user_usage(
        self,
        db: AsyncSession,
        username: str,
        admin: AdminDetails,
        query: UserUsageQuery,
    ) -> UserUsageStatsList:
        warnings.warn(
            "get_user_usage(username, ...) is deprecated and will be removed in v6.0.0. "
            "Use get_user_usage_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_user = await self.get_validated_user(db, username, admin)
        return await self._get_user_usage(
            db,
            db_user,
            admin,
            query.start,
            query.end,
            query.period,
            query.node_id,
            query.group_by_node,
        )

    async def get_user_usage_by_id(
        self,
        db: AsyncSession,
        user_id: int,
        admin: AdminDetails,
        query: UserUsageQuery,
    ) -> UserUsageStatsList:
        db_user = await self.get_validated_user_by_id(db, user_id, admin)
        return await self._get_user_usage(
            db,
            db_user,
            admin,
            query.start,
            query.end,
            query.period,
            query.node_id,
            query.group_by_node,
        )

    async def get_user(self, db: AsyncSession, username: str, admin: AdminDetails) -> UserNotificationResponse:
        warnings.warn(
            "get_user(username, ...) is deprecated and will be removed in v6.0.0. Use get_user_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_user = await self.get_validated_user(
            db,
            username,
            admin,
            load_usage_logs=False,
            join_groups=True,
            load_lifetime_used_traffic=True,
        )
        return await self.validate_user(db_user)

    async def get_user_by_id(self, db: AsyncSession, user_id: int, admin: AdminDetails) -> UserNotificationResponse:
        db_user = await self.get_validated_user_by_id(
            db,
            user_id,
            admin,
            load_usage_logs=False,
            join_groups=True,
            load_lifetime_used_traffic=True,
        )
        return await self.validate_user(db_user)

    async def get_users(
        self,
        db: AsyncSession,
        admin: AdminDetails,
        query: UserListQuery,
    ) -> UsersResponse:
        """Get all users"""
        # Routes gate this on users.read, but the Telegram inline search calls it directly, and a
        # missing users.read would otherwise resolve to an unrestricted scope below.
        try:
            enforce_permission(admin, "users", "read")
        except PermissionDenied as exc:
            await self.raise_error(message=str(exc), code=403)
        scope_admin_id = get_scope_admin_id(admin, "users", "read")
        if scope_admin_id is not None:
            query = query.model_copy(update={"owner": [admin.username], "admin_ids": None})

        # Device counts are HWID data: without hwids.read they are not loaded and the sort is
        # ignored, the same way node filters are ignored without nodes.stats.
        can_read_hwids = _has_permission(admin, "hwids", "read")
        if not can_read_hwids and any(option.field == UserSortField.hwid_count for option in query.sort):
            query = query.model_copy(
                update={"sort": [option for option in query.sort if option.field != UserSortField.hwid_count]}
            )

        users, count = await get_users(
            db=db,
            query=query,
            return_with_count=True,
            load_usage_logs=False,
            load_lifetime_used_traffic=True,
            load_hwid_count=can_read_hwids,
        )

        if query.load_sub:
            with phase("users.subscription_urls"):
                urls = await asyncio.gather(*(self.generate_subscription_url(user) for user in users))

            for user, url in zip(users, urls):
                user.subscription_url = url

        response = UsersResponse(users=users, total=count)

        return response

    async def get_users_simple(
        self,
        db: AsyncSession,
        admin: AdminDetails,
        query: UserSimpleListQuery,
    ) -> UsersSimpleResponse:
        """Get lightweight user list with only id and username"""
        scope_admin_id = get_scope_admin_id(admin, "users", "read_simple")
        admin_filter = (
            None
            if scope_admin_id is None
            else await get_admin(db, admin.username, load_users=False, load_usage_logs=False)
        )

        # Call CRUD function
        rows, total = await get_users_simple(
            db=db,
            query=query,
            admin=admin_filter,
        )

        # Convert tuples to Pydantic models
        users = [UserSimple(id=row[0], username=row[1]) for row in rows]

        return UsersSimpleResponse(users=users, total=total)

    async def get_users_usage(
        self,
        db: AsyncSession,
        admin: AdminDetails,
        query: UsersUsageBreakdownQuery,
    ) -> UserUsageStatsList:
        """Get all users usage"""
        start, end = await self.validate_dates(
            query.start, query.end, True, period=query.period, granularity=USAGE_RECORD_GRANULARITY
        )
        node_id = query.node_id
        core_id = query.core_id
        group_by_node = query.group_by_node

        if group_by_node and query.group_by_admin:
            await self.raise_error(message="group_by_node and group_by_admin can't be used together", code=400)

        can_use_node_scope = _has_permission(admin, "nodes", "stats")
        if not can_use_node_scope:
            node_id = None
            core_id = None
            group_by_node = False

        admins_filter = await _resolve_users_usage_admins_filter(self, db, admin, query.owner)

        return await get_all_users_usages(
            db=db,
            start=start,
            end=end,
            period=query.period,
            node_id=node_id,
            core_id=core_id,
            admins=admins_filter,
            group_by_node=group_by_node,
            group_by_admin=query.group_by_admin,
        )

    async def get_users_usage_totals(
        self,
        db: AsyncSession,
        admin: AdminDetails,
        query: UsersUsageTotalsQuery,
    ) -> UserUsageTotalsList:
        """Get users ranked by total usage"""
        start, end = await self.validate_dates(query.start, query.end, True)
        node_id = query.node_id
        group_by_node = query.group_by_node

        can_use_node_scope = _has_permission(admin, "nodes", "stats")
        if not can_use_node_scope:
            node_id = None
            group_by_node = False

        if is_scope_all(admin, "users", "read"):
            admins_filter = await _resolve_users_usage_admins_filter(self, db, admin, query.owner)
        else:
            if any(username != admin.username for username in query.owner or []):
                await self.raise_error(message="You're not allowed", code=403)
            admins_filter = [admin.username]

        return await get_users_usage_totals(
            db=db,
            admins=admins_filter,
            start=start,
            end=end,
            node_id=node_id,
            group_by_node=group_by_node,
            limit=query.limit,
        )

    async def get_users_count_metric(
        self,
        db: AsyncSession,
        admin: AdminDetails,
        metric: UserCountMetric,
        query: UsersUsageQuery,
    ) -> UserCountMetricStatsList:
        """Get one users activity/status count metric from usage rows."""
        start, end = await self.validate_dates(
            query.start, query.end, True, period=query.period, granularity=USAGE_RECORD_GRANULARITY
        )
        node_id = query.node_id
        group_by_node = query.group_by_node

        can_use_node_scope = _has_permission(admin, "nodes", "stats")
        if not can_use_node_scope:
            node_id = None
            group_by_node = False

        try:
            validate_user_count_metric_scope(metric, node_id=node_id, group_by_node=group_by_node)
        except ValueError as exc:
            await self.raise_error(message=str(exc), code=400)

        admins_filter = await _resolve_users_usage_admins_filter(self, db, admin, query.owner)

        return await get_user_count_metric_stats(
            db=db,
            admins=admins_filter,
            start=start,
            end=end,
            period=query.period,
            metric=metric,
            node_id=node_id,
            group_by_node=group_by_node,
        )

    @staticmethod
    async def remove_users_logger(users: list[str], by: str):
        for user in users:
            logger.info(f'User "{user}" deleted by admin "{by}"')

    async def move_ownerless_users(
        self, db: AsyncSession, admin: AdminDetails, body: MoveOwnerlessUsers
    ) -> MovedUsersResponse:
        """Give every user without an admin to an admin. Like set_owner, this does not add their earlier traffic."""
        if body.disable_users and not is_scope_all(admin, "users", "update"):
            await self.raise_error(message="Permission denied: users.update (scope: all)", code=403)
        target = (await lock_admins(db, [body.admin_id])).get(body.admin_id)
        if target is None:
            await self.raise_error(message="Admin not found", code=404, db=db)
        target_username = target.username
        blocked_before = {target.id: await admin_users_sync_blocked(target)}
        moved = await move_users_to_admin(db, ownerless_users(), target.id, disable=body.disable_users)
        await db.commit()
        await sync_moved_users(db, target, moved, blocked_before)
        logger.info(
            f'{moved.count} users without an admin were moved to admin "{target_username}"'
            f'{" and disabled" if body.disable_users else ""} by admin "{admin.username}"'
        )
        return MovedUsersResponse(count=moved.count)

    async def get_expired_users(
        self,
        db: AsyncSession,
        query: ExpiredUsersQuery,
    ) -> list[str]:
        """
        Get users who match the cleanup target within the specified date range.

        - **target**: `expired` | `limited` | `on_hold` | `disabled` | `inactive` | `ownerless`
        - **expired_after** / **expired_before** UTC datetime (optional)
        - For `expired`: filters by expiration date.
        - For `limited` / `on_hold` / `disabled`: filters by last_status_change.
        - For `inactive`: filters by last activity (online_at, or created_at if never online).
        - For `ownerless`: users without an admin (e.g. left behind by a deleted admin); takes no dates and no admin_username.
        - If both dates are omitted, returns all users matching target.
        """

        expired_after, expired_before = await self.validate_dates(query.expired_after, query.expired_before, False)
        if query.admin_username:
            admin_id = (await self.get_validated_admin(db, query.admin_username)).id
        else:
            admin_id = None
        users = await get_expired_users(
            db,
            query=query.model_copy(update={"expired_after": expired_after, "expired_before": expired_before}),
            admin_id=admin_id,
        )
        return [row.username for row in users]

    async def delete_expired_users(
        self,
        db: AsyncSession,
        admin: AdminDetails,
        query: ExpiredUsersQuery,
    ) -> RemoveUsersResponse:
        """
        Delete users who match the cleanup target within the specified date range.

        - **target**: `expired` | `limited` | `on_hold` | `disabled` | `inactive` | `ownerless`
        - **expired_after** / **expired_before** UTC datetime (optional)
        - For `expired`: filters by expiration date.
        - For `limited` / `on_hold` / `disabled`: filters by last_status_change.
        - For `inactive`: filters by last activity (online_at, or created_at if never online).
        - For `ownerless`: users without an admin (e.g. left behind by a deleted admin); takes no dates and no admin_username.
        - **dry_run**: if true, returns the list of users that would be deleted without deleting them.
        """

        expired_after, expired_before = await self.validate_dates(query.expired_after, query.expired_before, False)

        if query.admin_username:
            admin_id = (await self.get_validated_admin(db, query.admin_username)).id
        else:
            admin_id = None
        username_list, node_users = await remove_expired_users(
            db,
            expired_after,
            expired_before,
            admin_id,
            target=query.target,
            dry_run=query.dry_run,
        )
        if not query.dry_run:
            # Active and on_hold users are still on the nodes (the inactive target includes them).
            await sync_remove_users(node_users)
            await self.remove_users_logger(users=username_list, by=admin.username)

        return RemoveUsersResponse(users=username_list, count=len(username_list))

    @staticmethod
    def load_base_user_args(template: UserTemplate) -> dict:
        user_args = {
            "data_limit": template.data_limit,
            "group_ids": template.group_ids,
            "data_limit_reset_strategy": template.data_limit_reset_strategy,
            "status": template.status,
            "hwid_limit": template.hwid_limit,
            "next_plan": None,
        }

        if template.status == UserStatus.active:
            if template.expire_duration:
                user_args["expire"] = dt.now(UTC) + td(seconds=template.expire_duration)
            else:
                user_args["expire"] = 0
        else:
            user_args["expire"] = 0
            user_args["on_hold_expire_duration"] = template.expire_duration
            if template.on_hold_timeout:
                user_args["on_hold_timeout"] = dt.now(UTC) + td(seconds=template.on_hold_timeout)
            else:
                user_args["on_hold_timeout"] = 0

        return user_args

    @staticmethod
    def _apply_template_username_affixes(username: str, user_template: UserTemplate) -> str:
        return (
            f"{user_template.username_prefix if user_template.username_prefix else ''}"
            f"{username}"
            f"{user_template.username_suffix if user_template.username_suffix else ''}"
        )

    def _build_user_create_from_template(
        self,
        user_template: UserTemplate,
        payload: CreateUserFromTemplate,
        apply_template_username_affixes: bool = True,
    ) -> UserCreate:
        new_user_args = self.load_base_user_args(user_template)
        username = payload.username
        if apply_template_username_affixes:
            username = self._apply_template_username_affixes(username, user_template)
        new_user_args["username"] = username

        try:
            new_user = UserCreate(**new_user_args, note=payload.note)
        except ValidationError as e:
            raise HTTPException(status_code=400, detail=self._format_validation_errors(e))

        return new_user

    async def create_user_from_template(
        self, db: AsyncSession, new_template_user: CreateUserFromTemplate, admin: AdminDetails
    ) -> UserResponse:
        user_template = await self._get_validated_template_with_access(db, new_template_user.user_template_id, admin)

        if user_template.is_disabled:
            await self.raise_error("this template is disabled", 403)

        new_user = self._build_user_create_from_template(user_template, new_template_user)

        await self._enforce_template_hwid_limit(db, admin, user_template)
        # Template defines data_limit/expire/etc — only check max_users
        await self._enforce_user_limits(
            db,
            admin,
            check_max_users=True,
            require_finite_data_limit=False,
            require_finite_expire=False,
            require_finite_on_hold_timeout=False,
            require_finite_hwid_limit=False,
        )
        return await self.create_user(db, new_user, admin, skip_role_limits=True)

    async def _modify_user_with_template(
        self, db: AsyncSession, db_user: User, modified_template: ModifyUserByTemplate, admin: AdminDetails
    ) -> UserResponse:
        original_status = db_user.status
        user_template = await self._get_validated_template_with_access(db, modified_template.user_template_id, admin)

        if user_template.is_disabled:
            await self.raise_error("this template is disabled", 403)

        user_args = self.load_base_user_args(user_template)

        try:
            modify_user = UserModify(**user_args, note=modified_template.note)
        except ValidationError as e:
            error_messages = "; ".join([f"{err['loc'][0]}: {err['msg']}" for err in e.errors()])
            await self.raise_error(message=error_messages, code=400)

        await self._enforce_template_hwid_limit(db, admin, user_template)
        validated_groups = await self._prepare_modified_user(db, db_user, modify_user, admin, skip_role_limits=True)

        if user_template.reset_usages:
            suppress_reset_status_change = (
                user_template.status == UserStatus.on_hold and original_status != UserStatus.active
            )
            await self._reset_user_data_usage(
                db,
                db_user,
                admin,
                emit_status_change_notification=not suppress_reset_status_change,
            )

        return await self._apply_modified_user(db, db_user, modify_user, admin, validated_groups=validated_groups)

    async def modify_user_with_template(
        self, db: AsyncSession, username: str, modified_template: ModifyUserByTemplate, admin: AdminDetails
    ) -> UserResponse:
        warnings.warn(
            "modify_user_with_template(username, ...) is deprecated and will be removed in v6.0.0. "
            "Use modify_user_with_template_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_user = await self.get_validated_user(db, username, admin, scope_action="update")
        return await self._modify_user_with_template(db, db_user, modified_template, admin)

    async def modify_user_with_template_by_id(
        self, db: AsyncSession, user_id: int, modified_template: ModifyUserByTemplate, admin: AdminDetails
    ) -> UserResponse:
        db_user = await self.get_validated_user_by_id(db, user_id, admin, scope_action="update")
        return await self._modify_user_with_template(db, db_user, modified_template, admin)

    async def bulk_create_users_from_template(
        self, db: AsyncSession, bulk_users: BulkUsersFromTemplate, admin: AdminDetails
    ) -> BulkUsersCreateResponse:
        template_payload = bulk_users
        user_template = await self._get_validated_template_with_access(db, template_payload.user_template_id, admin)

        if user_template.is_disabled:
            await self.raise_error("this template is disabled", 403)

        await self._enforce_template_hwid_limit(db, admin, user_template)

        if bulk_users.strategy == UsernameGenerationStrategy.random:
            if template_payload.username not in (None, ""):
                await self.raise_error(message="username must be null when strategy is 'random'", code=400)
            base_username = None
        else:
            if not template_payload.username:
                await self.raise_error(message="username is required for sequence strategy", code=400)
            base_username = template_payload.username

        candidate_usernames = await self._generate_usernames(
            base_username=base_username,
            count=bulk_users.count,
            strategy=bulk_users.strategy,
            start_number=bulk_users.start_number,
            username_prefix=user_template.username_prefix,
            username_suffix=user_template.username_suffix,
        )

        def builder(username: str):
            payload = CreateUserFromTemplate(
                username=username,
                user_template_id=template_payload.user_template_id,
                note=template_payload.note,
            )
            return self._build_user_create_from_template(
                user_template,
                payload,
                apply_template_username_affixes=False,
            )

        users_to_create = self._build_bulk_user_models(candidate_usernames, builder)

        groups: list = []
        if users_to_create:
            groups = await self.validate_all_groups(db, users_to_create[0], admin)

        db_admin = await get_admin(db, admin.username, load_users=False, load_usage_logs=False)
        try:
            subscription_urls = await self._persist_bulk_users(
                db,
                admin,
                db_admin,
                users_to_create,
                groups,
                skip_per_user_limits=True,
                commit=False,
                sync=False,
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        created_users = await self._load_users_by_usernames(db, [user.username for user in users_to_create])
        await sync_users(created_users)

        users = [await self.validate_user(db_user) for db_user in created_users]
        asyncio.create_task(notification.bulk_create_users(users, admin))

        return BulkUsersCreateResponse(subscription_urls=subscription_urls, created=len(subscription_urls))

    async def bulk_apply_template_to_users(
        self,
        db: AsyncSession,
        body: BulkUsersApplyTemplate,
        admin: AdminDetails,
    ) -> BulkUsersActionResponse:
        db_users = await self._get_validated_users_by_ids(
            db, body.ids, admin, load_usage_logs=False, scope_action="update"
        )
        user_template = await self._get_validated_template_with_access(db, body.user_template_id, admin)

        if user_template.is_disabled:
            await self.raise_error("this template is disabled", 403)

        await self._enforce_template_hwid_limit(db, admin, user_template)

        prepared_updates = []
        previous = self._notification_snapshots(db_users)
        reset_traffic = {db_user.id: db_user.used_traffic for db_user in db_users} if user_template.reset_usages else {}
        for db_user in db_users:
            original_status = db_user.status
            user_args = self.load_base_user_args(user_template)

            try:
                modify_user = UserModify(**user_args, note=body.note)
            except ValidationError as e:
                error_messages = "; ".join([f"{err['loc'][0]}: {err['msg']}" for err in e.errors()])
                await self.raise_error(message=error_messages, code=400)

            validated_groups = await self._prepare_modified_user(db, db_user, modify_user, admin, skip_role_limits=True)
            prepared_updates.append((db_user, modify_user, validated_groups, original_status))

        modified_user_ids: list[int] = []
        try:
            # The modify below allocates WireGuard IPs, which locks the pool rows before user rows everywhere
            # else: take them before the users are locked, or a concurrent modify can deadlock with us
            await begin_group_edit(db)
            if user_template.reset_usages:
                # One set-based reset for all users; it reloads them, so each one below is edited from fresh state
                await bulk_reset_user_data_usage(
                    db,
                    [db_user for db_user, *_ in prepared_updates],
                    clean_chart_data=(await general_settings()).usage.reset_usage_clean_chart_data,
                    commit=False,
                )
            else:
                # The modify below locks one user at a time: take all of them in id order first
                await lock_users(db, [db_user.id for db_user, *_ in prepared_updates])

            for db_user, modified_user_model, validated_groups, _ in prepared_updates:
                self._apply_explicit_null_hwid_limit(db_user, modified_user_model)
                await reload_user_access(db, db_user, modified_user_model)
                await crud_modify_user(
                    db,
                    db_user,
                    modified_user_model,
                    groups=validated_groups,
                    commit=False,
                )
                if db_user.id is not None:
                    modified_user_ids.append(db_user.id)

            await db.commit()
        except Exception:
            await db.rollback()
            raise

        modified_db_users = await self._load_users_by_ids(db, modified_user_ids)
        await sync_users(modified_db_users)

        users = [await self.validate_user(db_user) for db_user in modified_db_users]
        users_by_id = {user.id: user for user in users}
        modified: list[UserNotificationResponse] = []
        reset: list[UserNotificationResponse] = []
        status_changed: list[UserNotificationResponse] = []
        for db_user, _, _, original_status in prepared_updates:
            user = users_by_id.get(db_user.id)
            if user is None:
                continue
            if user_template.reset_usages:
                reset.append(user)
                logger.info(f'User "{user.username}" usage was reset by admin "{admin.username}"')
            modified.append(user)
            logger.info(f'User "{user.username}" with id "{user.id}" modified by admin "{admin.username}"')
            if user.status != original_status:
                status_changed.append(user)
                old_status_value = getattr(original_status, "value", original_status)
                new_status_value = getattr(user.status, "value", user.status)
                logger.info(f'User "{user.username}" status changed from "{old_status_value}" to "{new_status_value}"')
        asyncio.create_task(notification.bulk_user_status_change(status_changed, admin))
        asyncio.create_task(notification.bulk_reset_user_data_usage(reset, admin, reset_traffic))
        asyncio.create_task(notification.bulk_modify_users(modified, admin, previous))

        return self._build_bulk_action_response(users)

    async def _prepare_bulk_limit_update(
        self, db: AsyncSession, bulk_model: BulkUser, admin: AdminDetails, field: Literal["expire", "data_limit"]
    ) -> dict:
        """Check write access and validate every final value before a guarded batch update."""
        if not _has_permission(admin, "users", "update") or not is_scope_all(admin, "users", "update"):
            await self.raise_error(message="All-user update permission is required", code=403, db=db)
        await self._enforce_manual_user_write_access(admin, db)
        bound = BULK_EXPIRE_AMOUNT_BOUND if field == "expire" else BULK_DATA_LIMIT_AMOUNT_BOUND
        if not -bound <= bulk_model.amount <= bound:
            await self.raise_error(message=f"Bulk {field} amount must be between {-bound} and {bound}", code=422, db=db)
        if admin.is_owner:
            return {}

        limits = get_effective_limits(admin)
        minimum = getattr(limits, f"{field}_min")
        maximum = getattr(limits, f"{field}_max")
        if minimum is None and maximum is None:
            return {}

        targets = await get_bulk_user_limit_targets(db, bulk_model, field, lock=not bulk_model.dry_run)
        now = datetime.now(UTC)
        for _, value in targets:
            final_value = (
                fix_datetime_timezone(value) + td(seconds=bulk_model.amount)
                if field == "expire"
                else value + bulk_model.amount
            )
            await self._enforce_user_limits(
                db,
                admin,
                **{field: final_value},
                require_finite_data_limit=field == "data_limit",
                require_finite_expire=field == "expire",
                require_finite_on_hold_timeout=False,
                require_finite_hwid_limit=False,
                reference_time=now,
            )
        if field == "expire":
            minimum = now + td(seconds=minimum) if minimum is not None else None
            maximum = now + td(seconds=maximum) if maximum is not None else None
        return {"target_ids": [user_id for user_id, _ in targets], "minimum": minimum, "maximum": maximum}

    async def bulk_modify_expire(self, db: AsyncSession, bulk_model: BulkUser, admin: AdminDetails):
        """Adjust finite expirations atomically within the actor's role and override limits."""
        constraints = await self._prepare_bulk_limit_update(db, bulk_model, admin, "expire")
        if bulk_model.dry_run:
            n = len(constraints["target_ids"]) if constraints else await count_bulk_expire_targets(db, bulk_model)
            return BulkOperationDryRunResponse(affected_users=n)
        try:
            users, users_count = await update_users_expire(db, bulk_model, **constraints)
        except BulkUserUpdateConflict as exc:
            await self.raise_error(message=str(exc), code=409, db=db)
        await sync_users(users)

        if self.operator_type in (OperatorType.API, OperatorType.WEB):
            return {"detail": f"operation has been successfuly done on {users_count} users"}
        return users_count

    async def bulk_modify_datalimit(self, db: AsyncSession, bulk_model: BulkUser, admin: AdminDetails):
        """Adjust finite quotas atomically within the actor's role and override limits."""
        constraints = await self._prepare_bulk_limit_update(db, bulk_model, admin, "data_limit")
        if bulk_model.dry_run:
            n = len(constraints["target_ids"]) if constraints else await count_bulk_datalimit_targets(db, bulk_model)
            return BulkOperationDryRunResponse(affected_users=n)
        try:
            users, users_count = await update_users_datalimit(db, bulk_model, **constraints)
        except BulkUserUpdateConflict as exc:
            await self.raise_error(message=str(exc), code=409, db=db)
        await sync_users(users)

        if self.operator_type in (OperatorType.API, OperatorType.WEB):
            return {"detail": f"operation has been successfuly done on {users_count} users"}
        return users_count

    async def _get_users_sub_update_list(
        self, db: AsyncSession, db_user: User, offset: int = 0, limit: int = 10
    ) -> UserSubscriptionUpdateList:
        user_sub_data, count = await get_users_sub_update_list(db, user_id=db_user.id, offset=offset, limit=limit)
        return UserSubscriptionUpdateList(updates=user_sub_data, count=count)

    async def get_users_sub_update_list(
        self, db: AsyncSession, username: str, admin: AdminDetails, offset: int = 0, limit: int = 10
    ) -> UserSubscriptionUpdateList:
        warnings.warn(
            "get_users_sub_update_list(username, ...) is deprecated and will be removed in v6.0.0. "
            "Use get_users_sub_update_list_by_id(user_id, ...).",
            DeprecationWarning,
            stacklevel=2,
        )
        db_user = await self.get_validated_user(db, username, admin)
        return await self._get_users_sub_update_list(db, db_user, offset, limit)

    async def get_users_sub_update_list_by_id(
        self, db: AsyncSession, user_id: int, admin: AdminDetails, offset: int = 0, limit: int = 10
    ) -> UserSubscriptionUpdateList:
        db_user = await self.get_validated_user_by_id(db, user_id, admin)
        return await self._get_users_sub_update_list(db, db_user, offset, limit)

    async def get_users_sub_update_chart(
        self,
        db: AsyncSession,
        admin: AdminDetails,
        user_id: int | None = None,
        username: str | None = None,
        admin_id: int | None = None,
        period: Period = Period.hour,
        start: dt | None = None,
        end: dt | None = None,
    ) -> UserSubscriptionUpdateChart:
        start, end = await self.validate_dates(start, end, True, period=period)
        resolved_user_id: int | None = None
        resolved_admin_id: int | None = None

        if user_id is not None:
            db_user = await self.get_validated_user_by_id(db, user_id, admin)
            resolved_user_id = db_user.id
        elif username:
            warnings.warn(
                "username filter for get_users_sub_update_chart(...) is deprecated and will be removed in v6.0.0. "
                "Use user_id instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            db_user = await self.get_validated_user(db, username, admin)
            resolved_user_id = db_user.id
        else:
            if admin_id:
                can_read_admins = False
                try:
                    enforce_permission(admin, "admins", "read")
                    can_read_admins = True
                except PermissionDenied:
                    pass
                if not can_read_admins and admin_id != admin.id:
                    await self.raise_error(message="You're not allowed", code=403)
                elif can_read_admins and admin_id != admin.id:
                    await self.get_validated_admin_by_id(db, admin_id)
                resolved_admin_id = admin_id
            else:
                resolved_admin_id = get_scope_admin_id(admin, "users", "read")

        agent_stats = await get_users_subscription_agent_stats(
            db,
            start=start,
            end=end,
            period=period,
            user_id=resolved_user_id,
            admin_id=resolved_admin_id,
        )
        # The period rows already contain every update in the requested range,
        # so derive pie totals from them instead of scanning the same history a
        # second time solely for totals.
        agent_totals: Counter[str] = Counter()
        for row in agent_stats:
            agent_totals[row.get("agent") or ""] += int(row.get("count") or 0)

        return self._build_user_agent_chart(
            list(agent_totals.items()),
            start=start,
            end=end,
            agent_stats=agent_stats,
            period=period,
        )

    @classmethod
    def _build_user_agent_chart(
        cls,
        agent_counts: list[tuple[str, int]],
        *,
        start: dt,
        end: dt,
        agent_stats: list[dict] | None = None,
        period: Period | None = None,
    ) -> UserSubscriptionUpdateChart:
        counts = Counter()
        display_names: dict[str, str] = {}

        for agent, count in agent_counts:
            normalized = cls._normalize_user_agent(agent)
            key = normalized.lower()
            counts[key] += count
            display_names.setdefault(key, normalized)

        total = sum(counts.values())
        segments = [
            UserSubscriptionUpdateChartSegment(
                name=display_names[key],
                count=count,
                percentage=round((count / total) * 100, 2) if total else 0.0,
            )
            for key, count in counts.most_common()
        ]

        stats: list[UserSubscriptionUpdateChartStat] = []
        if agent_stats:
            period_counts: Counter[tuple[dt, str]] = Counter()
            for row in agent_stats:
                normalized = cls._normalize_user_agent(row.get("agent") or "")
                key = normalized.lower()
                display_names.setdefault(key, normalized)
                period_start = row.get("period_start")
                if period_start is None:
                    continue
                period_counts[(period_start, key)] += int(row.get("count") or 0)

            stats = [
                UserSubscriptionUpdateChartStat(
                    agent=display_names[key],
                    count=count,
                    period_start=period_start,
                )
                for (period_start, key), count in sorted(period_counts.items(), key=lambda item: item[0][0])
            ]

        return UserSubscriptionUpdateChart(
            total=total,
            segments=segments,
            period=period,
            start=start,
            end=end,
            stats=stats,
        )

    @staticmethod
    def _normalize_user_agent(user_agent: str) -> str:
        if not user_agent:
            return "Unknown"

        cleaned = user_agent.strip()
        if not cleaned:
            return "Unknown"

        tokens = [token for token in _USER_AGENT_SPLIT_RE.split(cleaned) if token]

        for token in tokens:
            if _VERSION_TOKEN_RE.fullmatch(token):
                continue

            sanitized = token.strip("-_")
            if sanitized:
                return sanitized

        return "Unknown"
