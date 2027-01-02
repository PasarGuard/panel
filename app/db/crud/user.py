from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    BigInteger,
    DateTime,
    Row,
    and_,
    bindparam,
    case,
    cast,
    delete,
    desc,
    exists,
    func,
    insert,
    literal,
    not_,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, load_only, selectinload, with_expression
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql import CompoundSelect, Select
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.functions import coalesce

from app.db.base import begin_immediate_if_sqlite
from app.db.compiles_types import DateDiff, ElapsedSeconds
from app.db.models import (
    Admin,
    AdminStatus,
    DataLimitResetStrategy,
    Group,
    NextPlan,
    Node,
    NodeUserUsage,
    NotificationReminder,
    ProxyInbound,
    ReminderType,
    User,
    UserHWID,
    UserStatus,
    UserStatusCreate,
    UserSubscriptionUpdate,
    UserUsageResetLogs,
    inbounds_groups_association,
    users_groups_association,
)
from app.models.proxy import MtprotoSettings, ProxyTable
from app.models.stats import (
    Period,
    UserCountMetric,
    UserCountMetricStat,
    UserCountMetricStatsList,
    UserNodeUsageTotal,
    UserUsageStat,
    UserUsageStatsList,
    UserUsageTotal,
    UserUsageTotalsList,
    validate_user_count_metric_scope,
)
from app.models.user import (
    CleanupTarget,
    ExpiredUsersQuery,
    UserCreate,
    UserListQuery,
    UserModify,
    UserNotificationResponse,
    UserSimpleListQuery,
    UserSimpleSortField,
    UserSimpleSortOption,
    UserSortField,
    UserSortOption,
)
from app.models.validators import MAX_ON_HOLD_EXPIRE_DURATION_SECONDS
from app.subscription.sub_update_buffer import flush_user_sub_updates, queue_user_sub_update
from app.utils.performance import phase

from .general import (
    _build_trunc_expression,
    attach_timezone_to_period_start,
    build_json_proxy_settings_search_condition,
    get_complete_period_start_for_filter,
    get_scoped_user_usage,
    to_utc_for_filter,
)
from .group import get_groups_by_ids
from .locking import locked_in_id_order
from .wireguard import (
    ensure_wireguard_subnet_pools,
    lock_all_subnets,
    lock_group_subnets,
    lock_users_subnets,
    release_allocations,
    release_users_allocations,
    sync_user_allocations,
    sync_users_allocations,
    tags_from_groups,
)

_ONLINE_USERS_WINDOW = timedelta(minutes=2)
_SMALL_SEARCH = 500
_DEEP_OFFSET = 1000
_MAX_ID_PAGE = 1000
_DENSE_SEARCH_FRACTION = 0.2


def _review_user_select_stmt(*, load_groups: bool = True) -> Select:
    """Load relations needed for status review jobs without materializing usage logs."""
    return _build_user_select_stmt(
        load_admin=True,
        load_admin_role=True,
        load_next_plan=True,
        load_usage_logs=False,
        load_groups=load_groups,
        load_lifetime_used_traffic=True,
    )


def _user_reset_traffic_subquery():
    return (
        select(func.coalesce(func.sum(UserUsageResetLogs.used_traffic_at_reset), 0))
        .where(UserUsageResetLogs.user_id == User.id)
        .correlate(User)
        .scalar_subquery()
    )


def _snapshot_reseted_usage(users: list[User]) -> dict[int, int]:
    """Keep the already-loaded lifetime aggregate across bulk UPDATEs."""
    return {user.id: int(user.reseted_usage) for user in users}


def _restore_reseted_usage(users: list[User], reseted_usage: dict[int, int]) -> None:
    for user in users:
        if user.id in reseted_usage:
            user.__dict__["_reseted_usage_query"] = reseted_usage[user.id]


def _safe_on_hold_expire_duration(duration: int | None) -> int | None:
    if duration is None or duration <= 0:
        return None
    return min(duration, MAX_ON_HOLD_EXPIRE_DURATION_SECONDS)


def _resolve_enabled_user_status(user: User) -> UserStatus:
    now = datetime.now(UTC)
    if user.expire is not None and user.expire.replace(tzinfo=UTC) <= now:
        return UserStatus.expired
    if user.data_limit is not None and user.data_limit > 0 and user.used_traffic >= user.data_limit:
        return UserStatus.limited
    if user.on_hold_expire_duration is not None:
        return UserStatus.on_hold
    return UserStatus.active


def _explicit_ids(column, ids: Sequence[int]):
    """`column IN (...)` for ids taken from the request body. The ids are rendered into the statement at execution
    time instead of bound one by one, so a statement never exceeds asyncpg's 32767 bind parameters (a filter that is
    OR-combined with other conditions cannot be split into chunks)."""
    return column.in_(bindparam(None, list(ids), expanding=True, literal_execute=True))


def _build_user_select_stmt(
    *,
    load_admin: bool = True,
    load_admin_role: bool = False,
    load_next_plan: bool = True,
    load_usage_logs: bool = True,
    load_groups: bool = True,
    join_groups: bool = False,
    load_group_inbounds: bool = False,
    load_lifetime_used_traffic: bool = False,
) -> Select:
    """Build a user select statement with eager-load options."""
    stmt = select(User)
    options = []
    if load_admin:
        admin_loader = joinedload(User.admin)
        if load_admin_role:
            admin_loader = admin_loader.selectinload(Admin.role)
        options.append(admin_loader)
    if load_next_plan:
        options.append(joinedload(User.next_plan))
    if load_usage_logs:
        options.append(selectinload(User.usage_logs))
    if load_groups:
        if join_groups:
            groups_loader = joinedload(User.groups)
        else:
            groups_loader = selectinload(User.groups)
            if load_group_inbounds:
                groups_loader = groups_loader.selectinload(Group.inbounds)
        options.append(groups_loader)
    if options:
        stmt = stmt.options(*options)
    if load_lifetime_used_traffic:
        stmt = stmt.options(with_expression(User._reseted_usage_query, _user_reset_traffic_subquery()))
    return stmt


async def load_user_attrs(
    user: User,
    *,
    load_admin: bool = True,
    load_admin_role: bool = False,
    load_next_plan: bool = True,
    load_usage_logs: bool = True,
    load_groups: bool = True,
):
    if load_admin:
        await user.awaitable_attrs.admin
        if load_admin_role and user.admin is not None:
            await user.admin.awaitable_attrs.role
    if load_next_plan:
        await user.awaitable_attrs.next_plan
    if load_usage_logs:
        await user.awaitable_attrs.usage_logs
    if load_groups:
        await user.awaitable_attrs.groups


async def refresh_and_load_user(
    db: AsyncSession,
    user: User,
    *,
    load_admin: bool = True,
    load_admin_role: bool = False,
    load_next_plan: bool = True,
    load_usage_logs: bool = True,
    load_groups: bool = True,
):
    await db.refresh(user)
    await load_user_attrs(
        user,
        load_admin=load_admin,
        load_admin_role=load_admin_role,
        load_next_plan=load_next_plan,
        load_usage_logs=load_usage_logs,
        load_groups=load_groups,
    )


async def get_user(
    db: AsyncSession,
    username: str,
    *,
    load_admin: bool = True,
    load_admin_role: bool = False,
    load_next_plan: bool = True,
    load_usage_logs: bool = True,
    load_groups: bool = True,
    join_groups: bool = False,
    load_lifetime_used_traffic: bool = False,
    admin_id: int | None = None,
) -> User | None:
    """
    Retrieves a user by username.

    Args:
        db (AsyncSession): Database session.
        username (str): The username of the user.
        admin_id: If provided, only return the user if they belong to this admin.

    Returns:
        Optional[User]: The user object if found, else None.
    """
    stmt = _build_user_select_stmt(
        load_admin=load_admin,
        load_admin_role=load_admin_role,
        load_next_plan=load_next_plan,
        load_usage_logs=load_usage_logs,
        load_groups=load_groups,
        join_groups=join_groups,
        load_lifetime_used_traffic=load_lifetime_used_traffic,
    ).where(User.username == username)

    if admin_id is not None:
        stmt = stmt.where(User.admin_id == admin_id)

    return (await db.execute(stmt)).unique().scalar_one_or_none()


async def get_user_by_id(
    db: AsyncSession,
    user_id: int,
    *,
    load_admin: bool = True,
    load_admin_role: bool = False,
    load_next_plan: bool = True,
    load_usage_logs: bool = True,
    load_groups: bool = True,
    join_groups: bool = False,
    load_lifetime_used_traffic: bool = False,
    admin_id: int | None = None,
) -> User | None:
    """
    Retrieves a user by user ID.

    Args:
        db (AsyncSession): Database session.
        user_id (int): The ID of the user.
        admin_id: If provided, only return the user if they belong to this admin.

    Returns:
        Optional[User]: The user object if found, else None.
    """
    stmt = _build_user_select_stmt(
        load_admin=load_admin,
        load_admin_role=load_admin_role,
        load_next_plan=load_next_plan,
        load_usage_logs=load_usage_logs,
        load_groups=load_groups,
        join_groups=join_groups,
        load_lifetime_used_traffic=load_lifetime_used_traffic,
    ).where(User.id == user_id)

    if admin_id is not None:
        stmt = stmt.where(User.admin_id == admin_id)

    return (await db.execute(stmt)).unique().scalar_one_or_none()


async def get_wireguard_subscription_user(
    db: AsyncSession,
    user_id: int,
    *,
    load_admin_role: bool = True,
    admin_id: int | None = None,
) -> User | None:
    """Load only the ORM state required to render a WireGuard subscription."""
    stmt = _build_user_select_stmt(
        load_admin=True,
        load_admin_role=load_admin_role,
        load_next_plan=False,
        load_usage_logs=False,
        load_groups=False,
        load_lifetime_used_traffic=False,
    ).where(User.id == user_id)
    if admin_id is not None:
        stmt = stmt.where(User.admin_id == admin_id)

    user = (await db.execute(stmt)).unique().scalar_one_or_none()
    if user is None:
        return None

    tags_stmt = (
        select(ProxyInbound.tag)
        .select_from(users_groups_association)
        .join(Group, users_groups_association.c.groups_id == Group.id)
        .join(inbounds_groups_association, Group.id == inbounds_groups_association.c.group_id)
        .join(ProxyInbound, inbounds_groups_association.c.inbound_id == ProxyInbound.id)
        .where(users_groups_association.c.user_id == user_id, Group.is_disabled.is_(False))
        .distinct()
    )
    user.__dict__["_wireguard_inbounds"] = list((await db.execute(tags_stmt)).scalars().all())
    return user


async def get_existing_usernames(db: AsyncSession, usernames: Sequence[str]) -> set[str]:
    """
    Returns the set of usernames that already exist in the database.
    """
    if not usernames:
        return set()

    stmt = select(User.username).where(User.username.in_(usernames))
    result = await db.execute(stmt)
    return set(result.scalars().all())


def _user_hwid_count_subquery():
    return select(func.count(UserHWID.id)).where(UserHWID.user_id == User.id).correlate(User).scalar_subquery()


async def get_admin_users_for_node_sync(
    db: AsyncSession,
    admin_id: int,
    *,
    statuses: Sequence[UserStatus] | None = None,
) -> list[User]:
    """Load an admin's users for node dispatch, without response-only fields or history."""
    return await _get_users_for_node_sync(db, User.admin_id == admin_id, statuses=statuses)


async def get_users_for_node_sync_by_ids(
    db: AsyncSession,
    user_ids: Sequence[int],
    *,
    statuses: Sequence[UserStatus] | None = None,
) -> list[User]:
    """Load the given users for node dispatch, without response-only fields or history."""
    if not user_ids:
        return []
    return await _get_users_for_node_sync(db, _explicit_ids(User.id, user_ids), statuses=statuses)


async def get_role_users_for_node_sync(
    db: AsyncSession,
    role_id: int,
    admin_statuses: Sequence[AdminStatus],
    *,
    after_user_id: int = 0,
    limit: int = 500,
) -> list[User]:
    """Load one ID-ordered batch of connectable users of affected admins in a role."""
    admin_ids = select(Admin.id).where(Admin.role_id == role_id, Admin.status.in_(admin_statuses))
    return await _get_users_for_node_sync(
        db,
        User.admin_id.in_(admin_ids),
        statuses=[UserStatus.active, UserStatus.on_hold],
        after_user_id=after_user_id,
        limit=limit,
    )


async def _get_users_for_node_sync(
    db: AsyncSession,
    admin_filter: ColumnElement[bool],
    *,
    statuses: Sequence[UserStatus] | None = None,
    after_user_id: int = 0,
    limit: int | None = None,
) -> list[User]:
    """Load node-dispatch state, optionally restricted to a bounded ID-ordered page."""
    stmt = (
        select(User)
        .where(admin_filter)
        .options(
            load_only(User.id, User.admin_id, User.status, User.proxy_settings),
            joinedload(User.admin).joinedload(Admin.role),
            selectinload(User.groups).selectinload(Group.inbounds),
        )
    )
    if statuses is not None:
        stmt = stmt.where(User.status.in_(statuses))
    if limit is not None:
        stmt = stmt.where(User.id > after_user_id).order_by(User.id).limit(limit)
    return list((await db.scalars(stmt)).all())


def _build_user_sort_clause(sort_option: UserSortOption):
    if sort_option.field == UserSortField.hwid_count:
        count = _user_hwid_count_subquery()
        return count.desc() if sort_option.value.startswith("-") else count.asc()

    field_map = {
        UserSortField.username: User.username,
        UserSortField.used_traffic: User.used_traffic,
        UserSortField.data_limit: User.data_limit,
        UserSortField.expire: User.expire,
        UserSortField.created_at: User.created_at,
    }
    nullable_field_map = {
        UserSortField.edit_at: User.edit_at,
        UserSortField.online_at: User.online_at,
    }

    if sort_option.field in field_map:
        column = field_map[sort_option.field]
        return column.desc() if sort_option.value.startswith("-") else column.asc()

    column = nullable_field_map[sort_option.field]
    return (
        case((column.is_(None), 1), else_=0).asc(),
        column.desc() if sort_option.value.startswith("-") else column.asc(),
    )


def _build_user_simple_sort_clause(sort_option: UserSimpleSortOption):
    field_map = {
        UserSimpleSortField.id: User.id,
        UserSimpleSortField.username: User.username,
    }
    column = field_map[sort_option.field]
    return column.desc() if sort_option.value.startswith("-") else column.asc()


def _build_user_sort_clauses(sort_options: list[UserSortOption]) -> list[ColumnElement]:
    clauses = []
    for sort_option in sort_options:
        clause = _build_user_sort_clause(sort_option)
        if isinstance(clause, tuple):
            clauses.extend(clause)
        else:
            clauses.append(clause)

    if sort_options:
        # Keep offset pagination deterministic when multiple users share the
        # same value for the requested sort field. Matching the last direction
        # also lets the default created_at sort use (created_at, id) directly.
        last_sort_descending = sort_options[-1].value.startswith("-")
        clauses.append(User.id.desc() if last_sort_descending else User.id.asc())

    return clauses


async def _user_search_filters(db: AsyncSession, term: str, *, username_only: bool = False) -> list:
    """Preserve literal substring semantics, even with SQLite case_sensitive_like enabled."""
    columns = (User.username,) if username_only else (User.username, User.note)
    insensitive = indexed = False
    if db.get_bind().dialect.name == "sqlite":
        # Stock SQLite LIKE already folds ASCII exactly as its lower() does.
        # Probe the connection instead of assuming a particular PRAGMA setting.
        insensitive, indexed = (
            await db.execute(
                text(
                    "SELECT 'A' LIKE 'a', EXISTS(SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='users_search_fts') AND "
                    "(SELECT count(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='users' "
                    "AND name IN ('users_search_ai','users_search_au','users_search_ad')) = 3"
                )
            )
        ).one()
    if insensitive:
        filters = [or_(*(column.contains(term, autoescape=True) for column in columns))]
    else:
        filters = [or_(*(column.icontains(term, autoescape=True) for column in columns))]

    if not indexed or not 3 <= len(term) <= 500 or "\x00" in term:
        return filters

    # Quoted FTS phrases preserve punctuation and neutralize MATCH operators.
    phrase = '"' + term.replace('"', '""') + '"'
    match = "SELECT rowid FROM users_search_fts WHERE users_search_fts MATCH :phrase"
    if await db.scalar(text(match + " LIMIT 1 OFFSET :n"), {"phrase": phrase, "n": _SMALL_SEARCH}) is not None:
        return filters
    # Re-evaluate the subquery inside the page and count statements so a
    # concurrent edit cannot leave a frozen list of matching IDs.
    filters.append(User.id.in_(text(match).bindparams(phrase=phrase)))
    return filters


def _user_search_rank(search: str) -> ColumnElement[int]:
    """Pin the user whose username is the search text on top (same case before other case: usernames are
    case-sensitive). Every other match keeps the order of the chosen sort."""
    return case(
        (User.username == search, 0),
        (func.lower(User.username) == search.lower(), 1),
        else_=2,
    )


def _build_user_count_stmt(stmt: Select) -> Select:
    """Count filtered users without carrying page ordering or wide user rows."""
    return stmt.with_only_columns(func.count(), maintain_column_froms=True).order_by(None)


def _search_page_ids(ids: Select, search: str, order: list[ColumnElement], offset: int, limit: int) -> CompoundSelect:
    """Get the ranked page without sorting every substring match by a CASE expression."""
    # The first two ranks are exact username matches. Keep the original filters
    # (including scope and the literal search) on both sides of the split.
    exact = or_(User.username == search, func.lower(User.username) == search.lower())
    pinned = ids.where(exact).cte("pinned_users")
    pinned_ids = select(pinned.c.id)
    top = (
        select(User.id)
        .where(User.id.in_(pinned_ids))
        .order_by(_user_search_rank(search), *order)
        .offset(offset)
        .limit(limit)
        .subquery()
    )
    # Pinned usernames consume places at the front. Offset only the remaining
    # rows, using the same statement snapshot even during a rename or delete.
    rest = ids.order_by(*order).limit(limit)
    if offset:
        n = select(func.count()).select_from(pinned).scalar_subquery()
        rest = rest.where(User.id.not_in(pinned_ids)).offset(case((n < offset, offset - n), else_=0))
    # On the first page duplicate IDs are harmless under IN. Taking the first
    # limit rows in ordinary order plus the pins always covers the ranked page.
    ordinary = rest.subquery()
    return select(top.c.id).union_all(select(ordinary.c.id))


async def _user_page(
    db: AsyncSession,
    stmt: Select,
    load_stmt: Select,
    *,
    search: str,
    order: list[ColumnElement],
    offset: int,
    limit: int,
    count: bool,
) -> tuple[Select, int | None]:
    """Apply identical ranking and pagination to the full and lightweight lists."""
    if search and not order:
        order = [User.id.asc()]
    page_order = [_user_search_rank(search), *order] if search else order
    dialect = db.get_bind().dialect.name
    paged = 0 < limit <= _MAX_ID_PAGE and offset >= 0 and dialect in ("sqlite", "postgresql")
    total = None
    estimate = 0
    if count:
        count_stmt = _build_user_count_stmt(stmt)
        with phase("users.count"):
            if paged and search and dialect == "postgresql":
                # A term can match many rows clustered at the far end of the sort
                # index. Use the planner's table size only to choose a plan. The
                # exact filtered count remains the sole source of response totals.
                size = text("(SELECT reltuples FROM pg_catalog.pg_class WHERE oid = 'users'::regclass)")
                total, estimate = (await db.execute(count_stmt.add_columns(size))).one()
            else:
                total = await db.scalar(count_stmt)

    if paged and order:
        ids = stmt.with_only_columns(User.id)
        matches = total if search and total is not None else 0
        if matches > _SMALL_SEARCH and matches >= estimate * _DENSE_SEARCH_FRACTION:
            page = _search_page_ids(ids, search, order, offset, limit)
            return load_stmt.where(User.id.in_(page)).order_by(*page_order).limit(limit), total
        if offset >= _DEEP_OFFSET or matches > _SMALL_SEARCH:
            # For less dense matches let PostgreSQL use the trigram indexes and
            # sort only matching IDs. On deep pages this also avoids evaluating
            # lifetime traffic and device subqueries for every skipped user.
            page_ids = ids.order_by(*page_order).offset(offset).limit(limit)
            return load_stmt.where(User.id.in_(page_ids)).order_by(*page_order), total

    return stmt.order_by(*page_order).offset(offset or None).limit(limit or None), total


async def get_users(
    db: AsyncSession,
    query: UserListQuery,
    admin: Admin | None = None,
    return_with_count: bool = False,
    load_admin_role: bool = False,
    load_usage_logs: bool = True,
    load_lifetime_used_traffic: bool = False,
    load_group_inbounds: bool = False,
    load_hwid_count: bool = False,
) -> list[User] | tuple[list[User], int]:
    """
    Retrieves users based on various filters.

    Args:
        db: Database session.
        query: Structured user list query filters.
        admin: Admin filter.
        return_with_count: Whether to return total count.
        load_usage_logs: Whether to materialize reset-history rows.
        load_lifetime_used_traffic: Whether to calculate lifetime usage with an aggregate.
        load_group_inbounds: Whether to eager-load each user's groups' inbounds (avoids a query per user when
            serializing users for nodes).

    Returns:
        List of users or tuple with (users, count) if return_with_count is True.
    """
    admin_loader = selectinload(User.admin)
    if load_admin_role:
        admin_loader = admin_loader.selectinload(Admin.role)

    groups_loader = selectinload(User.groups)
    if load_group_inbounds:
        groups_loader = groups_loader.selectinload(Group.inbounds)

    options = [
        admin_loader,
        selectinload(User.next_plan),
        groups_loader,
    ]
    if load_usage_logs:
        options.append(selectinload(User.usage_logs))
    if load_lifetime_used_traffic:
        options.append(with_expression(User._reseted_usage_query, _user_reset_traffic_subquery()))
    load_stmt = select(User).options(*options)
    if load_lifetime_used_traffic:
        load_stmt = load_stmt.execution_options(populate_existing=True)
    if load_hwid_count:
        load_stmt = load_stmt.options(with_expression(User.hwid_count, _user_hwid_count_subquery()))

    stmt = load_stmt
    filters = []
    if query.ids:
        filters.append(_explicit_ids(User.id, query.ids))
    if query.username:
        filters.append(User.username.in_(query.username))
    if query.usernames:
        filters.append(User.username.in_(query.usernames))
    search = (query.search or "").strip()
    if search:
        with phase("users.search_probe"):
            filters.extend(await _user_search_filters(db, search))

    if query.status:
        if isinstance(query.status, list):
            filters.append(User.status.in_(query.status))
        else:
            filters.append(User.status == query.status)
    if admin:
        filters.append(User.admin_id == admin.id)
    if query.owner or query.admin_ids:
        stmt = stmt.join(User.admin)
        if query.owner:
            filters.append(Admin.username.in_(query.owner))
        if query.admin_ids:
            filters.append(Admin.id.in_(query.admin_ids))
    if query.data_limit_reset_strategy:
        if isinstance(query.data_limit_reset_strategy, list):
            filters.append(User.data_limit_reset_strategy.in_(query.data_limit_reset_strategy))
        else:
            filters.append(User.data_limit_reset_strategy == query.data_limit_reset_strategy)
    if query.no_data_limit:
        filters.append(or_(User.data_limit.is_(None), User.data_limit == 0))
    else:
        if query.data_limit_min is not None:
            filters.append(
                and_(User.data_limit.is_not(None), User.data_limit > 0, User.data_limit >= query.data_limit_min)
            )
        if query.data_limit_max is not None:
            filters.append(
                and_(User.data_limit.is_not(None), User.data_limit > 0, User.data_limit <= query.data_limit_max)
            )
    if query.no_expire:
        filters.append(and_(User.expire.is_(None), User.status != UserStatus.on_hold))
    else:
        if query.expire_after is not None:
            filters.append(and_(User.expire.is_not(None), User.expire >= query.expire_after))
        if query.expire_before is not None:
            filters.append(and_(User.expire.is_not(None), User.expire <= query.expire_before))
    if query.online_after is not None:
        filters.append(and_(User.online_at.is_not(None), User.online_at >= query.online_after))
    if query.online_before is not None:
        filters.append(and_(User.online_at.is_not(None), User.online_at <= query.online_before))
    if query.online:
        filters.append(and_(User.online_at.is_not(None), User.online_at >= datetime.now(UTC) - _ONLINE_USERS_WINDOW))

    if query.group_ids:
        filters.append(User.groups.any(Group.id.in_(query.group_ids)))
    if query.no_admin:
        filters.append(ownerless_users())
    if query.no_group:
        filters.append(~User.groups.any())
    if query.proxy_id:
        filters.append(build_json_proxy_settings_search_condition(db, User.proxy_settings, query.proxy_id))

    if filters:
        stmt = stmt.where(and_(*filters))

    stmt, total = await _user_page(
        db,
        stmt,
        load_stmt,
        search=search,
        order=_build_user_sort_clauses(query.sort),
        offset=query.offset or 0,
        limit=query.limit or 0,
        count=return_with_count,
    )
    with phase("users.page"):
        result = await db.execute(stmt)
        users = list(result.unique().scalars().all())

    if return_with_count:
        return users, total
    return users


async def get_users_simple(
    db: AsyncSession,
    query: UserSimpleListQuery,
    admin: Admin | None = None,
) -> tuple[list[tuple[int, str]], int]:
    """
    Retrieves lightweight user data with only id and username.

    Args:
        db: Database session.
        query: Structured lightweight user list filters.
        admin: Admin filter (for scope-based authorization).

    Returns:
        Tuple of (list of (id, username) tuples, total_count).
    """
    load_stmt = select(User.id, User.username)

    filters = []
    if query.ids:
        filters.append(User.id.in_(query.ids))
    if query.usernames:
        filters.append(User.username.in_(query.usernames))
    search = (query.search or "").strip()
    if search:
        with phase("users.search_probe"):
            filters.extend(await _user_search_filters(db, search, username_only=True))
    if admin:
        filters.append(User.admin_id == admin.id)

    stmt, total = await _user_page(
        db,
        load_stmt.where(*filters),
        load_stmt,
        search=search,
        order=[_build_user_simple_sort_clause(option) for option in query.sort],
        offset=0 if query.all else query.offset or 0,
        limit=10000 if query.all else query.limit or 0,
        count=True,
    )
    return (await db.execute(stmt)).all(), total


async def get_expired_users(
    db: AsyncSession,
    query: ExpiredUsersQuery,
    admin_id: int | None = None,
):
    conditions = _cleanup_target_user_conditions(query.expired_after, query.expired_before, admin_id, query.target)
    stmt = select(User).where(*conditions)

    return (await db.execute(stmt)).unique().scalars().all()


def ownerless_users() -> ColumnElement[bool]:
    """Users without an admin, e.g. left behind when their admin was deleted.

    SQLite does not enforce foreign keys, so a user can also point at an admin that no longer exists.
    """
    # correlate(User): the user list may join the admins itself
    return or_(User.admin_id.is_(None), ~exists().where(Admin.id == User.admin_id).correlate(User))


def _cleanup_target_user_conditions(
    expired_after: datetime | None = None,
    expired_before: datetime | None = None,
    admin_id: int | None = None,
    target: CleanupTarget = "expired",
):
    if target == "ownerless":
        return [ownerless_users()]

    if target == "expired":
        # Time-expired users: date range filters on the expiration date.
        conditions = [User.is_expired]
        if expired_after:
            conditions.append(User.expire >= expired_after)
        if expired_before:
            conditions.append(User.expire <= expired_before)
    elif target == "inactive":
        # Fall back to account creation for users that have never connected,
        # so newly created accounts are not treated as long-term inactive.
        last_activity = func.coalesce(User.online_at, User.created_at)
        conditions = []
        if expired_after:
            conditions.append(last_activity >= expired_after)
        if expired_before:
            conditions.append(last_activity <= expired_before)
    else:
        # For limited / on_hold / disabled: date range filters apply to
        # last_status_change (i.e. when the user entered that status).
        status_map = {
            "limited": UserStatus.limited,
            "on_hold": UserStatus.on_hold,
            "disabled": UserStatus.disabled,
        }
        conditions = [User.status == status_map[target]]
        if expired_after:
            conditions.append(User.last_status_change >= expired_after.replace(tzinfo=None))
        if expired_before:
            conditions.append(User.last_status_change <= expired_before.replace(tzinfo=None))

    if admin_id is not None:
        conditions.append(User.admin_id == admin_id)

    return conditions


NODE_SERVED_STATUSES = (UserStatus.active, UserStatus.on_hold)


def _chunks[T](items: Sequence[T], size: int = 1000) -> Iterator[Sequence[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def delete_matching_users(db: AsyncSession, *conditions: ColumnElement[bool]) -> list[Row]:
    """Delete the matching users with their dependent rows and WireGuard allocations. Does not commit.

    Everything is based on the locked rows: a user that stops matching in the meantime is kept, and on MySQL a plain
    read could miss a user created since the transaction began. Returns `id`/`username`/`status`/`proxy_settings`.
    """
    await lock_all_subnets(db)
    rows = (
        await db.execute(
            select(User.id, User.username, User.status, User.proxy_settings)
            .where(*conditions)
            .order_by(User.id)
            .with_for_update()
        )
    ).all()
    for chunk in _chunks(rows):
        user_ids = [row.id for row in chunk]
        await release_allocations(db, [row.proxy_settings for row in chunk])
        await _delete_user_dependencies(db, user_ids)
        await db.execute(delete(User).where(User.id.in_(user_ids)))
    return list(rows)


@dataclass
class MovedUsers:
    """Users that got a new owner, for the node dispatch that follows the commit."""

    # By the admin that owned them before
    ids_by_owner: dict[int | None, list[int]] = field(default_factory=dict)
    # `id`/`proxy_settings` rows of the users that were disabled and that nodes may still serve
    disabled: list[Row] = field(default_factory=list)
    used_traffic: int = 0

    @property
    def count(self) -> int:
        return sum(len(user_ids) for user_ids in self.ids_by_owner.values())


async def move_users_to_admin(
    db: AsyncSession, condition: ColumnElement[bool], admin_id: int, *, disable: bool = False
) -> MovedUsers:
    """Make an admin the owner of the matching users. Does not commit, and does not touch any admin's usage.

    Lock the admin row first. The users are read with locks too: on MySQL a plain read shows the state from the
    start of the transaction and could miss a user that was created since.
    """
    moved = MovedUsers()
    columns = [User.id, User.admin_id, User.status, User.used_traffic]
    if disable:
        columns.append(User.proxy_settings)
    rows = (await db.execute(select(*columns).where(condition).order_by(User.id).with_for_update())).all()
    for row in rows:
        moved.ids_by_owner.setdefault(row.admin_id, []).append(row.id)
        moved.used_traffic += row.used_traffic or 0
    if disable:
        moved.disabled = [row for row in rows if row.status in NODE_SERVED_STATUSES]
    for chunk in _chunks([row.id for row in moved.disabled]):
        await db.execute(
            update(User)
            .where(User.id.in_(chunk))
            .values(status=UserStatus.disabled, last_status_change=datetime.now(UTC))
        )
    for chunk in _chunks([row.id for row in rows]):
        await db.execute(update(User).where(User.id.in_(chunk)).values(admin_id=admin_id))
    return moved


async def remove_users_matching(db: AsyncSession, user_ids: Sequence[int], condition: ColumnElement[bool]) -> set[int]:
    """Delete those of the users that still match the condition once their rows are locked. Returns their ids."""
    await begin_immediate_if_sqlite(db)
    rows = await delete_matching_users(db, _explicit_ids(User.id, user_ids), condition)
    await db.commit()
    return {row.id for row in rows}


async def remove_expired_users(
    db: AsyncSession,
    expired_after: datetime | None = None,
    expired_before: datetime | None = None,
    admin_id: int | None = None,
    target: CleanupTarget = "expired",
    dry_run: bool = False,
) -> tuple[list[str], list[Row]]:
    """
    Delete the users matching a cleanup target.

    Returns the usernames, plus the deleted users that nodes still serve (active and on_hold,
    as `id`/`proxy_settings` rows) so the caller can remove them from the nodes.
    """
    conditions = _cleanup_target_user_conditions(expired_after, expired_before, admin_id, target)

    if dry_run:
        return list(await db.scalars(select(User.username).where(*conditions))), []

    await begin_immediate_if_sqlite(db)
    rows = await delete_matching_users(db, *conditions)
    await db.commit()
    return [row.username for row in rows], [row for row in rows if row.status in NODE_SERVED_STATUSES]


# What makes the review job end an active user. The job selects by it, and checks it again when it writes.
REVIEW_CONDITIONS: dict[UserStatus, ColumnElement[bool]] = {
    UserStatus.expired: and_(User.status == UserStatus.active, User.is_expired),
    UserStatus.limited: and_(User.status == UserStatus.active, User.is_limited),
}
# The same for on-hold users: ready is connected or timed out, connected and timed out exclude each other.
ON_HOLD_READY: ColumnElement[bool] = and_(User.status == UserStatus.on_hold, User.become_online)
ON_HOLD_CONNECTED: ColumnElement[bool] = and_(User.status == UserStatus.on_hold, User.came_online)
ON_HOLD_TIMED_OUT: ColumnElement[bool] = and_(ON_HOLD_READY, not_(User.came_online))


async def get_active_to_expire_users(db: AsyncSession) -> list[User]:
    stmt = _review_user_select_stmt().where(REVIEW_CONDITIONS[UserStatus.expired])

    return list((await db.execute(stmt)).unique().scalars().all())


async def get_active_to_limited_users(db: AsyncSession) -> list[User]:
    stmt = _review_user_select_stmt().where(REVIEW_CONDITIONS[UserStatus.limited])

    return list((await db.execute(stmt)).unique().scalars().all())


async def get_on_hold_to_active_users(db: AsyncSession) -> list[User]:
    stmt = _review_user_select_stmt().where(ON_HOLD_READY)

    return list((await db.execute(stmt)).unique().scalars().all())


async def reload_review_users(db: AsyncSession, user_ids: list[int]) -> None:
    """Load users picked by a review query again in place, e.g. after a rollback expired them."""
    if not user_ids:
        return
    stmt = _review_user_select_stmt().where(_explicit_ids(User.id, user_ids))
    (await db.execute(stmt.execution_options(populate_existing=True))).unique().scalars().all()


async def get_users_to_reset_data_usage(db: AsyncSession) -> list[User]:
    """
    Retrieves users whose data usage needs to be reset based on their reset strategy.
    """
    last_reset_subq = (
        select(
            UserUsageResetLogs.user_id,
            func.max(UserUsageResetLogs.reset_at).label("last_reset_at"),
        )
        .group_by(UserUsageResetLogs.user_id)
        .subquery()
    )

    last_reset_time = coalesce(last_reset_subq.c.last_reset_at, User.created_at)

    reset_strategy_to_days = {
        DataLimitResetStrategy.day: 1,
        DataLimitResetStrategy.week: 7,
        DataLimitResetStrategy.month: 30,
        DataLimitResetStrategy.year: 365,
    }

    num_days_to_reset_case = case(
        *((User.data_limit_reset_strategy == strategy, days) for strategy, days in reset_strategy_to_days.items()),
        else_=None,
    )

    stmt = (
        _review_user_select_stmt()
        .outerjoin(last_reset_subq, User.id == last_reset_subq.c.user_id)
        .where(
            User.status.in_([UserStatus.active, UserStatus.limited]),
            User.data_limit_reset_strategy != DataLimitResetStrategy.no_reset,
            DateDiff(func.now(), last_reset_time) >= num_days_to_reset_case,
        )
    )

    return list((await db.execute(stmt)).unique().scalars().all())


async def get_usage_percentage_reached_users(db: AsyncSession, percentage: int, for_chat: bool = False) -> list[User]:
    """
    Get active users who have reached or exceeded the specified usage percentage threshold
    and don't have an existing notification reminder for this threshold.
    """
    # Subquery to check for existing notification reminders
    existing_reminder_subq = (
        select(NotificationReminder.user_id)
        .where(
            NotificationReminder.user_id == User.id,
            NotificationReminder.type == ReminderType.data_usage,
            NotificationReminder.threshold == percentage,
            NotificationReminder.for_chat == for_chat,
        )
        .exists()
    )

    stmt = (
        _review_user_select_stmt()
        .options(joinedload(User.notification_reminders))
        .where(User.status == UserStatus.active)
        .where(User.usage_percentage >= percentage)
        .where(not_(existing_reminder_subq))  # Only users without existing reminders
    )

    return list((await db.execute(stmt)).unique().scalars().all())


async def get_days_left_reached_users(db: AsyncSession, days: int, for_chat: bool = False) -> list[User]:
    """
    Get active users who have reached or exceeded the specified days left threshold
    and don't have an existing notification reminder for this threshold.
    """
    # Subquery to check for existing notification reminders
    existing_reminder_subq = (
        select(NotificationReminder.user_id)
        .where(
            NotificationReminder.user_id == User.id,
            NotificationReminder.type == ReminderType.expiration_date,
            NotificationReminder.threshold == days,
            NotificationReminder.for_chat == for_chat,
        )
        .exists()
    )

    stmt = (
        _review_user_select_stmt()
        .options(joinedload(User.notification_reminders))
        .where(User.status == UserStatus.active)
        .where(User.expire.isnot(None))
        .where(User.days_left == days)
        .where(not_(existing_reminder_subq))  # Only users without existing reminders
    )

    return list((await db.execute(stmt)).unique().scalars().all())


async def get_user_usages(
    db: AsyncSession,
    user_id: int,
    start: datetime,
    end: datetime,
    period: Period,
    node_id: int | None = None,
    group_by_node: bool = False,
) -> UserUsageStatsList:
    """
    Retrieves user usages within a specified date range.
    Groups data by periods in the timezone of the start/end parameters.
    """
    return await get_scoped_user_usage(
        db,
        start,
        end,
        period,
        node_id,
        group_by_node,
        source=NodeUserUsage.__table__,
        scope_filter=NodeUserUsage.user_id == user_id,
    )


async def get_users_count_by_admin(db: AsyncSession, admin_id: int | None) -> int:
    """
    Gets the total count of users belonging to a specific admin.

    Args:
        db (AsyncSession): Database session.
        admin_id (int | None): Admin ID to filter by. If None, counts all users.

    Returns:
        int: Total count of users for the given admin.
    """
    stmt = select(func.count(User.id))
    if admin_id is not None:
        stmt = stmt.where(User.admin_id == admin_id)
    return (await db.execute(stmt)).scalar_one() or 0


async def lock_admin_quota_row(db: AsyncSession, admin_id: int) -> None:
    """Lock an admin row before quota-sensitive user creation.

    Call it before the transaction writes anything: the user count that follows must see the users
    committed by the previous holder of the lock.
    """
    dialect = db.bind.dialect.name
    if dialect == "sqlite":
        await db.execute(update(Admin).where(Admin.id == admin_id).values(id=Admin.id))
        return

    if dialect in ("mysql", "mariadb") and db.in_transaction():
        # REPEATABLE READ keeps the snapshot of the transaction's first read (authentication,
        # validation), so a count after the lock would miss users committed while waiting for it.
        # Nothing is written yet, so end that read-only transaction and let the count take a new one.
        await db.commit()
    await db.execute(select(Admin.id).where(Admin.id == admin_id).with_for_update())


async def get_users_by_usernames(
    db: AsyncSession,
    usernames: Sequence[str],
    *,
    load_admin_role: bool = False,
) -> list[User]:
    if not usernames:
        return []

    result = await db.execute(
        _build_user_select_stmt(load_admin_role=load_admin_role).where(User.username.in_(usernames))
    )
    users_by_username = {user.username: user for user in result.unique().scalars().all()}
    return [users_by_username[username] for username in usernames if username in users_by_username]


async def get_users_by_ids(
    db: AsyncSession,
    user_ids: Sequence[int],
    *,
    load_admin_role: bool = False,
    load_group_inbounds: bool = False,
    load_usage_logs: bool = True,
    load_lifetime_used_traffic: bool = False,
    populate_existing: bool = False,
) -> list[User]:
    """Load users in request order with optional history, aggregates and refreshed state."""
    if not user_ids:
        return []

    stmt = _build_user_select_stmt(
        load_admin_role=load_admin_role,
        load_group_inbounds=load_group_inbounds,
        load_usage_logs=load_usage_logs,
        load_lifetime_used_traffic=load_lifetime_used_traffic,
    ).execution_options(populate_existing=populate_existing)
    result = await db.execute(stmt.where(_explicit_ids(User.id, user_ids)))
    users_by_id = {user.id: user for user in result.unique().scalars().all()}
    return [users_by_id[user_id] for user_id in user_ids if user_id in users_by_id]


def _build_user_count_metrics_query(
    statuses: list[UserStatus], online_since: datetime, admin_id: int | None = None
) -> Select:
    """Build one index-aware query for dashboard user counts."""
    if admin_id is not None:
        status_columns = [
            select(func.count(User.id))
            .where(User.admin_id == admin_id, User.status == status)
            .scalar_subquery()
            .label(status.value)
            for status in statuses
        ]
        online_column = (
            select(func.count(User.id))
            .where(
                User.admin_id == admin_id,
                User.online_at.isnot(None),
                User.online_at >= online_since,
            )
            .scalar_subquery()
            .label("online")
        )
        return select(*status_columns, online_column)

    status_columns = [func.count(case((User.status == status, User.id))).label(status.value) for status in statuses]
    online_column = func.count(case((and_(User.online_at.isnot(None), User.online_at >= online_since), User.id))).label(
        "online"
    )
    return select(*status_columns, online_column)


async def get_users_count_metrics(
    db: AsyncSession,
    statuses: list[UserStatus],
    online_window: timedelta,
    admin_id: int | None = None,
) -> tuple[dict[str, int], int]:
    """Return per-status, total, and recent-online user counts in one SELECT.

    The ``total`` value includes only the requested statuses. Pass every
    ``UserStatus`` value when a complete user count is required.
    """
    online_since = datetime.now(UTC) - online_window
    if admin_id is None and db.get_bind().dialect.name == "sqlite":
        # Aggregate in (admin_id, status) index order first. The outer query
        # processes at most one row per admin/status, including unowned users.
        by_admin = select(User.status, func.count().label("n")).group_by(User.admin_id, User.status).subquery()
        online = select(func.count()).select_from(User).where(User.online_at >= online_since).scalar_subquery()
        stmt = select(
            *(func.sum(by_admin.c.n).filter(by_admin.c.status == status).label(status.value) for status in statuses),
            online.label("online"),
        )
    else:
        stmt = _build_user_count_metrics_query(statuses, online_since, admin_id)
    with phase("users.metrics"):
        row = (await db.execute(stmt)).one()

    status_counts = {status.value: int(getattr(row, status.value) or 0) for status in statuses}
    status_counts["total"] = sum(status_counts.values())
    return status_counts, int(row.online or 0)


async def create_user(
    db: AsyncSession, new_user: UserCreate, groups: list[Group], admin: Admin, *, commit: bool = True
) -> User:
    """
    Creates a new user.

    Args:
        db (AsyncSession): Database session.
        new_user (UserCreate): User creation data.
        groups (list[Group]): Groups to assign to user.
        admin (Admin): Admin creating the user.

    Returns:
        User: Created user object.
    """
    db_user = User(
        **new_user.model_dump(exclude={"group_ids", "expire", "proxy_settings", "next_plan", "on_hold_timeout"})
    )
    db_user.admin = admin
    db_user.groups = groups
    db_user.expire = new_user.expire or None
    db_user.on_hold_timeout = new_user.on_hold_timeout or None

    if new_user.hwid_limit is not None:
        db_user.hwid_limit = new_user.hwid_limit

    db_user.proxy_settings = new_user.proxy_settings.dict()

    group_tags = await lock_group_subnets(db, groups)
    db.add(db_user)
    await db.flush()
    await sync_user_allocations(db, db_user, accessible_tags=group_tags)

    if new_user.next_plan:
        db_user.next_plan = NextPlan(user_id=db_user.id, **new_user.next_plan.model_dump())
        db.add(db_user.next_plan)
    if commit:
        await db.commit()
        await refresh_and_load_user(db, db_user)
    return db_user


async def create_users_bulk(
    db: AsyncSession, new_users: list[UserCreate], groups: list[Group], admin: Admin, *, commit: bool = True
) -> list[User]:
    """
    Creates multiple users in a single commit for better performance.
    """
    if not new_users:
        return []

    db_users: list[User] = []
    for new_user in new_users:
        db_user = User(
            **new_user.model_dump(exclude={"group_ids", "expire", "proxy_settings", "next_plan", "on_hold_timeout"})
        )
        db_user.admin = admin
        db_user.groups = list(groups)
        db_user.expire = new_user.expire or None
        db_user.on_hold_timeout = new_user.on_hold_timeout or None
        db_user.hwid_limit = new_user.hwid_limit if new_user.hwid_limit is not None else None
        db_user.proxy_settings = new_user.proxy_settings.dict()
        db_users.append(db_user)

    group_tags = await lock_group_subnets(db, groups)
    db.add_all(db_users)
    await db.flush()
    await sync_users_allocations(db, db_users, tags_by_user={user.id: group_tags for user in db_users})

    next_plans: list[NextPlan] = []
    for db_user, new_user in zip(db_users, new_users):
        if new_user.next_plan:
            next_plans.append(NextPlan(user_id=db_user.id, **new_user.next_plan.model_dump()))

    if next_plans:
        db.add_all(next_plans)
        await db.flush()

    if commit:
        await db.commit()
        for user in db_users:
            await refresh_and_load_user(db, user)

    return db_users


_USER_DEPENDENT_MODELS = (
    NodeUserUsage,
    UserUsageResetLogs,
    UserSubscriptionUpdate,
    UserHWID,
    NextPlan,
    NotificationReminder,
)


async def _delete_user_dependencies(db: AsyncSession, user_ids: list[int]):
    """Remove all rows that reference the given user IDs."""
    if not user_ids:
        return

    await db.execute(
        users_groups_association.delete().where(_explicit_ids(users_groups_association.c.user_id, user_ids))
    )

    # PostgreSQL and MySQL cascade these through the foreign keys. The panel's SQLite connections do not enforce
    # foreign keys, so the rows would stay, and a new user that gets the same id (SQLite reuses the highest id)
    # would inherit them.
    if db.bind.dialect.name == "sqlite":
        for model in _USER_DEPENDENT_MODELS:
            await db.execute(delete(model).where(_explicit_ids(model.user_id, user_ids)))


async def remove_user(db: AsyncSession, db_user: User) -> User:
    """
    Removes a user from the database.

    Args:
        db (AsyncSession): Database session.
        db_user (User): User to remove.

    Returns:
        User: Removed user object.
    """
    await release_users_allocations(db, [db_user])
    await _delete_user_dependencies(db, [db_user.id])
    await db.execute(delete(User).where(User.id == db_user.id))
    await db.commit()
    return db_user


async def remove_users(db: AsyncSession, db_users: list[User]):
    """
    Removes multiple users from the database.

    Args:
        db (AsyncSession): Database session.
        db_users (list[User]): List of user objects to be removed.
    """
    if not db_users:
        return

    user_ids = list({user.id for user in db_users})

    await release_users_allocations(db, db_users)
    await _delete_user_dependencies(db, user_ids)
    await db.execute(delete(User).where(_explicit_ids(User.id, user_ids)))
    await db.commit()


async def _load_stored_proxy_settings(db: AsyncSession, users: Sequence[User]) -> None:
    """Lock the users in id order and replace their loaded proxy settings with the stored ones."""
    selected = _explicit_ids(User.id, [user.id for user in users])
    locked = select(User.id, User.proxy_settings).where(selected).order_by(User.id).with_for_update(key_share=True)
    stored = {row.id: row.proxy_settings for row in await db.execute(locked)}
    for user in users:
        if user.id in stored:
            set_committed_value(user, "proxy_settings", stored[user.id])


async def begin_group_edit(db: AsyncSession) -> None:
    """
    End the transaction that loaded the users and lock the WireGuard subnet rows in a new one.

    On MySQL and MariaDB a transaction keeps showing the rows as they were at its first plain read. The groups of a
    user can only be read again after the users are locked, so that read has to be the first one of the transaction.
    The subnet rows come first because an edit allocates addresses, and every writer locks them before user rows.
    Pending changes are committed: call this before the users are changed.
    """
    await db.commit()
    await lock_all_subnets(db)


async def reload_user_access(db: AsyncSession, db_user: User, modify: UserModify) -> bool:
    """
    Lock the user and take the groups and proxy settings that an edit replaces from the stored row.

    Another request can change both after the user was loaded. The edit would then write the old credentials and
    WireGuard addresses back, or fail because SQLAlchemy deletes group rows that are no longer there. Call this right
    before `modify_user`, in the same transaction, which `begin_group_edit` has to start if the edit has groups.

    Args:
        db (AsyncSession): Database session.
        db_user (User): User that is edited.
        modify (UserModify): The edit. Proxy settings it does not change are replaced with the stored ones.

    Returns:
        bool: True if the groups or the proxy settings were changed after the user was loaded.
    """
    if modify.group_ids is None and modify.proxy_settings is None:
        return False

    loaded = db_user.proxy_settings
    await _load_stored_proxy_settings(db, [db_user])
    stored = db_user.proxy_settings or {}
    changed = stored != (loaded or {})

    if modify.proxy_settings is not None and changed:
        requested = modify.proxy_settings.dict()
        original = ProxyTable.model_validate(loaded or {}).dict()
        for protocol, settings in requested.items():
            current = stored.get(protocol) or {}
            if protocol == "wireguard":
                # Keep the key pair together. Peer addresses always belong to the stored allocation.
                if all(settings[key] == original[protocol][key] for key in ("private_key", "public_key")):
                    requested[protocol] = dict(current)
                requested[protocol]["peer_ips"] = current.get("peer_ips") or []
                continue
            # A policy change (e.g. max_tcp_conns) must not undo a concurrent secret rotation.
            for key, value in settings.items():
                if value == original[protocol][key] and key in current:
                    settings[key] = current[key]
        modify.proxy_settings = ProxyTable.model_validate(requested)

    if modify.group_ids is not None:
        loaded_group_ids = {group.id for group in await db_user.awaitable_attrs.groups}
        stored_groups = list(await db.scalars(select(Group).join(Group.users).where(User.id == db_user.id)))
        if {group.id for group in stored_groups} != loaded_group_ids:
            set_committed_value(db_user, "groups", stored_groups)
            changed = True

    return changed


async def modify_user(
    db: AsyncSession,
    db_user: User,
    modify: UserModify,
    *,
    groups: list[Group] | None = None,
    commit: bool = True,
) -> User:
    """
    Modify a user's information.

    Args:
        db (AsyncSession): Database session.
        dbuser (User): User to update.
        modify (UserModify): Modified user data.

    Returns:
        User: Updated user object.
    """
    remove_usage_reminder = False
    remove_expiration_reminder = False

    if modify.proxy_settings is not None:
        db_user.proxy_settings = modify.proxy_settings.dict()
    if modify.group_ids is not None:
        db_user.groups = groups or await get_groups_by_ids(db, modify.group_ids, load_users=False, load_inbounds=True)
        await sync_user_allocations(db, db_user, accessible_tags=await lock_group_subnets(db, db_user.groups))

    if modify.status is not None or modify.expire is not None or modify.data_limit is not None:
        # The new status depends on the current one, and the review job can change that after the user was loaded.
        # SQLAlchemy would also leave the status out of the UPDATE when it equals the loaded value.
        # Not earlier: the allocation above locks subnet rows, which every writer takes before user rows.
        await db.refresh(
            db_user,
            attribute_names=["status", "_expire", "data_limit", "used_traffic"],
            with_for_update={"key_share": True},
        )

    if modify.status is not None:
        if modify.status == UserStatus.active and db_user.status == UserStatus.disabled:
            db_user.status = _resolve_enabled_user_status(db_user)
        else:
            db_user.status = modify.status

    if modify.status is UserStatus.on_hold:
        db_user.expire = None
        remove_expiration_reminder = True

    elif modify.expire == 0:
        db_user.expire = None
        remove_expiration_reminder = True
        if db_user.status is UserStatus.expired:
            db_user.status = UserStatus.active

    elif modify.expire is not None:
        db_user.expire = modify.expire
        if db_user.status in [UserStatus.active, UserStatus.expired]:
            if not db_user.expire or db_user.expire.replace(tzinfo=UTC) > datetime.now(UTC):
                db_user.status = UserStatus.active

                remove_expiration_reminder = True
            else:
                db_user.status = UserStatus.expired

    if modify.data_limit is not None:
        db_user.data_limit = modify.data_limit or None
        if db_user.status not in [UserStatus.expired, UserStatus.disabled]:
            if not db_user.data_limit or db_user.used_traffic < db_user.data_limit:
                if db_user.status != UserStatus.on_hold:
                    db_user.status = UserStatus.active

                remove_usage_reminder = True
            else:
                db_user.status = UserStatus.limited

    if modify.note is not None:
        db_user.note = modify.note or None

    if modify.data_limit_reset_strategy is not None:
        db_user.data_limit_reset_strategy = modify.data_limit_reset_strategy

    if modify.on_hold_timeout == 0:
        db_user.on_hold_timeout = None
    elif modify.on_hold_timeout is not None:
        db_user.on_hold_timeout = modify.on_hold_timeout

    if modify.on_hold_expire_duration is not None:
        db_user.on_hold_expire_duration = modify.on_hold_expire_duration

    if modify.hwid_limit is not None:
        db_user.hwid_limit = modify.hwid_limit

    if "next_plan" in modify.model_fields_set:
        if modify.next_plan is not None:
            db_user.next_plan = NextPlan(
                user_id=db_user.id,
                user_template_id=modify.next_plan.user_template_id,
                data_limit=modify.next_plan.data_limit,
                expire=modify.next_plan.expire,
                add_remaining_traffic=modify.next_plan.add_remaining_traffic,
            )
        elif db_user.next_plan is not None:
            await db.delete(db_user.next_plan)

    db_user.edit_at = datetime.now(UTC)

    if remove_usage_reminder or remove_expiration_reminder:
        id = db_user.id
        usage_percentage = db_user.usage_percentage
        days_left = db_user.days_left

    if remove_usage_reminder:
        await delete_user_passed_notification_reminders(db, id, ReminderType.data_usage, usage_percentage)
    if remove_expiration_reminder:
        await delete_user_passed_notification_reminders(db, id, ReminderType.expiration_date, days_left)

    if commit:
        await db.commit()
        await refresh_and_load_user(db, db_user)
    return db_user


async def lock_users(db: AsyncSession, user_ids: Sequence[int]) -> None:
    """Lock the users in id order until the transaction ends (PostgreSQL/MySQL)."""
    selected = _explicit_ids(User.id, user_ids)
    await db.execute(select(User.id).where(selected).order_by(User.id).with_for_update(key_share=True))


async def _reset_users_traffic_and_log(
    db: AsyncSession, user_ids: Sequence[int], *, clean_chart_data: bool = False
) -> None:
    """Log and zero the users' traffic, drop their next plans and passed data-usage reminders, and reactivate
    limited users, with the same few statements for any number of users.

    The traffic is logged from the row as the reset writes it, not from the copy loaded before: record_usages keeps
    adding to `used_traffic` meanwhile, and logging a stale value then writing 0 drops that traffic from both the
    new period and the lifetime total. The rows are locked first (PostgreSQL/MySQL); on SQLite the INSERT is the
    first write, so it takes the write lock before it reads them."""
    if not user_ids:
        return
    selected = _explicit_ids(User.id, user_ids)
    await lock_users(db, user_ids)

    reset_at = bindparam("reset_at", datetime.now(UTC), type_=UserUsageResetLogs.reset_at.type)
    await db.execute(
        insert(UserUsageResetLogs.__table__).from_select(
            ["user_id", "used_traffic_at_reset", "reset_at"],
            select(User.id, User.used_traffic, reset_at).where(selected),
        )
    )
    reset_status = case((User.status == UserStatus.limited, UserStatus.active), else_=User.status)
    await db.execute(
        update(User)
        .where(selected)
        .values(used_traffic=0, status=reset_status)
        .execution_options(synchronize_session=False)
    )
    await db.execute(delete(NextPlan).where(_explicit_ids(NextPlan.user_id, user_ids)))
    await db.execute(
        delete(NotificationReminder).where(
            _explicit_ids(NotificationReminder.user_id, user_ids),
            NotificationReminder.type == ReminderType.data_usage,
            NotificationReminder.threshold > 0,
        )
    )
    if clean_chart_data:
        await db.execute(delete(NodeUserUsage).where(_explicit_ids(NodeUserUsage.user_id, user_ids)))


async def reset_user_data_usage(
    db: AsyncSession, db_user: User, *, clean_chart_data: bool = False, commit: bool = True
) -> User:
    """
    Resets the data usage of a user and logs the reset.

    Args:
        db (AsyncSession): Database session.
        dbuser (User): The user object whose data usage is to be reset.

    Returns:
        User: The updated user object.
    """
    await _reset_users_traffic_and_log(db, [db_user.id], clean_chart_data=clean_chart_data)

    if commit:
        await db.commit()
        await refresh_and_load_user(db, db_user)
    else:
        # The reset ran in SQL: reload what it changed so the caller keeps editing an up-to-date user
        await db.refresh(db_user, attribute_names=["used_traffic", "status", "next_plan"])
    return db_user


async def bulk_reset_user_data_usage(
    db: AsyncSession, users: list[User], *, clean_chart_data: bool = False, commit: bool = True
) -> list[User]:
    """
    Resets the data usage for a list of users and logs the reset.

    The users are reloaded with `populate_existing`: with `commit=False`, pending in-memory changes on them are
    discarded, so flush them first.

    Args:
        db (AsyncSession): Database session.
        users (list[User]): The list of user objects whose data usage is to be reset.

    Returns:
        list[User]: The updated list of user objects.
    """
    user_ids = [db_user.id for db_user in users]
    await _reset_users_traffic_and_log(db, user_ids, clean_chart_data=clean_chart_data)
    if commit:
        await db.commit()
    # One reload for all users (with the node-sync relations), without materializing their reset history
    return await get_users_by_ids(
        db,
        user_ids,
        load_admin_role=True,
        load_group_inbounds=True,
        load_usage_logs=False,
        load_lifetime_used_traffic=True,
        populate_existing=True,
    )


def build_revoked_proxy_settings(db_user: User) -> dict:
    proxy_settings = ProxyTable()
    proxy_settings.wireguard.peer_ips = db_user.proxy_settings.get("wireguard", {}).get("peer_ips", []) or []
    # Revoke rotates only the MTProto secret (left None here, assigned on the write path); keep the policy fields.
    mtproto = db_user.proxy_settings.get("mtproto")
    if isinstance(mtproto, dict):
        proxy_settings.mtproto = MtprotoSettings.model_validate(
            {key: mtproto[key] for key in ("user_ad_tag", "max_tcp_conns", "max_unique_ips") if key in mtproto}
        )
    return proxy_settings.dict()


async def _next_plan_is_due(db: AsyncSession, db_user: User, condition: ColumnElement[bool]) -> bool:
    """Lock the user and check that it still matches the condition and still has the next plan it was loaded with."""
    # The plan is computed from these, or SQLAlchemy leaves them out of the UPDATE when they equal the loaded value
    columns = (
        User.data_limit,
        User.used_traffic,
        User.data_limit_reset_strategy,
        User.proxy_settings,
        User._expire,
        User.online_at,
        User.on_hold_expire_duration,
        User.on_hold_timeout,
    )
    locked = select(*columns).where(User.id == db_user.id, condition).with_for_update(key_share=True)
    row = (await db.execute(locked)).one_or_none()
    if row is None:
        return False
    # A locking read: on MySQL a plain one shows the state from the start of the transaction
    next_plan = select(NextPlan.id).where(NextPlan.user_id == db_user.id).with_for_update()
    if (await db.scalars(next_plan)).all() != [db_user.next_plan.id]:
        return False
    for column, value in zip(columns, row):
        set_committed_value(db_user, column.key, value)
    if db_user.next_plan.user_template_id is not None:
        # The template replaces the groups. An edit may have changed the stored ones, so delete those rows here.
        # Reading the groups instead would also lock them on MariaDB, and a group edit locks them before the subnets.
        await db.execute(delete(users_groups_association).where(users_groups_association.c.user_id == db_user.id))
        set_committed_value(db_user, "groups", [])
    return True


async def reset_user_by_next(
    db: AsyncSession,
    db_user: User,
    *,
    clean_chart_data: bool = False,
    condition: ColumnElement[bool] | None = None,
) -> User | None:
    """
    Resets the data usage of a user based on next user.

    Args:
        db (AsyncSession): Database session.
        dbuser (User): The user object whose data usage is to be reset.
        condition: If provided, only apply the plan if the user still matches it when the row is written.

    Returns:
        User: The updated user object, or None if the user no longer matches the condition or its next plan
            was changed. Nothing is committed then, and the caller has to roll back.
    """
    if condition is not None and db_user.next_plan is None:
        return None
    has_template = db_user.next_plan.user_template_id is not None
    if has_template:
        await db_user.next_plan.awaitable_attrs.user_template
        await db_user.next_plan.user_template.awaitable_attrs.groups
    if condition is not None:
        if has_template:
            # The allocation below needs the subnet rows, and every writer locks them before user rows
            await ensure_wireguard_subnet_pools(db)
        if not await _next_plan_is_due(db, db_user, condition):
            return None
    if has_template:
        db_user.groups = db_user.next_plan.user_template.groups
        await sync_user_allocations(db, db_user, accessible_tags=await tags_from_groups(db_user.groups))

    now = datetime.now(UTC)
    db_user.status = UserStatus.active
    db_user.on_hold_expire_duration = None
    db_user.on_hold_timeout = None
    db_user.edit_at = now
    # Traffic used past the limit leaves nothing to carry over: a negative rest would turn the plan unlimited.
    remaining_traffic = max((db_user.data_limit or 0) - db_user.used_traffic, 0)
    if db_user.next_plan.user_template_id is None:
        db_user.data_limit = db_user.next_plan.data_limit + (
            0 if not db_user.next_plan.add_remaining_traffic else remaining_traffic
        )
        db_user.expire = now + timedelta(seconds=db_user.next_plan.expire) if db_user.next_plan.expire else None
    else:
        db_user.data_limit = db_user.next_plan.user_template.data_limit + (
            0 if not db_user.next_plan.add_remaining_traffic else remaining_traffic
        )
        if db_user.next_plan.user_template.status is UserStatusCreate.on_hold:
            db_user.status = UserStatus.on_hold
            db_user.on_hold_expire_duration = db_user.next_plan.user_template.expire_duration
            db_user.on_hold_timeout = (
                now + timedelta(seconds=db_user.next_plan.user_template.on_hold_timeout)
                if db_user.next_plan.user_template.on_hold_timeout
                else None
            )
            # Only connections after renewal may start this plan.
            db_user.online_at = None
            db_user.expire = None
        else:
            db_user.expire = (
                now + timedelta(seconds=db_user.next_plan.user_template.expire_duration)
                if db_user.next_plan.user_template.expire_duration
                else None
            )

        db_user.data_limit_reset_strategy = db_user.next_plan.user_template.data_limit_reset_strategy

    await _reset_users_traffic_and_log(db, [db_user.id], clean_chart_data=clean_chart_data)
    await db.commit()
    await refresh_and_load_user(db, db_user)
    return db_user


def _revoked_proxy_settings(db_user: User, prepared: dict | None) -> dict:
    """The new credentials of a user, with the WireGuard addresses and the MTProto limits that are stored now: an edit
    may have changed the ones the credentials were prepared with."""
    stored = build_revoked_proxy_settings(db_user)
    if prepared is None:
        return stored
    return {
        **prepared,
        "wireguard": {**prepared["wireguard"], "peer_ips": stored["wireguard"]["peer_ips"]},
        "mtproto": {**stored["mtproto"], "secret": prepared["mtproto"]["secret"]},
    }


async def revoke_user_sub(db: AsyncSession, db_user: User, *, proxy_settings: dict | None = None) -> User:
    """
    Revokes the subscription of a user and updates proxies settings.

    Args:
        db (AsyncSession): Database session.
        db_user (User): The user object whose subscription is to be revoked.

    Returns:
        User: The updated user object.
    """
    await _load_stored_proxy_settings(db, [db_user])
    db_user.sub_revoked_at = datetime.now(UTC)
    db_user.proxy_settings = _revoked_proxy_settings(db_user, proxy_settings)
    await db.commit()
    await refresh_and_load_user(db, db_user)
    return db_user


async def bulk_revoke_user_sub(
    db: AsyncSession, users: list[User], *, proxy_settings_by_user_id: dict[int, dict] | None = None
) -> list[User]:
    """
    Revoke subscriptions for multiple users in a single transaction.

    Args:
        db (AsyncSession): Database session.
        users (list[User]): Users whose subscriptions should be revoked.

    Returns:
        list[User]: The refreshed users.
    """
    await _load_stored_proxy_settings(db, users)
    revoked_at = datetime.now(UTC)
    for user in users:
        user.sub_revoked_at = revoked_at
        user.proxy_settings = _revoked_proxy_settings(user, (proxy_settings_by_user_id or {}).get(user.id))

    await db.commit()
    # One reload for all users (with the node-sync relations), without materializing their reset history
    return await get_users_by_ids(
        db,
        [user.id for user in users],
        load_admin_role=True,
        load_group_inbounds=True,
        load_usage_logs=False,
        load_lifetime_used_traffic=True,
        populate_existing=True,
    )


@asynccontextmanager
async def _subscription_update_read_session(db: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Read committed updates without reusing the caller's pre-flush snapshot."""
    await flush_user_sub_updates()
    # MySQL/MariaDB REPEATABLE READ may already have a snapshot from the
    # authorization/user lookup. A separate session sees the flushed rows
    # without committing or rolling back any work owned by the caller.
    async with AsyncSession(bind=db.bind, expire_on_commit=False) as read_db:
        yield read_db


async def user_sub_update(
    db: AsyncSession, user_id: int, user_agent: str, ip: str | None = None, hwid: str | None = None
) -> None:
    """
    Queue a subscription-update row. The request session is unused; writes are
    flushed in the background so the public /sub path stays read-mostly.

    Args:
        db (AsyncSession): Database session (unused; kept for call-site compatibility).
        user_id (int): The user id whose subscription is to be updated.
        user_agent (str): The user agent string.
        ip (str | None): The client IP address.
        hwid (str | None): The hardware ID of the client.
    """
    _ = db
    await queue_user_sub_update(user_id, user_agent, ip=ip, hwid=hwid)


async def get_users_sub_update_list(
    db: AsyncSession, user_id: int, offset: int = 0, limit: int = 10
) -> tuple[Sequence[UserSubscriptionUpdate], int]:
    stmt = (
        select(UserSubscriptionUpdate)
        .where(UserSubscriptionUpdate.user_id == user_id)
        .order_by(desc(UserSubscriptionUpdate.created_at))
    )

    async with _subscription_update_read_session(db) as read_db:
        result = await read_db.execute(select(func.count()).select_from(stmt.subquery()))
        count = result.scalar() or 0

        if offset:
            stmt = stmt.offset(offset)
        if limit:
            stmt = stmt.limit(limit)

        result = (await read_db.execute(stmt)).unique().scalars().all()

    return result, count


def _subscription_update_from_clause(
    user_id: int | None = None,
    admin_id: int | None = None,
):
    conditions = []
    if user_id is not None:
        conditions.append(UserSubscriptionUpdate.user_id == user_id)
        from_clause = UserSubscriptionUpdate.__table__
    elif admin_id is not None:
        from_clause = UserSubscriptionUpdate.__table__.join(User, UserSubscriptionUpdate.user_id == User.id)
        conditions.append(User.admin_id == admin_id)
    else:
        # The owner-wide chart does not read any users columns. Keeping this
        # history-only lets the created_at index drive the global time range.
        from_clause = UserSubscriptionUpdate.__table__
    return from_clause, conditions


async def get_users_subscription_agent_counts(
    db: AsyncSession,
    user_id: int | None = None,
    admin_id: int | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    period: Period | None = None,
) -> list[tuple[str, int]]:
    stmt = select(UserSubscriptionUpdate.user_agent, func.count().label("count"))
    from_clause, conditions = _subscription_update_from_clause(user_id=user_id, admin_id=admin_id)

    if start is not None:
        start_utc = (
            get_complete_period_start_for_filter(start, period) if period is not None else to_utc_for_filter(start)
        )
        conditions.append(UserSubscriptionUpdate.created_at >= start_utc)
    if end is not None:
        conditions.append(UserSubscriptionUpdate.created_at < to_utc_for_filter(end))

    stmt = stmt.select_from(from_clause)
    if conditions:
        stmt = stmt.where(and_(*conditions))
    stmt = stmt.group_by(UserSubscriptionUpdate.user_agent)

    async with _subscription_update_read_session(db) as read_db:
        result = await read_db.execute(stmt)
    return [(agent, count) for agent, count in result.all()]


async def get_users_subscription_agent_stats(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    period: Period = Period.hour,
    user_id: int | None = None,
    admin_id: int | None = None,
) -> list[dict]:
    """Retrieve subscription update counts grouped by agent and period."""
    trunc_expr = _build_trunc_expression(db, period, UserSubscriptionUpdate.created_at, start)
    start_utc = get_complete_period_start_for_filter(start, period)
    end_utc = to_utc_for_filter(end)
    from_clause, conditions = _subscription_update_from_clause(user_id=user_id, admin_id=admin_id)
    conditions.extend(
        [
            UserSubscriptionUpdate.created_at >= start_utc,
            UserSubscriptionUpdate.created_at < end_utc,
        ]
    )

    stmt = (
        select(
            trunc_expr.label("period_start"),
            UserSubscriptionUpdate.user_agent.label("agent"),
            func.count().label("count"),
        )
        .select_from(from_clause)
        .where(and_(*conditions))
        .group_by(trunc_expr, UserSubscriptionUpdate.user_agent)
        .order_by(trunc_expr)
    )

    async with _subscription_update_read_session(db) as read_db:
        result = await read_db.execute(stmt)
    dialect = db.bind.dialect.name
    rows = []
    for row in result.mappings():
        row_dict = dict(row)
        attach_timezone_to_period_start(row_dict, start.tzinfo, dialect)
        rows.append(row_dict)
    return rows


AUTODELETE_BATCH_SIZE = 100
AUTODELETE_MAX_USERS_PER_RUN = 1000
AUTODELETE_MAX_RETRIES = 3


def _wireguard_settings(proxy_settings: dict | None):
    return (proxy_settings or {}).get("wireguard")


async def autodelete_expired_users(
    db: AsyncSession,
    include_limited_users: bool = False,
    default_autodelete_days: int | None = None,
    *,
    batch_size: int = AUTODELETE_BATCH_SIZE,
    max_users: int = AUTODELETE_MAX_USERS_PER_RUN,
) -> list[UserNotificationResponse]:
    """
    Deletes expired (optionally also limited) users whose auto-delete time has passed.

    Args:
        db (AsyncSession): Database session
        include_limited_users (bool, optional): Whether to delete limited users as well.
            Defaults to False.
        default_autodelete_days (int | None): Fallback retention for users without
            an individual policy. ``None`` or a negative value keeps them.
        batch_size (int): Maximum users deleted in each transaction.
        max_users (int): Maximum users deleted during this invocation.

    Returns:
        list[UserNotificationResponse]: List of deleted users.
    """
    target_status = [UserStatus.expired] if not include_limited_users else [UserStatus.expired, UserStatus.limited]

    fallback_days = -1 if default_autodelete_days is None else default_autodelete_days
    if batch_size <= 0 or max_users <= 0:
        raise ValueError("batch_size and max_users must be positive")
    auto_delete = func.coalesce(User.auto_delete_in_days, literal(fallback_days))

    eligibility_conditions = (
        auto_delete >= 0,  # Negative values prevent auto-deletion
        User.status.in_(target_status),
        User.last_status_change.isnot(None),
        # Compare with the app's UTC time: NOW() on MySQL is the session time zone. The bind is time zone aware
        # so PostgreSQL does not read it in the session time zone either.
        ElapsedSeconds(literal(datetime.now(UTC), DateTime(timezone=True)), User.last_status_change)
        # 36,500 days in seconds does not fit a 32-bit integer
        >= cast(auto_delete, BigInteger) * 86_400,
    )
    candidate_query = select(User.id, User.proxy_settings).where(*eligibility_conditions).order_by(User.id)

    result: list[UserNotificationResponse] = []
    retries = 0
    while len(result) < max_users:
        current_batch_size = min(batch_size, max_users - len(result))
        candidates = (await db.execute(candidate_query.limit(current_batch_size))).all()
        if not candidates:
            break
        candidate_ids = [candidate.id for candidate in candidates]
        prelocked = {candidate.id: _wireguard_settings(candidate.proxy_settings) for candidate in candidates}
        # remove_users releases WireGuard peer IPs, which locks subnet rows: take them before the user rows
        await lock_users_subnets(db, [candidate.proxy_settings for candidate in candidates])

        # Revalidate after candidate selection, then hold row locks until remove_users commits.
        # This prevents a concurrent status or retention-policy update from racing the delete.
        locked_query = (
            select(User)
            .where(User.id.in_(candidate_ids), *eligibility_conditions)
            # Load what the notifications read in a few batched statements, not per user. Separate statements keep
            # the locking read at one row per user (no collection joins)
            .options(
                joinedload(User.admin),
                selectinload(User.next_plan),
                # only the total is read, so the reset history itself is not loaded
                with_expression(User._reseted_usage_query, _user_reset_traffic_subquery()),
                selectinload(User.groups),
            )
            .order_by(User.id)
            .with_for_update(of=User, skip_locked=True)
        )
        expired_users = (await db.scalars(locked_query)).unique().all()
        if not expired_users:
            break
        if any(_wireguard_settings(user.proxy_settings) != prelocked[user.id] for user in expired_users):
            # A peer IP moved after the candidates were read, so its subnet row is not locked yet: start the batch over
            await db.rollback()
            retries += 1
            if retries > AUTODELETE_MAX_RETRIES:
                break
            continue

        for user in expired_users:
            result.append(UserNotificationResponse.model_validate(user))

        await remove_users(db, expired_users)

        if len(candidate_ids) < current_batch_size:
            break

    return result


async def get_all_users_usages(
    db: AsyncSession,
    admins: Sequence[str] | None,
    start: datetime,
    end: datetime,
    period: Period = Period.hour,
    node_id: int | None = None,
    group_by_node: bool = False,
    core_id: int | None = None,
    group_by_admin: bool = False,
) -> UserUsageStatsList:
    """
    Retrieves aggregated usage data for all users of an admin within a specified time range,
    grouped by the specified time period.
    Groups data by periods in the timezone of the start/end parameters.

    Args:
        db (AsyncSession): Database session for querying.
        admins (Sequence[str] | None): Admin usernames to filter users by. If None/empty, include all admins.
        start (datetime): Start of the period (with timezone).
        end (datetime): End of the period (with timezone).
        period (Period): Time period to group by ('minute', 'hour', 'day', 'month').
        node_id (Optional[int]): Filter results by specific node ID if provided
        group_by_node (bool): Whether to group results by node.
        core_id (Optional[int]): Filter results by the nodes of a specific core config if provided
        group_by_admin (bool): Whether to group results by the users' admin (0 for users without admin).

    Returns:
        UserUsageStatsList: Aggregated usage data for each period.
    """
    admins_filter = admins or None

    # Build the appropriate truncation expression
    trunc_expr = _build_trunc_expression(db, period, NodeUserUsage.created_at, start)

    # Filter using UTC timestamps (DB stores naive UTC) from first complete bucket
    start_utc = get_complete_period_start_for_filter(start, period)
    end_utc = to_utc_for_filter(end)
    conditions = [
        NodeUserUsage.created_at >= start_utc,
        NodeUserUsage.created_at < end_utc,
    ]
    if admins_filter:
        conditions.append(Admin.username.in_(admins_filter))

    if core_id is not None:
        conditions.append(NodeUserUsage.node_id.in_(select(Node.id).where(Node.core_config_id == core_id)))

    if node_id is not None:
        conditions.append(NodeUserUsage.node_id == node_id)
    else:
        node_id = -1

    dialect = db.bind.dialect.name
    from_clause = NodeUserUsage.__table__
    if _usage_history_needs_users_join(dialect, admins_filter, group_by_admin):
        from_clause = from_clause.join(User, User.id == NodeUserUsage.user_id)
    if admins_filter:
        from_clause = from_clause.join(Admin, Admin.id == User.admin_id)

    if group_by_node:
        stmt = (
            select(
                trunc_expr.label("period_start"),
                func.coalesce(NodeUserUsage.node_id, 0).label("node_id"),
                func.sum(NodeUserUsage.used_traffic).label("total_traffic"),
            )
            .select_from(from_clause)
            .where(and_(*conditions))
            .group_by(trunc_expr, NodeUserUsage.node_id)
            .order_by(trunc_expr)
        )
    elif group_by_admin:
        stmt = (
            select(
                trunc_expr.label("period_start"),
                func.coalesce(User.admin_id, 0).label("admin_id"),
                func.sum(NodeUserUsage.used_traffic).label("total_traffic"),
            )
            .select_from(from_clause)
            .where(and_(*conditions))
            .group_by(trunc_expr, User.admin_id)
            .order_by(trunc_expr)
        )
    else:
        stmt = (
            select(trunc_expr.label("period_start"), func.sum(NodeUserUsage.used_traffic).label("total_traffic"))
            .select_from(from_clause)
            .where(and_(*conditions))
            .group_by(trunc_expr)
            .order_by(trunc_expr)
        )

    result = await db.execute(stmt)

    stats = {}
    for row in result.mappings():
        row_dict = dict(row)
        node_id_val = row_dict.pop("node_id", node_id)
        # Stats are keyed by admin id instead of node id when grouped by admin
        stats_key = row_dict.pop("admin_id", node_id_val)

        # Attach timezone info to period_start
        attach_timezone_to_period_start(row_dict, start.tzinfo, dialect)

        if stats_key not in stats:
            stats[stats_key] = []
        stats[stats_key].append(UserUsageStat(**row_dict))

    return UserUsageStatsList(period=period, start=start, end=end, stats=stats)


def _usage_history_needs_users_join(dialect: str, admins_filter: Sequence[str] | None, group_by_admin: bool) -> bool:
    # PostgreSQL, MySQL and MariaDB delete a user's history rows through ON DELETE CASCADE, so joining every row to
    # users only matters for admin scoping. SQLite does not enforce foreign keys and keeps orphan rows to filter out.
    return bool(admins_filter) or group_by_admin or dialect == "sqlite"


async def get_users_usage_totals(
    db: AsyncSession,
    admins: Sequence[str] | None,
    start: datetime,
    end: datetime,
    node_id: int | None = None,
    group_by_node: bool = False,
    limit: int = 10,
) -> UserUsageTotalsList:
    """Retrieves users ranked by their total traffic within a time range."""
    admins_filter = admins or None

    conditions = [
        NodeUserUsage.created_at >= to_utc_for_filter(start),
        NodeUserUsage.created_at < to_utc_for_filter(end),
    ]
    if admins_filter:
        conditions.append(Admin.username.in_(admins_filter))

    if node_id is not None:
        conditions.append(NodeUserUsage.node_id == node_id)

    from_clause = NodeUserUsage.__table__
    if _usage_history_needs_users_join(db.bind.dialect.name, admins_filter, False):
        from_clause = from_clause.join(User, User.id == NodeUserUsage.user_id)
    if admins_filter:
        from_clause = from_clause.join(Admin, Admin.id == User.admin_id)

    user_totals = (
        select(NodeUserUsage.user_id, func.sum(NodeUserUsage.used_traffic).label("total_traffic"))
        .select_from(from_clause)
        .where(and_(*conditions))
        .group_by(NodeUserUsage.user_id)
        .having(func.sum(NodeUserUsage.used_traffic) > 0)
        .subquery()
    )

    total, total_traffic = (
        await db.execute(
            select(func.count(), func.coalesce(func.sum(user_totals.c.total_traffic), 0)).select_from(user_totals)
        )
    ).one()

    ranked_page = (
        select(user_totals).order_by(user_totals.c.total_traffic.desc(), user_totals.c.user_id).limit(limit).subquery()
    )

    result = await db.execute(
        select(User.id.label("user_id"), User.username, User.status, ranked_page.c.total_traffic)
        .join(ranked_page, ranked_page.c.user_id == User.id)
        .order_by(ranked_page.c.total_traffic.desc(), ranked_page.c.user_id)
    )
    page_rows = result.mappings().all()

    nodes_by_user: dict[int, list[UserNodeUsageTotal]] = {}
    if group_by_node and page_rows:
        nodes_by_user = {row["user_id"]: [] for row in page_rows}

        node_key = func.coalesce(NodeUserUsage.node_id, 0)
        node_result = await db.execute(
            select(
                NodeUserUsage.user_id,
                node_key.label("node_id"),
                func.sum(NodeUserUsage.used_traffic).label("total_traffic"),
            )
            .select_from(from_clause)
            .where(and_(*conditions, NodeUserUsage.user_id.in_(list(nodes_by_user))))
            .group_by(NodeUserUsage.user_id, NodeUserUsage.node_id)
            .order_by(node_key)
        )
        for row in node_result.mappings():
            nodes_by_user[row["user_id"]].append(
                UserNodeUsageTotal(node_id=row["node_id"], total_traffic=row["total_traffic"])
            )

    return UserUsageTotalsList(
        start=start,
        end=end,
        total_traffic=total_traffic,
        total=total,
        users=[UserUsageTotal(**row, nodes=nodes_by_user.get(row["user_id"])) for row in page_rows],
    )


async def get_user_count_metric_stats(
    db: AsyncSession,
    admins: Sequence[str] | None,
    start: datetime,
    end: datetime,
    period: Period = Period.hour,
    metric: UserCountMetric = UserCountMetric.online,
    node_id: int | None = None,
    group_by_node: bool = False,
) -> UserCountMetricStatsList:
    """Retrieves one distinct user count metric from node_user_usages."""
    validate_user_count_metric_scope(metric, node_id=node_id, group_by_node=group_by_node)

    query_parts = _build_user_count_query_parts(db, admins, start, end, period, metric, node_id)
    count_expr = _build_user_count_metric_expression(metric).label("count")
    use_distinct_pairs = _user_count_buckets_from_distinct_pairs(query_parts["dialect"])

    if use_distinct_pairs:
        # One pass over the history rows: the bucket counts and the period total both come from the pairs
        stmt = _build_user_count_buckets_from_distinct_pairs(query_parts, metric, group_by_node)
    elif group_by_node:
        stmt = (
            select(
                query_parts["trunc_expr"].label("period_start"),
                func.coalesce(NodeUserUsage.node_id, 0).label("node_id"),
                count_expr,
            )
            .select_from(query_parts["from_clause"])
            .where(and_(*query_parts["conditions"]))
            .group_by(query_parts["trunc_expr"], NodeUserUsage.node_id)
            .order_by(query_parts["trunc_expr"], NodeUserUsage.node_id)
        )
    else:
        stmt = (
            select(query_parts["trunc_expr"].label("period_start"), count_expr)
            .select_from(query_parts["from_clause"])
            .where(and_(*query_parts["conditions"]))
            .group_by(query_parts["trunc_expr"])
            .order_by(query_parts["trunc_expr"])
        )

    count_during_period = 0
    if not use_distinct_pairs:
        total_stmt = select(count_expr).select_from(query_parts["from_clause"]).where(and_(*query_parts["conditions"]))
        count_during_period = (await db.execute(total_stmt)).scalar_one() or 0
    result = await db.execute(stmt)

    stats = {}
    for row in result.mappings():
        row_dict = dict(row)
        if use_distinct_pairs:
            count_during_period = row_dict.pop("count_during_period") or 0
        node_id_val = row_dict.pop("node_id", query_parts["stats_key"])

        attach_timezone_to_period_start(row_dict, start.tzinfo, query_parts["dialect"])

        if node_id_val not in stats:
            stats[node_id_val] = []
        stats[node_id_val].append(UserCountMetricStat(**row_dict))

    return UserCountMetricStatsList(
        metric=metric,
        period=period,
        start=start,
        end=end,
        count_during_period=count_during_period,
        stats=stats,
    )


def _build_user_count_query_parts(
    db: AsyncSession,
    admins: Sequence[str] | None,
    start: datetime,
    end: datetime,
    period: Period,
    metric: UserCountMetric,
    node_id: int | None,
) -> dict:
    admins_filter = admins or None
    trunc_expr = _build_trunc_expression(db, period, NodeUserUsage.created_at, start)
    start_utc = get_complete_period_start_for_filter(start, period)
    end_utc = to_utc_for_filter(end)
    conditions = [
        NodeUserUsage.created_at >= start_utc,
        NodeUserUsage.created_at < end_utc,
    ]

    if admins_filter:
        conditions.append(Admin.username.in_(admins_filter))

    stats_key = node_id
    if node_id is not None:
        conditions.append(NodeUserUsage.node_id == node_id)
    else:
        stats_key = -1

    # Online counts only read node_user_usages. Avoid joining every history row
    # to users unless a status metric or an admin scope actually needs it.
    from_clause = NodeUserUsage.__table__
    if metric != UserCountMetric.online or admins_filter:
        from_clause = from_clause.join(User, User.id == NodeUserUsage.user_id)
    if admins_filter:
        from_clause = from_clause.join(Admin, Admin.id == User.admin_id)

    return {
        "conditions": conditions,
        "dialect": db.bind.dialect.name,
        "from_clause": from_clause,
        "stats_key": stats_key,
        "trunc_expr": trunc_expr,
    }


def _build_user_count_metric_expression(metric: UserCountMetric):
    return func.count(func.distinct(_user_count_metric_user_id(metric)))


def _user_count_metric_user_id(metric: UserCountMetric):
    """The user id a history row counts for in this metric, NULL when the row does not count."""
    if metric == UserCountMetric.online:
        return NodeUserUsage.user_id
    if metric == UserCountMetric.expired:
        return case((User.status == UserStatus.expired, NodeUserUsage.user_id), else_=None)
    if metric == UserCountMetric.limited:
        return case((User.status == UserStatus.limited, NodeUserUsage.user_id), else_=None)
    raise ValueError(f"Unsupported user count metric: {metric}")


def _user_count_buckets_from_distinct_pairs(dialect: str) -> bool:
    # PostgreSQL cannot hash count(DISTINCT ...), so a per-bucket count sorts every history row in range.
    # MySQL and MariaDB are faster with plain count(DISTINCT ...).
    return dialect == "postgresql"


def _build_user_count_buckets_from_distinct_pairs(query_parts: dict, metric: UserCountMetric, group_by_node: bool):
    """Per-bucket distinct user counts as a count over DISTINCT (bucket, [node,] user) rows.

    Same result as count(DISTINCT ...) per bucket: a NULL user id (a row the metric does not count) is kept as
    one pair, so its bucket still appears, and count() skips it.

    Each row also carries count_during_period, the distinct users over the whole range. It is counted from the
    pairs (at most buckets x users rows) instead of a second scan that sorts every history row in range.
    PostgreSQL materializes the CTE because it is read twice, so the history rows are scanned once.
    """
    pair_columns = [query_parts["trunc_expr"].label("period_start")]
    if group_by_node:
        pair_columns.append(NodeUserUsage.node_id.label("node_id"))
    pairs = (
        select(*pair_columns, _user_count_metric_user_id(metric).label("user_id"))
        .select_from(query_parts["from_clause"])
        .where(and_(*query_parts["conditions"]))
        .distinct()
        .cte("user_count_pairs")
    )
    count_during_period = select(func.count(func.distinct(pairs.c.user_id))).scalar_subquery()

    group_columns = [pairs.c.period_start]
    output_columns = [pairs.c.period_start]
    if group_by_node:
        group_columns.append(pairs.c.node_id)
        output_columns.append(func.coalesce(pairs.c.node_id, 0).label("node_id"))
    return (
        select(
            *output_columns,
            func.count(pairs.c.user_id).label("count"),
            count_during_period.label("count_during_period"),
        )
        .group_by(*group_columns)
        .order_by(*group_columns)
    )


async def update_users_status(
    db: AsyncSession, users: list[User], status: UserStatus, *, condition: ColumnElement[bool] | None = None
) -> list[User]:
    """
    Updates a users status and records the time of change.

    Args:
        db (AsyncSession): Database session.
        users list[User]: The users list to update.
        status (UserStatus): The new status.
        condition: If provided, only update the users that still match it when the row is written.

    Returns:
        list[User]: The user objects whose row this call updated.
    """
    if not users:
        return []

    user_ids = [user.id for user in users]
    selected = [User.id.in_(user_ids)]
    if condition is not None:
        selected.append(condition)
    changed_at = datetime.now(UTC)
    reseted_usage = _snapshot_reseted_usage(users)
    returning = db.bind.dialect.update_returning
    if condition is not None and not returning:
        # MySQL/MariaDB cannot return the updated rows: lock the matching ones first, then update exactly those
        locked = select(User.id).where(*selected).order_by(User.id).with_for_update()
        user_ids = (await db.execute(locked)).scalars().all()
        selected = [User.id.in_(user_ids)]
    stmt = (
        update(User)
        .where(locked_in_id_order(db, User, *selected))
        .values(status=status, last_status_change=changed_at)
        .execution_options(synchronize_session=False)
    )
    if returning:
        user_ids = (await db.execute(stmt.returning(User.id))).scalars().all()
    elif user_ids:
        await db.execute(stmt)
    await db.commit()

    updated_ids = set(user_ids)
    users = [user for user in users if user.id in updated_ids]
    # These users were eager-loaded by the scheduled status queries. Keep their
    # relationships intact instead of refreshing every user after the bulk update.
    # The values are already saved: a plain assignment would write them again on the next commit
    # of this session, over an edit that was committed in between.
    for user in users:
        set_committed_value(user, "status", status)
        set_committed_value(user, "last_status_change", changed_at)
    _restore_reseted_usage(users, reseted_usage)
    return users


async def set_owner(db: AsyncSession, db_user: User, admin: Admin) -> User:
    """
    Sets the owner (admin) of a user.

    Args:
        db (AsyncSession): Database session.
        db_user (User): The user object whose owner is to be set.
        admin (Admin): The admin to set as owner.

    Returns:
        User: The updated user object.
    """
    old_admin = db_user.admin
    db_user.admin = admin

    # Update admin traffic counters
    if old_admin and old_admin.id != admin.id:
        old_admin.used_traffic -= db_user.used_traffic
        admin.used_traffic += db_user.used_traffic

    await db.commit()
    await refresh_and_load_user(db, db_user)
    return db_user


async def bulk_set_owner(db: AsyncSession, users: list[User], admin: Admin) -> list[User]:
    """
    Set the same owner for multiple users in a single transaction.

    Args:
        db (AsyncSession): Database session.
        users (list[User]): Users to update.
        admin (Admin): Admin that should become the owner.

    Returns:
        list[User]: The refreshed users.
    """
    # Group users by old admin to update traffic counters
    admin_traffic_changes = {}
    total_traffic_to_add = 0

    for user in users:
        old_admin = user.admin
        # Only traffic that moves from another admin counts, like set_owner.
        if old_admin and old_admin.id != admin.id:
            if old_admin.id not in admin_traffic_changes:
                admin_traffic_changes[old_admin.id] = 0
            admin_traffic_changes[old_admin.id] -= user.used_traffic
            total_traffic_to_add += user.used_traffic
        user.admin = admin

    # Update old admins' traffic
    for admin_id, traffic_change in admin_traffic_changes.items():
        await db.execute(
            update(Admin).where(Admin.id == admin_id).values(used_traffic=Admin.used_traffic + traffic_change)
        )

    # Update new admin's traffic
    if total_traffic_to_add > 0:
        await db.execute(
            update(Admin).where(Admin.id == admin.id).values(used_traffic=Admin.used_traffic + total_traffic_to_add)
        )

    await db.commit()
    for user in users:
        await refresh_and_load_user(db, user)
    return users


async def start_users_expire(
    db: AsyncSession, users: list[User], *, condition: ColumnElement[bool] | None = None
) -> list[User]:
    """
    Starts the expiration timer for a user.

    Args:
        db (AsyncSession): Database session.
        users list[User]: The users list whose expiration timer is to be started.
        condition: If provided, only start the users that still match it when the row is written.

    Returns:
        list[User]: The user objects whose row this call updated.
    """
    if not users:
        return []

    now = datetime.now(UTC)
    params = []
    # An edit may have changed the user since it was loaded: lock the rows and take the duration from there
    selected = [_explicit_ids(User.id, [user.id for user in users])]
    if condition is not None:
        selected.append(condition)
    locked = (
        select(User.id, User.on_hold_expire_duration).where(*selected).order_by(User.id).with_for_update(key_share=True)
    )
    durations = {row.id: row.on_hold_expire_duration for row in await db.execute(locked)}
    users = [user for user in users if user.id in durations]
    # Core UPDATE expires mapped state, including query_expression. Keep the
    # already-loaded lifetime aggregate so later pydantic validation stays async-safe.
    reseted_usage = _snapshot_reseted_usage(users)
    for user_id, stored_duration in durations.items():
        duration = _safe_on_hold_expire_duration(stored_duration)
        expire_time = now + timedelta(seconds=duration) if duration is not None else None
        params.append({"u_id": user_id, "u_expire": expire_time})

    if not params:
        await db.commit()
        return []

    await db.execute(
        update(User.__table__)
        .where(User.__table__.c.id == bindparam("u_id"))
        .values(
            expire=bindparam("u_expire"),
            on_hold_expire_duration=None,
            on_hold_timeout=None,
            status=UserStatus.active,
        )
        .execution_options(synchronize_session=False),
        params,
    )
    await db.commit()
    # Already saved: a plain assignment would write the values again on the next commit of this session
    expires = {param["u_id"]: param["u_expire"] for param in params}
    for user in users:
        set_committed_value(user, "_expire", expires[user.id])
        set_committed_value(user, "on_hold_expire_duration", None)
        set_committed_value(user, "on_hold_timeout", None)
        set_committed_value(user, "status", UserStatus.active)
    _restore_reseted_usage(users, reseted_usage)
    return users


async def bulk_create_notification_reminders(db: AsyncSession, reminder_data: list[dict]) -> None:
    """
    Bulk creates notification reminders.

    Args:
        db (AsyncSession): The database session.
        reminder_data (List[dict]): List of reminder data dicts with keys: user_id, type, threshold, expires_at,
            and optionally for_chat
    """
    if not reminder_data:
        return

    reminders = []
    for data in reminder_data:
        reminder = NotificationReminder(
            type=data["type"],
            expires_at=data["expires_at"],
            user_id=data["user_id"],
            threshold=data.get("threshold"),
            for_chat=data.get("for_chat", False),
        )
        reminders.append(reminder)

    db.add_all(reminders)
    await db.commit()


async def delete_user_passed_notification_reminders(
    db: AsyncSession, user_id: int, type: ReminderType, threshold: int
) -> None:
    """
    Deletes user reminders passed.

    Args:
        db (AsyncSession): The database session.
        user_id (int): The ID of the user.
        reminder_type (ReminderType): The type of reminder to delete.
        threshold (int): The threshold to delete (e.g., days left or usage percent).
    """
    conditions = [NotificationReminder.user_id == user_id, NotificationReminder.type == type]

    if type == ReminderType.data_usage:
        conditions.append(NotificationReminder.threshold > threshold)
    if type == ReminderType.expiration_date:
        conditions.append(NotificationReminder.threshold < threshold)

    stmt = delete(NotificationReminder).where(and_(*conditions))
    await db.execute(stmt)
