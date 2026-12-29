from datetime import UTC, datetime

from sqlalchemy import Row, case, delete, func, not_, or_, select, update
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.exc import DetachedInstanceError

from app.db.base import begin_immediate_if_sqlite
from app.db.crud.general import (
    fetch_simple_list,
    get_scoped_user_usage,
)
from app.db.crud.locking import locked_in_id_order
from app.db.crud.user import NODE_SERVED_STATUSES, MovedUsers, delete_matching_users, move_users_to_admin
from app.db.models import (
    Admin,
    AdminNotificationReminder,
    AdminPasskey,
    AdminRole,
    AdminUsageLogs,
    APIKey,
    NodeUserUsage,
    PasskeyChallenge,
    ReminderType,
    User,
)
from app.models.admin import (
    AdminCreate,
    AdminDetails,
    AdminListQuery,
    AdminModify,
    AdminRoleData,
    AdminSimpleListQuery,
    AdminSimpleSortField,
    AdminSimpleSortOption,
    AdminSortField,
    AdminSortOption,
    AdminStatus,
    hash_password,
)
from app.models.admin_role import RoleLimits
from app.models.stats import Period, UserUsageStatsList
from app.utils.logger import get_logger

logger = get_logger("admin-crud")


async def _load_admin_non_role_attrs(
    admin: Admin,
    *,
    load_users: bool = True,
    load_usage_logs: bool = True,
):
    try:
        if load_users:
            await admin.awaitable_attrs.users
        if load_usage_logs:
            await admin.awaitable_attrs.usage_logs
    except AttributeError:
        pass


def build_admin_details(
    db_admin: Admin,
    *,
    total_users: int | None = None,
    reseted_usage: int | None = None,
    include_loaded_metrics: bool = False,
) -> AdminDetails:
    used_traffic = int(db_admin.used_traffic or 0)
    if include_loaded_metrics:
        if total_users is None:
            total_users = db_admin.total_users
        if reseted_usage is None:
            reseted_usage = db_admin.reseted_usage

    role = None
    if "role" in getattr(db_admin, "__dict__", {}):
        try:
            role = AdminRoleData.model_validate(db_admin.role) if db_admin.role is not None else None
        except DetachedInstanceError, InvalidRequestError:
            role = None

    return AdminDetails(
        id=db_admin.id,
        username=db_admin.username,
        total_users=int(total_users or 0),
        used_traffic=used_traffic,
        data_limit=db_admin.data_limit,
        status=db_admin.status,
        telegram_id=db_admin.telegram_id,
        discord_webhook=db_admin.discord_webhook,
        sub_domain=db_admin.sub_domain,
        profile_title=db_admin.profile_title,
        support_url=db_admin.support_url,
        custom_variables=db_admin.custom_variables or [],
        note=db_admin.note,
        notification_enable=db_admin.notification_enable,
        sub_template=db_admin.sub_template,
        lifetime_used_traffic=None if reseted_usage is None else int(reseted_usage or 0) + used_traffic,
        role=role,
        parent_id=db_admin.parent_id,
        permission_overrides=RoleLimits.model_validate(db_admin.permission_overrides)
        if db_admin.permission_overrides
        else None,
    )


async def load_admin_attrs(
    admin: Admin,
    load_users: bool = True,
    load_usage_logs: bool = True,
    load_role: bool = True,
):
    try:
        if load_users:
            await admin.awaitable_attrs.users
        if load_usage_logs:
            await admin.awaitable_attrs.usage_logs
        if load_role:
            await admin.awaitable_attrs.role
    except AttributeError:
        pass


def _build_admin_sort_clause(sort_option: AdminSortOption):
    field_map = {
        AdminSortField.username: Admin.username,
        AdminSortField.created_at: Admin.created_at,
        AdminSortField.used_traffic: Admin.used_traffic,
    }
    column = field_map[sort_option.field]
    return column.desc() if sort_option.value.startswith("-") else column.asc()


def _build_admin_simple_sort_clause(sort_option: AdminSimpleSortOption):
    field_map = {
        AdminSimpleSortField.id: Admin.id,
        AdminSimpleSortField.username: Admin.username,
    }
    column = field_map[sort_option.field]
    return column.desc() if sort_option.value.startswith("-") else column.asc()


async def get_admin(
    db: AsyncSession,
    username: str,
    *,
    load_users: bool = True,
    load_usage_logs: bool = True,
    load_role: bool = True,
) -> Admin:
    stmt = select(Admin).where(Admin.username == username)
    if load_role:
        stmt = stmt.options(joinedload(Admin.role))
    admin = (await db.execute(stmt)).unique().scalar_one_or_none()
    if admin:
        await _load_admin_non_role_attrs(admin, load_users=load_users, load_usage_logs=load_usage_logs)
    return admin


async def create_admin(db: AsyncSession, admin: AdminCreate) -> Admin:
    """
    Creates a new admin in the database.

    Args:
        db (AsyncSession): Database session.
        admin (AdminCreate): The admin creation data.

    Returns:
        Admin: The created admin object.
    """
    db_admin = Admin(**admin.model_dump(exclude={"password"}), hashed_password=await hash_password(admin.password))
    db.add(db_admin)
    await db.commit()
    await db.refresh(db_admin)
    await load_admin_attrs(db_admin)
    return db_admin


async def update_admin(db: AsyncSession, db_admin: Admin, modified_admin: AdminModify) -> Admin:
    """
    Updates an admin's details.

    Args:
        db (AsyncSession): Database session.
        dbadmin (Admin): The admin object to be updated.
        modified_admin (AdminModify): The modified admin data.

    Returns:
        Admin: The updated admin object.
    """
    if modified_admin.status is not None and modified_admin.status != db_admin.status:
        db_admin.status = modified_admin.status
        db_admin.last_status_change = datetime.now(UTC)
    if modified_admin.data_limit is not None:
        db_admin.data_limit = modified_admin.data_limit if modified_admin.data_limit > 0 else None
        # Recompute limited/active based on new data_limit — never touch disabled
        if db_admin.status != AdminStatus.disabled:
            should_be_limited = (
                db_admin.data_limit is not None
                and db_admin.data_limit > 0
                and db_admin.used_traffic >= db_admin.data_limit
            )
            new_status = AdminStatus.limited if should_be_limited else AdminStatus.active
            if db_admin.status != new_status:
                db_admin.status = new_status
                db_admin.last_status_change = datetime.now(UTC)
        # Re-arm the usage warnings that are above the usage under the new limit.
        usage_percentage = db_admin.used_traffic * 100 / db_admin.data_limit if db_admin.data_limit else 0
        await delete_admin_notification_reminders(db, db_admin.id, ReminderType.data_usage, usage_percentage)
    if modified_admin.password is not None:
        db_admin.hashed_password = await hash_password(modified_admin.password)
        db_admin.password_reset_at = datetime.now(UTC)
    if modified_admin.role_id is not None:
        db_admin.role_id = modified_admin.role_id
    if modified_admin.parent_id is not None:
        db_admin.parent_id = modified_admin.parent_id or None
    if modified_admin.permission_overrides is not None:
        db_admin.permission_overrides = modified_admin.permission_overrides.model_dump()
    if modified_admin.telegram_id is not None:
        db_admin.telegram_id = modified_admin.telegram_id
    if modified_admin.discord_webhook is not None:
        db_admin.discord_webhook = modified_admin.discord_webhook
    if modified_admin.sub_template is not None:
        db_admin.sub_template = modified_admin.sub_template
    if modified_admin.sub_domain is not None:
        db_admin.sub_domain = modified_admin.sub_domain
    if modified_admin.support_url is not None:
        db_admin.support_url = modified_admin.support_url
    if modified_admin.profile_title is not None:
        db_admin.profile_title = modified_admin.profile_title
    if modified_admin.custom_variables is not None:
        db_admin.custom_variables = [variable.model_dump() for variable in modified_admin.custom_variables]
    if modified_admin.note is not None:
        db_admin.note = modified_admin.note
    if modified_admin.notification_enable is not None:
        db_admin.notification_enable = modified_admin.notification_enable.model_dump()

    await db.commit()
    await db.refresh(db_admin)
    await load_admin_attrs(db_admin)
    return db_admin


async def _hand_over_child_admins(db: AsyncSession, admin_ids: list[int]) -> None:
    """Give the admins that belong to the ones being deleted to the closest parent that stays. Does not commit.

    They keep counting for that parent's max_admins: otherwise deleting an admin in between would free the place
    while its admins live on.
    """
    parents = dict((await db.execute(select(Admin.id, Admin.parent_id).where(Admin.id.in_(admin_ids)))).tuples().all())
    for admin_id, heir in parents.items():
        seen = {admin_id}
        while heir in parents:
            # The owner can make two admins belong to each other.
            heir = None if heir in seen else parents[heir]
            seen.add(heir)
        await db.execute(
            update(Admin)
            .where(locked_in_id_order(db, Admin, Admin.parent_id == admin_id, Admin.id.not_in(admin_ids)))
            .values(parent_id=case((Admin.id == heir, None), else_=heir) if heir is not None else None)
            .execution_options(synchronize_session=False)
        )


async def remove_admin(db: AsyncSession, dbadmin: Admin) -> None:
    """
    Removes an admin from the database.

    Args:
        db (AsyncSession): Database session.
        dbadmin (Admin): The admin object to be removed.
    """
    await db.execute(delete(APIKey).where(APIKey.admin_id == dbadmin.id))
    await db.execute(delete(PasskeyChallenge).where(PasskeyChallenge.admin_id == dbadmin.id))
    await _hand_over_child_admins(db, [dbadmin.id])
    await db.delete(dbadmin)
    await db.commit()


async def get_admin_by_id(
    db: AsyncSession,
    id: int,
    *,
    load_users: bool = True,
    load_usage_logs: bool = True,
    load_role: bool = True,
) -> Admin:
    stmt = select(Admin).where(Admin.id == id)
    if load_role:
        stmt = stmt.options(joinedload(Admin.role))
    admin = (await db.execute(stmt)).unique().scalar_one_or_none()
    if admin:
        await _load_admin_non_role_attrs(admin, load_users=load_users, load_usage_logs=load_usage_logs)
    return admin


async def get_admin_by_telegram_id(
    db: AsyncSession,
    telegram_id: int,
    *,
    load_users: bool = True,
    load_usage_logs: bool = True,
    load_role: bool = True,
) -> Admin:
    stmt = select(Admin).where(Admin.telegram_id == telegram_id).order_by(Admin.id.asc()).limit(2)
    if load_role:
        stmt = stmt.options(selectinload(Admin.role))
    admins = (await db.execute(stmt)).scalars().all()
    if len(admins) > 1:
        logger.error(
            "Duplicate telegram_id found for admins; using earliest record",
            extra={"telegram_id": telegram_id, "admin_ids": [admin.id for admin in admins]},
        )
    admin = admins[0] if admins else None
    if admin:
        await _load_admin_non_role_attrs(admin, load_users=load_users, load_usage_logs=load_usage_logs)
    return admin


async def find_admins_by_telegram_id(
    db: AsyncSession,
    telegram_id: int,
    *,
    exclude_admin_id: int | None = None,
    limit: int | None = None,
) -> list[Admin]:
    stmt = select(Admin).where(Admin.telegram_id == telegram_id).order_by(Admin.id.asc())
    if exclude_admin_id is not None:
        stmt = stmt.where(Admin.id != exclude_admin_id)
    if limit is not None:
        stmt = stmt.limit(limit)
    return (await db.execute(stmt)).scalars().all()


def _in_admin_scope(scope_admin_id: int):
    """Scope OWN on admins: the admin itself and the admins that belong to it."""
    return or_(Admin.id == scope_admin_id, Admin.parent_id == scope_admin_id)


async def get_admins(
    db: AsyncSession,
    query: AdminListQuery,
    return_with_count: bool = False,
    compact: bool = False,
    include_owner: bool = True,
    load_role: bool = True,
    scope_admin_id: int | None = None,
) -> list[Admin] | tuple[list[Admin], int, int, int, int]:
    """
    Retrieves a list of admins with optional filters and pagination.

    Args:
        db (AsyncSession): Database session.
        query: Structured admin list query.
        return_with_count (bool): If True, returns tuple with (admins, total, active, disabled, limited).
        scope_admin_id (int | None): Only this admin and the admins that belong to it, if set.

    Returns:
        List[Admin] | tuple[list[Admin], int, int, int, int]:
            A list of admin objects or tuple with counts (total, active, disabled, limited).
    """
    params = query
    total = None
    active = None
    disabled = None

    if return_with_count:
        counts_stmt = select(
            func.count(Admin.id).label("total"),
            func.sum(case((Admin.status == AdminStatus.active, 1), else_=0)).label("active"),
            func.sum(case((Admin.status == AdminStatus.disabled, 1), else_=0)).label("disabled"),
            func.sum(case((Admin.status == AdminStatus.limited, 1), else_=0)).label("limited"),
        )
        if params.ids:
            counts_stmt = counts_stmt.where(Admin.id.in_(params.ids))
        if params.usernames:
            counts_stmt = counts_stmt.where(Admin.username.in_(params.usernames))
        if params.username:
            counts_stmt = counts_stmt.where(Admin.username.ilike(f"%{params.username}%"))
        if not include_owner:
            counts_stmt = counts_stmt.where(Admin.role.has(AdminRole.is_owner.is_(False)))
        if scope_admin_id is not None:
            counts_stmt = counts_stmt.where(_in_admin_scope(scope_admin_id))

        result = await db.execute(counts_stmt)
        row = result.one()
        total = row.total or 0
        active = row.active or 0
        disabled = row.disabled or 0
        limited = row.limited or 0

    if compact:
        users_count_subq = (
            select(User.admin_id.label("admin_id"), func.count(User.id).label("total_users"))
            .group_by(User.admin_id)
            .subquery()
        )
        reset_usage_subq = (
            select(
                AdminUsageLogs.admin_id.label("admin_id"),
                func.coalesce(func.sum(AdminUsageLogs.used_traffic_at_reset), 0).label("reseted_usage"),
            )
            .group_by(AdminUsageLogs.admin_id)
            .subquery()
        )

        stmt = select(
            Admin,
            func.coalesce(users_count_subq.c.total_users, 0).label("total_users"),
            func.coalesce(reset_usage_subq.c.reseted_usage, 0).label("reseted_usage"),
        )
        stmt = stmt.outerjoin(users_count_subq, users_count_subq.c.admin_id == Admin.id)
        stmt = stmt.outerjoin(reset_usage_subq, reset_usage_subq.c.admin_id == Admin.id)
    else:
        stmt = select(Admin)

    if load_role:
        stmt = stmt.options(selectinload(Admin.role))

    # For non-compact path, eagerly load users and usage_logs to avoid N+1 queries
    if not compact:
        stmt = stmt.options(
            selectinload(Admin.users),
            selectinload(Admin.usage_logs),
        )

    # Apply filters consistently
    if params.ids:
        stmt = stmt.where(Admin.id.in_(params.ids))
    if params.usernames:
        stmt = stmt.where(Admin.username.in_(params.usernames))
    if params.username:
        stmt = stmt.where(Admin.username.ilike(f"%{params.username}%"))
    if not include_owner:
        stmt = stmt.where(Admin.role.has(AdminRole.is_owner.is_(False)))
    if scope_admin_id is not None:
        stmt = stmt.where(_in_admin_scope(scope_admin_id))

    # Apply sorting
    if params.sort:
        stmt = stmt.order_by(*[_build_admin_sort_clause(sort_option) for sort_option in params.sort])

    # Apply pagination
    if params.offset is not None:
        stmt = stmt.offset(params.offset)
    if params.limit is not None:
        stmt = stmt.limit(params.limit)

    if compact:
        rows = (await db.execute(stmt)).unique().all()
        admins = []
        for admin, total_users, reseted_usage in rows:
            admins.append(build_admin_details(admin, total_users=total_users, reseted_usage=reseted_usage))
    else:
        # users, usage_logs, and role already eagerly loaded via selectinload above
        admins = list((await db.execute(stmt)).unique().scalars().all())

    if return_with_count:
        return admins, total, active, disabled, limited
    return admins


async def get_admins_simple(
    db: AsyncSession,
    query: AdminSimpleListQuery,
    include_owner: bool = True,
    scope_admin_id: int | None = None,
) -> tuple[list[tuple[int, str]], int]:
    """
    Retrieves lightweight admin data with only id and username.

    Args:
        db: Database session.
        query: Structured lightweight admin query.
        scope_admin_id: Only this admin and the admins that belong to it, if set.

    Returns:
        Tuple of (list of (id, username) tuples, total_count).
    """
    stmt = select(Admin.id, Admin.username)

    if query.ids:
        stmt = stmt.where(Admin.id.in_(query.ids))
    if query.usernames:
        stmt = stmt.where(Admin.username.in_(query.usernames))
    if query.search:
        stmt = stmt.where(Admin.username.ilike(f"%{query.search}%"))
    if not include_owner:
        stmt = stmt.where(Admin.role.has(AdminRole.is_owner.is_(False)))
    if scope_admin_id is not None:
        stmt = stmt.where(_in_admin_scope(scope_admin_id))

    if query.sort:
        stmt = stmt.order_by(*[_build_admin_simple_sort_clause(sort_option) for sort_option in query.sort])

    return await fetch_simple_list(
        db,
        stmt,
        all_rows=query.all,
        offset=query.offset,
        limit=query.limit,
    )


async def get_usage_percentage_reached_admins(
    db: AsyncSession,
    percentage: int,
    admin_ids: list[int] | None = None,
) -> list[Admin]:
    """Get active admins who reached a usage threshold and have no reminder for that threshold."""
    if admin_ids is not None and not admin_ids:
        return []

    existing_reminder_subq = (
        select(AdminNotificationReminder.admin_id)
        .where(
            AdminNotificationReminder.admin_id == Admin.id,
            AdminNotificationReminder.type == ReminderType.data_usage,
            AdminNotificationReminder.threshold == percentage,
        )
        .exists()
    )

    stmt = (
        select(Admin)
        .options(selectinload(Admin.role))
        .where(
            Admin.status == AdminStatus.active,
            Admin.data_limit.isnot(None),
            Admin.data_limit > 0,
            (Admin.used_traffic * 100) >= (Admin.data_limit * percentage),
            not_(existing_reminder_subq),
        )
    )

    if admin_ids is not None:
        stmt = stmt.where(Admin.id.in_(admin_ids))

    return list((await db.execute(stmt)).scalars().all())


async def bulk_create_admin_notification_reminders(db: AsyncSession, reminder_data: list[dict]) -> list[dict]:
    """Bulk-insert admin reminder rows after successful sends."""
    if not reminder_data:
        return []

    # De-duplicate input list to preserve only the first occurrence
    seen_input = set()
    unique_reminder_data = []
    for data in reminder_data:
        key = (data["admin_id"], data["type"], data["threshold"])
        if key not in seen_input:
            seen_input.add(key)
            unique_reminder_data.append(data)

    admin_ids = {d["admin_id"] for d in unique_reminder_data}
    types = {d["type"] for d in unique_reminder_data}

    # Lock the Admin rows to serialize reminder checks/creation for these admins
    await db.execute(select(Admin.id).where(Admin.id.in_(list(admin_ids))).order_by(Admin.id).with_for_update())

    # Fetch existing reminders that match these criteria
    stmt = select(AdminNotificationReminder).where(
        AdminNotificationReminder.admin_id.in_(list(admin_ids)),
        AdminNotificationReminder.type.in_(list(types)),
    )
    result = await db.execute(stmt)
    existing = {(r.admin_id, r.type, r.threshold) for r in result.scalars().all()}

    to_insert = []
    inserted_data = []
    for data in unique_reminder_data:
        key = (data["admin_id"], data["type"], data["threshold"])
        if key not in existing:
            to_insert.append(AdminNotificationReminder(**data))
            inserted_data.append(data)

    if to_insert:
        db.add_all(to_insert)
        await db.commit()

    return inserted_data


async def delete_admin_notification_reminders(
    db: AsyncSession,
    admin_id: int,
    reminder_type: ReminderType,
    above_threshold: float | None = None,
) -> None:
    """Delete persisted admin reminders for a specific type (used when re-arming thresholds).

    With above_threshold, only reminders for higher thresholds are deleted.
    """
    conditions = [AdminNotificationReminder.admin_id == admin_id, AdminNotificationReminder.type == reminder_type]
    if above_threshold is not None:
        conditions.append(AdminNotificationReminder.threshold > above_threshold)
    await db.execute(delete(AdminNotificationReminder).where(*conditions))


async def get_active_to_limited_admins(db: AsyncSession) -> list[Admin]:
    """Return ALL active admins that have exceeded their data_limit (for status flip)."""
    stmt = (
        select(Admin)
        .options(selectinload(Admin.role))
        .where(
            Admin.status == AdminStatus.active,
            Admin.data_limit.isnot(None),
            Admin.data_limit > 0,
            Admin.used_traffic >= Admin.data_limit,
        )
    )
    return list((await db.execute(stmt)).scalars().all())


async def update_admin_status(db: AsyncSession, db_admin: Admin, new_status: AdminStatus) -> Admin:
    """
    Update an admin's status and record the transition time.

    Args:
        db: Database session.
        db_admin: The admin to update.
        new_status: The new status to set.

    Returns:
        Admin: The updated admin object.
    """
    db_admin.status = new_status
    db_admin.last_status_change = datetime.now(UTC)
    await db.commit()
    await db.refresh(db_admin)
    await load_admin_attrs(db_admin)
    return db_admin


async def reset_admin_usage(db: AsyncSession, db_admin: Admin) -> Admin:
    """
    Retrieves an admin's usage by their username.
    Args:
        db (AsyncSession): Database session.
        db_admin (Admin): The admin object to be updated.
    Returns:
        Admin: The updated admin.
    """
    await delete_admin_notification_reminders(db, db_admin.id, ReminderType.data_usage)

    logged = (
        await db.execute(select(Admin.used_traffic).where(Admin.id == db_admin.id).with_for_update())
    ).scalar_one()

    if logged != 0:
        db.add(AdminUsageLogs(admin_id=db_admin.id, used_traffic_at_reset=logged))
        await db.execute(
            update(Admin)
            .where(Admin.id == db_admin.id)
            .values(used_traffic=Admin.used_traffic - logged)
            .execution_options(synchronize_session=False)
        )

        # After reset, used_traffic = 0 so the admin is no longer limited
        if db_admin.status == AdminStatus.limited:
            db_admin.status = AdminStatus.active
            db_admin.last_status_change = datetime.now(UTC)

    await db.commit()
    await db.refresh(db_admin)
    await db.refresh(db_admin, attribute_names=["usage_logs"])
    await load_admin_attrs(db_admin)
    return db_admin


async def get_admin_usages(
    db: AsyncSession,
    admin_id: int | None,
    start: datetime,
    end: datetime,
    period: Period,
    node_id: int | None = None,
    group_by_node: bool = False,
) -> UserUsageStatsList:
    """
    Retrieves aggregated usage data for an admin's users within a specified time range,
    grouped by the specified time period.
    Groups data by periods in the timezone of the start/end parameters.

    Args:
        db (AsyncSession): Database session for querying.
        admin_id (int | None): Admin ID to filter users by. If None, include all admins.
        start (datetime): Start of the period (with timezone).
        end (datetime): End of the period (with timezone).
        period (Period): Time period to group by ('minute', 'hour', 'day', 'month').
        node_id (Optional[int]): Filter results by specific node ID if provided.

    Returns:
        UserUsageStatsList: Aggregated usage data for each period.
    """
    return await get_scoped_user_usage(
        db,
        start,
        end,
        period,
        node_id,
        group_by_node,
        source=NodeUserUsage.__table__.join(User, User.id == NodeUserUsage.user_id),
        scope_filter=User.admin_id == admin_id if admin_id is not None else None,
    )


async def update_owner_password(db: AsyncSession, owner: Admin, new_password: str) -> Admin:
    """Reset the owner's password. All DB work stays in the CRUD layer."""
    owner.hashed_password = await hash_password(new_password)
    owner.password_reset_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(owner)
    await load_admin_attrs(owner)
    return owner


async def get_owner(db: AsyncSession) -> Admin | None:
    """Return the owner admin (role_id=1), or None if not found."""
    return (await db.execute(select(Admin).where(Admin.role_id == 1))).scalar_one_or_none()


async def owner_exists(db: AsyncSession) -> bool:
    """Return whether at least one owner admin exists."""
    return (await db.execute(select(func.count(Admin.id)).where(Admin.role_id == 1))).scalar_one() > 0


class OwnerUpgradeError(Exception):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


async def upgrade_admin_to_owner(db: AsyncSession, username: str) -> Admin:
    """Promote an existing admin to owner."""
    target_admin = (await db.execute(select(Admin).where(Admin.username == username))).scalar_one_or_none()
    if target_admin is None:
        raise OwnerUpgradeError("admin not found")

    target_admin.role_id = 1
    target_admin.parent_id = None
    await db.commit()
    await db.refresh(target_admin)
    await load_admin_attrs(target_admin)
    return target_admin


async def get_admins_count(db: AsyncSession) -> int:
    """
    Retrieves the total count of admins.

    Args:
        db (AsyncSession): Database session.

    Returns:
        int: The total number of admins.
    """
    count = (await db.execute(select(func.count(Admin.id)))).scalar_one()
    return count


async def get_child_admins_count(db: AsyncSession, admin_id: int) -> int:
    """Return the number of admins that belong to the given admin."""
    return (await db.execute(select(func.count(Admin.id)).where(Admin.parent_id == admin_id))).scalar_one()


async def _delete_admin_rows(db: AsyncSession, admin_ids: list[int]) -> None:
    """Delete admins and every row they own, leaving any remaining users without an owner. Does not commit."""
    # SQLite runs without foreign key enforcement, so ON DELETE CASCADE never fires there, and it can hand
    # a freed id to the next admin. Delete every admin-owned row here, or a leftover passkey signs in as
    # whoever gets the id next.
    await db.execute(
        update(User).where(locked_in_id_order(db, User, User.admin_id.in_(admin_ids))).values(admin_id=None)
    )
    await db.execute(delete(APIKey).where(APIKey.admin_id.in_(admin_ids)))
    await db.execute(delete(AdminPasskey).where(AdminPasskey.admin_id.in_(admin_ids)))
    await db.execute(delete(PasskeyChallenge).where(PasskeyChallenge.admin_id.in_(admin_ids)))
    await db.execute(delete(AdminNotificationReminder).where(AdminNotificationReminder.admin_id.in_(admin_ids)))
    await db.execute(delete(AdminUsageLogs).where(AdminUsageLogs.admin_id.in_(admin_ids)))
    await _hand_over_child_admins(db, admin_ids)
    await db.execute(delete(Admin).where(Admin.id.in_(admin_ids)))


async def remove_admins(db: AsyncSession, admin_ids: list[int]) -> None:
    """
    Removes multiple admins from the database by ID. Their users are kept without an owner.

    Args:
        db (AsyncSession): Database session.
        admin_ids (list[int]): List of admin IDs to remove.
    """
    if not admin_ids:
        return

    await _delete_admin_rows(db, admin_ids)
    await db.commit()


async def lock_admins(db: AsyncSession, admin_ids: list[int]) -> dict[int, Admin]:
    """Lock admins until the commit and return their current state, by ID; missing admins are left out.

    A user created for one of them meanwhile waits on its foreign key, so it is not overlooked. On SQLite this takes
    the writer lock, which ends the current transaction and expires what it loaded.
    """
    await begin_immediate_if_sqlite(db)
    admins = await db.scalars(
        select(Admin)
        .options(selectinload(Admin.role))
        .where(Admin.id.in_(admin_ids))
        .order_by(Admin.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {admin.id: admin for admin in admins}


async def remove_admins_and_move_users(
    db: AsyncSession, admin_ids: list[int], target_id: int, *, disable_users: bool = False
) -> MovedUsers:
    """Move the users of the given admins to another admin with their traffic, then delete the admins.

    Lock all of these admins first with ``lock_admins``.
    """
    if target_id in admin_ids:
        raise ValueError("The users must go to an admin that is not being deleted")
    moved = await move_users_to_admin(db, User.admin_id.in_(admin_ids), target_id, disable=disable_users)
    # The receiving admin takes over the users' traffic, like set_owner does.
    await db.execute(
        update(Admin).where(Admin.id == target_id).values(used_traffic=Admin.used_traffic + moved.used_traffic)
    )
    await _delete_admin_rows(db, admin_ids)
    await db.commit()
    return moved


async def remove_admins_and_users(db: AsyncSession, admin_ids: list[int]) -> tuple[int, list[Row]]:
    """Delete the given admins with all of their users.

    Lock the admins first with ``lock_admins``. Returns the number of deleted users, and the `id`/`proxy_settings`
    rows of those that nodes may still serve.
    """
    rows = await delete_matching_users(db, User.admin_id.in_(admin_ids))
    await _delete_admin_rows(db, admin_ids)
    await db.commit()
    return len(rows), [row for row in rows if row.status in NODE_SERVED_STATUSES]
