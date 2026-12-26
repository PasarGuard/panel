import asyncio
from datetime import UTC, datetime
from operator import itemgetter

from sqlalchemy import and_, bindparam, case, delete, func, literal_column, or_, select, update
from sqlalchemy.exc import DBAPIError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, with_expression
from sqlalchemy.sql.functions import coalesce

from app.db.base import begin_immediate_if_sqlite
from app.db.compiles_types import DateDiff
from app.db.models import (
    DataLimitResetStrategy,
    Node,
    NodeEnrollment,
    NodeOutboundUsage,
    NodeStat,
    NodeStatus,
    NodeUsage,
    NodeUsageResetLogs,
    NodeUserUsage,
)
from app.db.retry import DEADLOCK_MAX_RETRIES, is_retriable_db_error
from app.models.node import (
    NodeCreate,
    NodeListQuery,
    NodeModify,
    NodeSimpleListQuery,
    NodeSimpleSortField,
    NodeSimpleSortOption,
    UsageTable,
)
from app.models.stats import (
    NodeOutboundUsageStat,
    NodeOutboundUsageStatsList,
    NodeStats,
    NodeStatsList,
    NodeUsageStat,
    NodeUsageStatsList,
    Period,
)

from .general import (
    MYSQL_FORMATS,
    SQLITE_FORMATS,
    _build_trunc_expression,
    _get_next_period_boundary,
    attach_timezone_to_period_start,
    fetch_simple_list,
    reorder_rows,
    to_utc_for_filter,
)


def _build_node_simple_sort_clause(sort_option: NodeSimpleSortOption):
    field_map = {
        NodeSimpleSortField.id: Node.id,
        NodeSimpleSortField.node_name: Node.name,
    }
    column = field_map[sort_option.field]
    return column.desc() if sort_option.value.startswith("-") else column.asc()


def _node_reset_traffic_subquery(column):
    return (
        select(func.coalesce(func.sum(column), 0))
        .where(NodeUsageResetLogs.node_id == Node.id)
        .correlate(Node)
        .scalar_subquery()
    )


async def load_node_attrs(node: Node, *, load_usage_logs: bool = True):
    if not load_usage_logs:
        return
    try:
        await node.awaitable_attrs.usage_logs
    except AttributeError:
        pass


async def get_node(db: AsyncSession, name: str, *, load_usage_logs: bool = True) -> Node | None:
    """
    Retrieves a node by its name.

    Args:
        db (AsyncSession): The database session.
        name (str): The name of the node to retrieve.

    Returns:
        Optional[Node]: The Node object if found, None otherwise.
    """
    node = (await db.execute(select(Node).where(Node.name == name))).unique().scalar_one_or_none()
    if node:
        await load_node_attrs(node, load_usage_logs=load_usage_logs)
    return node


async def get_node_by_id(db: AsyncSession, node_id: int, *, load_usage_logs: bool = True) -> Node | None:
    """
    Retrieves a node by its ID.

    Args:
        db (AsyncSession): The database session.
        node_id (int): The ID of the node to retrieve.

    Returns:
        Optional[Node]: The Node object if found, None otherwise.
    """
    node = (await db.execute(select(Node).where(Node.id == node_id))).unique().scalar_one_or_none()
    if node:
        await load_node_attrs(node, load_usage_logs=load_usage_logs)
    return node


async def get_nodes(
    db: AsyncSession,
    query: NodeListQuery,
    *,
    load_usage_logs: bool = True,
    load_lifetime_usage: bool = False,
) -> tuple[list[Node], int]:
    """
    Retrieves nodes based on optional status, enabled, id, and search filters.

    Args:
        db (AsyncSession): The database session.
        query: Structured node list query.
        load_usage_logs: Whether to materialize reset-history rows.
        load_lifetime_usage: Whether to calculate lifetime usage with aggregates.

    Returns:
        tuple: A tuple containing:
            - list[Node]: A list of Node objects matching the criteria.
            - int: The total count of nodes matching the filters (before offset/limit).
    """
    params = query
    stmt = select(Node)

    if params.status:
        if isinstance(params.status, list):
            stmt = stmt.where(Node.status.in_(params.status))
        else:
            stmt = stmt.where(Node.status == params.status)

    if params.enabled:
        stmt = stmt.where(Node.status.not_in([NodeStatus.disabled, NodeStatus.limited]))

    if params.core_id:
        if params.core_id == 1:
            stmt = stmt.where(or_(Node.core_config_id == params.core_id, Node.core_config_id.is_(None)))
        else:
            stmt = stmt.where(Node.core_config_id == params.core_id)

    if params.ids:
        stmt = stmt.where(Node.id.in_(params.ids))

    if params.search:
        search_value = params.search.strip()
        if search_value:
            like_expression = f"%{search_value}%"
            stmt = stmt.where(
                or_(
                    Node.name.ilike(like_expression),
                    Node.address.ilike(like_expression),
                    Node.api_key.ilike(like_expression),
                )
            )

    # Get count before applying offset/limit
    count_query = select(func.count()).select_from(stmt.subquery())
    count = (await db.execute(count_query)).scalar_one()

    # Apply the user-defined order before pagination so every page is stable.
    stmt = stmt.order_by(Node.sort_order.asc(), Node.id.asc())

    # Apply pagination
    if params.offset:
        stmt = stmt.offset(params.offset)
    if params.limit:
        stmt = stmt.limit(params.limit)

    # Load either full reset history or only the aggregate fields needed by list responses.
    if load_usage_logs:
        stmt = stmt.options(selectinload(Node.usage_logs))
    if load_lifetime_usage:
        stmt = stmt.options(
            with_expression(Node._reseted_uplink_query, _node_reset_traffic_subquery(NodeUsageResetLogs.uplink)),
            with_expression(
                Node._reseted_downlink_query,
                _node_reset_traffic_subquery(NodeUsageResetLogs.downlink),
            ),
        )

    db_nodes = (await db.execute(stmt)).unique().scalars().all()

    return db_nodes, count


async def get_nodes_simple(
    db: AsyncSession,
    query: NodeSimpleListQuery,
) -> tuple[list[tuple[int, str]], int]:
    """
    Retrieves lightweight node data with only id and name.

    Args:
        db: Database session.
        query: Structured lightweight node query.

    Returns:
        Tuple of (list of (id, name) tuples, total_count).
    """
    stmt = select(Node.id, Node.name, Node.status, Node.core_config_id)

    if query.ids:
        stmt = stmt.where(Node.id.in_(query.ids))
    if query.search:
        search_value = query.search.strip()
        if search_value:
            stmt = stmt.where(Node.name.ilike(f"%{search_value}%"))

    if query.sort:
        stmt = stmt.order_by(*[_build_node_simple_sort_clause(sort_option) for sort_option in query.sort])
    else:
        stmt = stmt.order_by(Node.sort_order.asc(), Node.id.asc())

    return await fetch_simple_list(
        db,
        stmt,
        all_rows=query.all,
        offset=query.offset or None,
        limit=query.limit or None,
    )


async def get_limited_nodes(db: AsyncSession) -> list[Node]:
    """
    Retrieves nodes that have exceeded their data limit and are in
    error/connected/connecting status.

    Args:
        db (AsyncSession): The database session.

    Returns:
        list[Node]: Nodes that should be limited
    """
    query = select(Node).where(
        and_(
            Node.status.in_([NodeStatus.error, NodeStatus.connected, NodeStatus.connecting]),
            Node.is_limited,
        )
    )
    nodes = (await db.execute(query)).unique().scalars().all()
    return nodes


def _exclude_partial_first_bucket(stmt, trunc_expr, start: datetime, period: Period, dialect: str):
    """Add a HAVING clause that drops the partial first bucket of a timezone-aware range."""
    # Only needed if start has timezone (which means we did timezone-aware grouping)
    if not start.tzinfo:
        return stmt

    # Get the first COMPLETE bucket boundary
    # Example: if start is 14:02:37, first_complete_bucket is 15:00:00
    first_complete_bucket = _get_next_period_boundary(start, period)

    # Convert to naive for comparison (represents wall-clock time in target timezone)
    boundary_value = first_complete_bucket.replace(tzinfo=None)

    # Add HAVING clause with appropriate comparison based on dialect
    if dialect == "postgresql":
        # PostgreSQL: trunc_expr returns timestamp, compare to timestamp
        return stmt.having(trunc_expr >= boundary_value)
    if dialect in ("mysql", "sqlite"):
        # MySQL/SQLite: Use the alias 'period_start' in HAVING
        # The column is already formatted as a string in the SELECT list
        format_str = MYSQL_FORMATS[period] if dialect == "mysql" else SQLITE_FORMATS[period]
        boundary_str = boundary_value.strftime(format_str.replace("%i", "%M"))
        return stmt.having(literal_column("period_start") >= boundary_str)
    return stmt


async def get_nodes_usage(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    period: Period,
    node_id: int | None = None,
    group_by_node: bool = False,
) -> NodeUsageStatsList:
    """
    Retrieves usage data for all nodes within a specified time range.
    Groups data by periods in the timezone of the start/end parameters.

    Only includes COMPLETE period buckets. If start is not aligned to a period
    boundary (e.g., 14:02:37 for hourly grouping), the partial first bucket
    is excluded (14:00-15:00 would be excluded, 15:00-16:00 would be first bucket).

    Args:
        db (AsyncSession): The database session.
        start (datetime): The start time of the usage period (timezone-aware).
        end (datetime): The end time of the usage period (timezone-aware).
        period (Period): The time period for grouping (minute, hour, day, month).
        node_id (Optional[int]): Filter by specific node ID.
        group_by_node (bool): Whether to group results by node.

    Returns:
        NodeUsageStatsList: A NodeUsageStatsList contain list of NodeUsageResponse objects containing usage data.
    """
    # Get database dialect for later use
    dialect = db.bind.dialect.name

    # Build truncation expression with timezone support
    trunc_expr = _build_trunc_expression(db, period, NodeUsage.created_at, start)

    # Filter using UTC timestamps (DB stores naive UTC)
    start_utc = to_utc_for_filter(start)
    end_utc = to_utc_for_filter(end)
    conditions = [NodeUsage.created_at >= start_utc, NodeUsage.created_at < end_utc]

    if node_id is not None:
        conditions.append(NodeUsage.node_id == node_id)
    else:
        node_id = -1  # Default value for node_id when not specified

    if group_by_node:
        stmt = (
            select(
                trunc_expr.label("period_start"),
                func.coalesce(NodeUsage.node_id, 0).label("node_id"),
                func.sum(NodeUsage.downlink).label("downlink"),
                func.sum(NodeUsage.uplink).label("uplink"),
            )
            .where(and_(*conditions))
            .group_by(trunc_expr, NodeUsage.node_id)
            .order_by(trunc_expr, NodeUsage.node_id)
        )
    else:
        stmt = (
            select(
                trunc_expr.label("period_start"),
                func.sum(NodeUsage.downlink).label("downlink"),
                func.sum(NodeUsage.uplink).label("uplink"),
            )
            .where(and_(*conditions))
            .group_by(trunc_expr)
            .order_by(trunc_expr)
        )

    stmt = _exclude_partial_first_bucket(stmt, trunc_expr, start, period, dialect)

    result = await db.execute(stmt)

    stats = {}
    for row in result.mappings():
        row_dict = dict(row)
        node_id_val = row_dict.pop("node_id", node_id)

        # Attach timezone info to period_start
        attach_timezone_to_period_start(row_dict, start.tzinfo, dialect)

        if node_id_val not in stats:
            stats[node_id_val] = []
        stats[node_id_val].append(NodeUsageStat(**row_dict))

    return NodeUsageStatsList(period=period, start=start, end=end, stats=stats)


async def get_nodes_outbound_usage(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    period: Period,
    node_id: int | None = None,
    group_by_node: bool = False,
) -> NodeOutboundUsageStatsList:
    """Usage per outbound tag, summed over all nodes or one (or kept per node), in complete period buckets."""
    dialect = db.bind.dialect.name
    trunc_expr = _build_trunc_expression(db, period, NodeOutboundUsage.created_at, start)

    conditions = [
        NodeOutboundUsage.created_at >= to_utc_for_filter(start),
        NodeOutboundUsage.created_at < to_utc_for_filter(end),
    ]
    if node_id is not None:
        conditions.append(NodeOutboundUsage.node_id == node_id)

    group_columns = [trunc_expr, NodeOutboundUsage.outbound_tag]
    if group_by_node:
        group_columns.append(NodeOutboundUsage.node_id)

    stmt = (
        select(
            trunc_expr.label("period_start"),
            NodeOutboundUsage.outbound_tag,
            *([NodeOutboundUsage.node_id] if group_by_node else []),
            func.sum(NodeOutboundUsage.downlink).label("downlink"),
            func.sum(NodeOutboundUsage.uplink).label("uplink"),
        )
        .where(and_(*conditions))
        .group_by(*group_columns)
        .order_by(*group_columns)
    )
    stmt = _exclude_partial_first_bucket(stmt, trunc_expr, start, period, dialect)

    stats: dict[str, list[NodeOutboundUsageStat]] = {}
    for row in (await db.execute(stmt)).mappings():
        row_dict = dict(row)
        tag = row_dict.pop("outbound_tag")
        attach_timezone_to_period_start(row_dict, start.tzinfo, dialect)
        stats.setdefault(tag, []).append(NodeOutboundUsageStat(**row_dict))

    return NodeOutboundUsageStatsList(period=period, start=start, end=end, stats=stats)


async def get_node_stats(
    db: AsyncSession, node_id: int, start: datetime, end: datetime, period: Period
) -> NodeStatsList:
    # Build truncation expression with timezone support
    trunc_expr = _build_trunc_expression(db, period, NodeStat.created_at, start)

    # Filter using UTC timestamps (DB stores naive UTC)
    start_utc = to_utc_for_filter(start)
    end_utc = to_utc_for_filter(end)
    conditions = [
        NodeStat.created_at >= start_utc,
        NodeStat.created_at < end_utc,
        NodeStat.node_id == node_id,
    ]

    dialect = db.bind.dialect.name
    stmt = (
        select(
            trunc_expr.label("period_start"),
            func.avg(NodeStat.mem_used / NodeStat.mem_total * 100).label("mem_usage_percentage"),
            func.avg(NodeStat.cpu_usage).label("cpu_usage_percentage"),  # CPU usage is already in percentage
            func.avg(NodeStat.incoming_bandwidth_speed).label("incoming_bandwidth_speed"),
            func.avg(NodeStat.outgoing_bandwidth_speed).label("outgoing_bandwidth_speed"),
        )
        .where(and_(*conditions))
        .group_by(trunc_expr)
        .order_by(trunc_expr)
    )

    stmt = _exclude_partial_first_bucket(stmt, trunc_expr, start, period, dialect)

    result = await db.execute(stmt)

    # Convert period_start to target timezone if specified
    stats = []
    for row in result.mappings():
        row_dict = dict(row)
        # Attach timezone info to period_start
        attach_timezone_to_period_start(row_dict, start.tzinfo, dialect)

        stats.append(NodeStats(**row_dict))

    return NodeStatsList(period=period, start=start, end=end, stats=stats)


async def create_node(db: AsyncSession, node: NodeCreate, *, enrollment: NodeEnrollment | None = None) -> Node:
    """
    Creates a new node in the database.

    Args:
        db (AsyncSession): The database session.
        node (NodeCreate): The node creation model containing node details.

    Returns:
        Node: The newly created Node object.
    """
    # Completion has already locked the pending row. Restarting a SQLite
    # transaction here would discard the invitation claim.
    if enrollment is None:
        await begin_immediate_if_sqlite(db)
    next_sort_order = (await db.execute(select(coalesce(func.max(Node.sort_order), -1) + 1))).scalar_one()
    db_node = Node(**node.model_dump(), sort_order=next_sort_order)

    db.add(db_node)
    if enrollment is not None:
        db_node.verify_maintenance = bool(node.api_port)
        await db.flush()
        enrollment.node_id = db_node.id
        enrollment.reservation = None
    await db.commit()
    await db.refresh(db_node)
    await load_node_attrs(db_node)
    return db_node


async def reorder_nodes(db: AsyncSession, ordered_ids: list[int]) -> bool:
    """Reorder a page-sized subset while preserving every other node's position."""
    return await reorder_rows(db, Node, ordered_ids)


async def remove_node(db: AsyncSession, db_node: Node) -> None:
    """
    Removes a node and all related records quickly using bulk deletes.

    Args:
        db (AsyncSession): The database session.
        db_node (Node): The Node object to be removed.
    """
    node_id = db_node.id

    # Remove dependent rows explicitly to avoid ORM cascading overhead on large tables.
    await db.execute(delete(NodeUserUsage).where(NodeUserUsage.node_id == node_id))
    await db.execute(delete(NodeUsage).where(NodeUsage.node_id == node_id))
    await db.execute(delete(NodeOutboundUsage).where(NodeOutboundUsage.node_id == node_id))
    await db.execute(delete(NodeUsageResetLogs).where(NodeUsageResetLogs.node_id == node_id))
    await db.execute(delete(NodeStat).where(NodeStat.node_id == node_id))
    await db.execute(delete(NodeEnrollment).where(NodeEnrollment.node_id == node_id))
    await db.execute(delete(Node).where(Node.id == node_id))

    await db.commit()


async def modify_node(db: AsyncSession, db_node: Node, modify: NodeModify) -> Node:
    """
    modify an existing node with new information.

    Args:
        db (AsyncSession): The database session.
        dbnode (Node): The Node object to be updated.
        modify (NodeModify): The modification model containing updated node details.

    Returns:
        Node: The modified Node object.
    """

    node_data = modify.model_dump(exclude_none=True, exclude_unset=True)
    if "certificate_sha256" in modify.model_fields_set:
        node_data["certificate_sha256"] = modify.certificate_sha256
    if "proxy_url" in modify.model_fields_set and modify.proxy_url is None:
        node_data["proxy_url"] = None

    # Validate the effective configuration, retaining the legacy null-PEM no-op.
    NodeModify(
        server_ca=node_data.get("server_ca", db_node.server_ca),
        certificate_sha256=node_data.get("certificate_sha256", db_node.certificate_sha256),
    )

    for key, value in node_data.items():
        setattr(db_node, key, value)

    db_node.xray_version = None
    db_node.message = None
    db_node.node_version = None

    # Disabling a node wins over its data limit, or it would come back on its own when the usage is reset.
    if db_node.status != NodeStatus.disabled:
        db_node.status = NodeStatus.limited if db_node.is_limited else NodeStatus.connecting

    await db.commit()
    await db.refresh(db_node)
    await load_node_attrs(db_node)
    return db_node


async def update_node_status(
    db: AsyncSession,
    db_node: Node,
    status: NodeStatus,
    message: str = "",
    xray_version: str = "",
    node_version: str = "",
    expected_status: NodeStatus | None = None,
) -> Node | None:
    """
    Updates the status of a node.

    Args:
        db (AsyncSession): The database session.
        dbnode (Node): The Node object to be updated.
        status (app.db.models.NodeStatus): The new status of the node.
        message (str, optional): A message associated with the status update.
        version (str, optional): The version of the node software.

    Returns:
        Node: The updated node, or None if a guarded transition was superseded.
    """
    stmt = (
        update(Node)
        .where(Node.id == db_node.id, Node.status.not_in((NodeStatus.disabled, NodeStatus.limited)))
        .values(
            status=status,
            message=message,
            xray_version=xray_version,
            node_version=node_version,
            last_status_change=datetime.now(UTC),
        )
    )
    if status == NodeStatus.connected:
        stmt = stmt.values(verify_maintenance=False)
    if expected_status is not None:
        stmt = stmt.where(Node.status == expected_status)
    result = await db.execute(stmt)
    await db.commit()
    if expected_status is not None and result.rowcount == 0:
        return None

    try:
        # Prefer refreshing the existing instance to keep relationships loaded
        await db.refresh(db_node)
    except InvalidRequestError:
        # If the instance was detached (e.g., used across sessions), re-fetch it
        db_node = (await db.execute(select(Node).where(Node.id == db_node.id))).scalar_one()

    return db_node


def _table_model(table: UsageTable):
    if table == UsageTable.node_user_usages:
        return NodeUserUsage
    if table == UsageTable.node_usages:
        return NodeUsage
    if table == UsageTable.node_outbound_usages:
        return NodeOutboundUsage
    raise ValueError("Invalid table enum")


def _same_timestamp(actual: datetime | None, expected: datetime | None) -> bool:
    if actual is None or expected is None:
        return actual is expected
    if actual.tzinfo is not None:
        actual = actual.astimezone(UTC).replace(tzinfo=None)
    if expected.tzinfo is not None:
        expected = expected.astimezone(UTC).replace(tzinfo=None)
    return actual == expected


def _same_row(row, seen) -> bool:
    return (
        seen is not None
        and (row.status, row.message) == (seen.status, seen.message)
        and _same_timestamp(row.last_status_change, seen.last_status_change)
    )


async def bulk_update_node_status(
    db: AsyncSession,
    updates: list[dict],
) -> dict[int, NodeStatus]:
    """
    Update multiple node statuses in a single query using bindparam.

    Locks the target rows in ascending node_id order on every attempt, skips any row
    that became disabled/limited or changed since this call began, and returns
    the status each updated row had before.

    Args:
        db (AsyncSession): The database session.
        updates (list[dict]): List of updates with keys: node_id, status, message,
            xray_version, node_version.

    Returns:
        dict[int, NodeStatus]: Replaced status by node ID, only for rows that were actually updated.
    """
    if not updates:
        return {}

    stmt = (
        update(Node)
        .where(
            Node.id == bindparam("node_id"),
            Node.status != NodeStatus.disabled,
            Node.status != NodeStatus.limited,
        )
        .values(
            status=bindparam("status"),
            verify_maintenance=case((bindparam("connected"), False), else_=Node.verify_maintenance),
            message=bindparam("message"),
            xray_version=bindparam("xray_version"),
            node_version=bindparam("node_version"),
            last_status_change=bindparam("now"),
        )
    )

    # Workers updating the same nodes must lock the rows in the same order, or the database ends one of them
    # as a deadlock.
    ordered_updates = sorted(updates, key=itemgetter("node_id"))
    node_ids = [upd["node_id"] for upd in ordered_updates]

    lock_stmt = (
        select(
            Node.id,
            Node.status,
            Node.last_status_change,
            Node.message,
        )
        .where(Node.id.in_(node_ids))
        .order_by(Node.id)
        .with_for_update(key_share=True)
    )

    # What the rows held when the caller had its results: a write that lands while this one waits or retries is newer.
    snapshot = select(Node.id, Node.status, Node.last_status_change, Node.message).where(Node.id.in_(node_ids))
    seen = None

    for attempt in range(1, DEADLOCK_MAX_RETRIES + 1):
        try:
            if seen is None:
                seen = {row.id: row for row in (await db.execute(snapshot)).all()}
                await db.rollback()
            await begin_immediate_if_sqlite(db)
            locked_rows = (await db.execute(lock_stmt)).all()
            rows_by_id = {row.id: row for row in locked_rows}

            now = datetime.now(UTC)
            matched_updates = [
                {
                    "node_id": upd["node_id"],
                    "status": upd["status"],
                    "connected": upd["status"] == NodeStatus.connected,
                    "message": upd["message"],
                    "xray_version": upd["xray_version"],
                    "node_version": upd["node_version"],
                    "now": now,
                }
                for upd in ordered_updates
                if (row := rows_by_id.get(upd["node_id"])) is not None
                and row.status not in (NodeStatus.disabled, NodeStatus.limited)
                and _same_row(row, seen.get(row.id))
            ]

            if matched_updates:
                # Execute using connection-level execute (bypasses ORM, allows bindparam with WHERE)
                conn = await db.connection()
                await conn.execute(stmt, matched_updates)
            await db.commit()
            return {upd["node_id"]: rows_by_id[upd["node_id"]].status for upd in matched_updates}
        except DBAPIError as err:
            await db.rollback()
            if attempt == DEADLOCK_MAX_RETRIES or not is_retriable_db_error(err):
                raise
            await asyncio.sleep(0.1 * attempt)

    return {}


async def clear_usage_data(
    db: AsyncSession, table: UsageTable, start: datetime | None = None, end: datetime | None = None
):
    filters = []
    if start:
        filters.append(_table_model(table).created_at >= start.replace(tzinfo=UTC))
    if end:
        filters.append(_table_model(table).created_at < end.replace(tzinfo=UTC))

    stmt = delete(_table_model(table))
    if filters:
        stmt = stmt.where(and_(*filters))

    await db.execute(stmt)
    await db.commit()


async def get_nodes_to_reset_usage(db: AsyncSession) -> list[Node]:
    """
    Retrieves nodes whose usage needs to be reset based on their reset strategy and reset_time.
    For reset_time == -1: Uses interval-based calculation (days since last reset)
    For reset_time >= 0: Uses absolute time calculation based on strategy
    """
    last_reset_subq = (
        select(
            NodeUsageResetLogs.node_id,
            func.max(NodeUsageResetLogs.created_at).label("last_reset_at"),
        )
        .group_by(NodeUsageResetLogs.node_id)
        .subquery()
    )

    last_reset_time = coalesce(last_reset_subq.c.last_reset_at, Node.created_at)

    # For reset_time == -1: interval-based reset (similar to users)
    reset_strategy_to_days = {
        DataLimitResetStrategy.day: 1,
        DataLimitResetStrategy.week: 7,
        DataLimitResetStrategy.month: 30,
        DataLimitResetStrategy.year: 365,
    }

    num_days_to_reset_case = case(
        *((Node.data_limit_reset_strategy == strategy, days) for strategy, days in reset_strategy_to_days.items()),
        else_=None,
    )

    # For reset_time >= 0: time-based reset
    # This will be evaluated in Python after fetching candidates
    # because the calculation is complex (encoded time values)

    stmt = (
        select(Node, last_reset_time.label("last_reset_at"))
        .outerjoin(last_reset_subq, Node.id == last_reset_subq.c.node_id)
        .where(
            Node.status.in_([NodeStatus.connected, NodeStatus.limited, NodeStatus.error, NodeStatus.connecting]),
            Node.data_limit_reset_strategy != DataLimitResetStrategy.no_reset,
            # For interval-based (-1), check if enough days have passed
            # For time-based (>=0), we'll filter in Python
            case(
                (Node.reset_time == -1, DateDiff(func.now(), last_reset_time) >= num_days_to_reset_case),
                else_=True,  # For time-based, fetch all candidates and filter in Python
            ),
        )
    )

    nodes = (await db.execute(stmt)).unique().all()

    # For nodes with reset_time >= 0, filter based on absolute time

    filtered_nodes = []
    for node, last_reset in nodes:
        if node.reset_time == -1:
            # Already filtered by SQL query
            filtered_nodes.append(node)
        else:
            # Time-based reset: check if current time matches the schedule
            now = datetime.now(UTC)

            should_reset = False

            if node.data_limit_reset_strategy == DataLimitResetStrategy.day:
                # reset_time is seconds of day (0-86400)
                current_seconds = now.hour * 3600 + now.minute * 60 + now.second
                last_reset_seconds = last_reset.hour * 3600 + last_reset.minute * 60 + last_reset.second

                # Reset if we've passed the reset_time today and last reset was before today's reset time
                if current_seconds >= node.reset_time and (
                    now.date() > last_reset.date() or last_reset_seconds < node.reset_time
                ):
                    should_reset = True

            elif node.data_limit_reset_strategy == DataLimitResetStrategy.week:
                # reset_time is day_of_week * 86400 + seconds (0-604800)
                target_day = node.reset_time // 86400
                target_seconds = node.reset_time % 86400

                current_day = now.weekday()
                current_seconds = now.hour * 3600 + now.minute * 60 + now.second
                current_week_seconds = current_day * 86400 + current_seconds

                last_reset_day = last_reset.weekday()
                last_reset_seconds = last_reset.hour * 3600 + last_reset.minute * 60 + last_reset.second
                last_reset_week_seconds = last_reset_day * 86400 + last_reset_seconds

                # Check if enough time has passed (at least 7 days) and we're past the target time
                days_diff = (now.date() - last_reset.date()).days
                if (
                    days_diff >= 7
                    and current_week_seconds >= node.reset_time
                    and (last_reset_week_seconds < node.reset_time or days_diff > 7)
                ):
                    should_reset = True

            elif node.data_limit_reset_strategy == DataLimitResetStrategy.month:
                # reset_time is day_of_month * 86400 + seconds
                target_day = min(node.reset_time // 86400, 28)  # Max day 28 to handle all months
                target_seconds = node.reset_time % 86400

                current_day = now.day
                current_seconds = now.hour * 3600 + now.minute * 60 + now.second

                # Check if we're past the target day and time in current month
                # and last reset was before this month's target time
                if (current_day > target_day or (current_day == target_day and current_seconds >= target_seconds)) and (
                    now.year > last_reset.year
                    or now.month > last_reset.month
                    or (
                        now.month == last_reset.month
                        and (
                            last_reset.day < target_day
                            or (
                                last_reset.day == target_day
                                and last_reset.hour * 3600 + last_reset.minute * 60 + last_reset.second < target_seconds
                            )
                        )
                    )
                ):
                    should_reset = True

            elif node.data_limit_reset_strategy == DataLimitResetStrategy.year:
                # reset_time is day_of_year * 86400 + seconds
                target_day_of_year = node.reset_time // 86400
                target_seconds = node.reset_time % 86400

                current_day_of_year = now.timetuple().tm_yday
                current_seconds = now.hour * 3600 + now.minute * 60 + now.second

                last_reset_day_of_year = last_reset.timetuple().tm_yday

                # Check if we're past the target day in current year
                # and last reset was before this year's target time
                if (
                    current_day_of_year > target_day_of_year
                    or (current_day_of_year == target_day_of_year and current_seconds >= target_seconds)
                ) and (
                    now.year > last_reset.year
                    or (now.year == last_reset.year and last_reset_day_of_year < target_day_of_year)
                ):
                    should_reset = True

            if should_reset:
                filtered_nodes.append(node)

    return filtered_nodes


async def reset_node_usage(db: AsyncSession, db_node: Node) -> Node:
    """
    Resets the usage data for a node and logs the reset.

    Args:
        db (AsyncSession): Database session.
        db_node (Node): The node object whose usage is to be reset.

    Returns:
        Node: The updated node object.
    """
    # Create usage log entry with current uplink and downlink
    usage_log = NodeUsageResetLogs(
        node_id=db_node.id,
        uplink=db_node.uplink,
        downlink=db_node.downlink,
    )
    db.add(usage_log)

    # Reset node usage to zero
    db_node.uplink = 0
    db_node.downlink = 0

    if db_node.status == NodeStatus.limited:
        db_node.status = NodeStatus.connecting

    await db.commit()
    await db.refresh(db_node)
    await load_node_attrs(db_node)
    return db_node


async def bulk_reset_node_usage(db: AsyncSession, nodes: list[Node]) -> list[Node]:
    """
    Resets the usage data for a list of nodes and logs the resets.

    Args:
        db (AsyncSession): Database session.
        nodes (list[Node]): The list of node objects whose usage is to be reset.

    Returns:
        list[Node]: The updated list of node objects.
    """
    for db_node in nodes:
        # Create usage log entry
        usage_log = NodeUsageResetLogs(
            node_id=db_node.id,
            uplink=db_node.uplink,
            downlink=db_node.downlink,
        )
        db.add(usage_log)

        # Reset usage to zero
        db_node.uplink = 0
        db_node.downlink = 0

        # Update status if was limited
        if db_node.status == NodeStatus.limited:
            db_node.status = NodeStatus.connecting

    await db.commit()

    # Refresh both existing history and new log timestamps from the database so
    # notification consumers can compare timestamps consistently (including SQLite).
    node_ids = [node.id for node in nodes]
    refreshed = (
        (
            await db.execute(
                select(Node)
                .options(selectinload(Node.usage_logs))
                .where(Node.id.in_(node_ids))
                .execution_options(populate_existing=True)
            )
        )
        .unique()
        .scalars()
        .all()
    )
    # Preserve input order
    refreshed_by_id = {n.id: n for n in refreshed}
    return [refreshed_by_id[nid] for nid in node_ids if nid in refreshed_by_id]


async def remove_nodes(db: AsyncSession, node_ids: list[int]) -> None:
    """
    Removes multiple nodes from the database by ID.

    Args:
        db (AsyncSession): Database session.
        node_ids (list[int]): List of node IDs to remove.
    """
    if not node_ids:
        return

    await db.execute(delete(NodeUserUsage).where(NodeUserUsage.node_id.in_(node_ids)))
    await db.execute(delete(NodeUsage).where(NodeUsage.node_id.in_(node_ids)))
    await db.execute(delete(NodeOutboundUsage).where(NodeOutboundUsage.node_id.in_(node_ids)))
    await db.execute(delete(NodeUsageResetLogs).where(NodeUsageResetLogs.node_id.in_(node_ids)))
    await db.execute(delete(NodeStat).where(NodeStat.node_id.in_(node_ids)))
    await db.execute(delete(NodeEnrollment).where(NodeEnrollment.node_id.in_(node_ids)))
    await db.execute(delete(Node).where(Node.id.in_(node_ids)))
    await db.commit()
