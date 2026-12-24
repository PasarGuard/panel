import asyncio
import json
import random
import time
from collections import defaultdict
from datetime import UTC, datetime as dt, timedelta as td
from operator import attrgetter

from PasarGuardNodeBridge import NodeAPIError, PasarGuardNode
from PasarGuardNodeBridge.common.service_pb2 import StatType
from sqlalchemy import BigInteger, DateTime, and_, any_, bindparam, case, func, insert, or_, select, text, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import ARRAY, insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DatabaseError, DataError, IntegrityError, OperationalError
from sqlalchemy.orm import aliased
from sqlalchemy.sql.expression import Insert

from app import on_shutdown, scheduler
from app.db import GetDB
from app.db.base import engine
from app.db.models import Admin, Node, NodeOutboundUsage, NodeUsage, NodeUserUsage, System, User
from app.node import node_manager
from app.operation.admin_sync import enforce_admin_limits_now
from app.settings import general_settings
from app.utils.logger import get_logger
from app.utils.performance import phase, record_phase, skipped_usage_jobs
from config import job_settings, runtime_settings, usage_settings

logger = get_logger("record-usages")

# Hard-limit concurrency: Prevent DB lock storms
# Start with 2-4, adjust based on DB performance
JOB_SEM = asyncio.Semaphore(3)  # Max 3 concurrent DB write operations
API_SEM = asyncio.Semaphore(10)  # Max 10 concurrent node stats RPCs
USAGE_COEFFICIENT_TTL_S = 60.0
NODE_USER_USAGE_BATCH_SIZE_BY_DIALECT = {
    "mysql": 1_000,
    "sqlite": 400,
}
USER_TRAFFIC_UPDATE_BATCH_SIZE_BY_DIALECT = {
    "mysql": 500,
    "sqlite": 400,
}
USER_ADMIN_LOOKUP_BATCH_SIZE = 1_000
MYSQL_JSON_BATCH_SIZE = 2_000
OUTBOUND_TAG_MAX_LENGTH = 256
_pending_user_usage_history: defaultdict[tuple[dt, int, int], int] = defaultdict(int)
_user_usage_history_lock = asyncio.Lock()
_user_usage_history_last_flush: float | None = None
# Failed flushes keep at most this many older 10-minute buckets (one hour) next to the current one
USER_USAGE_HISTORY_MAX_PENDING_BUCKETS = 6
# Dialects whose node user history is coalesced in memory; SQLite still writes every cycle
BUFFERED_USER_USAGE_HISTORY_DIALECTS = ("postgresql", "mysql")
ONLINE_AT_WRITE_INTERVAL = td(minutes=1)
DEADLOCK_MAX_RETRIES = 5

# Prevent overlapping usage jobs from stacking writes (and deadlocks) when
# node stats calls take longer than the scheduler interval.
_user_usage_running = False
_node_usage_running = False
_usage_coefficient_cache: dict[int, tuple[float, float]] = {}


def _monotonic_now() -> float:
    """Return the process clock used to schedule history flushes."""
    return time.monotonic()


def _chunked(items: list, size: int):
    for index in range(0, len(items), size):
        yield items[index : index + size]


async def get_dialect() -> str:
    """Get the database dialect name. Cached after first call since the dialect never changes."""
    if _dialect_cache:
        return _dialect_cache[0]
    async with GetDB() as db:
        dialect = db.bind.dialect.name
    _dialect_cache.append(dialect)
    return dialect


# Simple one-element list used as a mutable cache container (set once, read many times)
_dialect_cache: list[str] = []


def build_node_user_usage_upsert(dialect: str, upsert_params: list[dict]):
    """
    Build UPSERT statement for NodeUserUsage based on database dialect.

    Args:
        dialect: Database dialect name ('postgresql', 'mysql', or 'sqlite')
        upsert_params: List of parameter dicts with keys: uid, node_id, created_at, value

    Returns:
        list: One SQL statement and its bound parameters.
    """
    if dialect == "postgresql":
        source = (
            func.unnest(
                bindparam("uids", type_=ARRAY(BigInteger())),
                bindparam("node_ids", type_=ARRAY(BigInteger())),
                bindparam("created_ats", type_=ARRAY(DateTime(timezone=True))),
                bindparam("traffic_values", type_=ARRAY(BigInteger())),
            )
            .table_valued("uid", "node_id", "created_at", "value")
            .render_derived(name="source")
        )

        select_stmt = (
            select(
                source.c.created_at,
                source.c.uid,
                source.c.node_id,
                func.sum(source.c.value).label("used_traffic"),
            )
            .select_from(source.join(User, User.id == source.c.uid).join(Node, Node.id == source.c.node_id))
            .group_by(source.c.created_at, source.c.uid, source.c.node_id)
        )

        stmt = pg_insert(NodeUserUsage).from_select(
            ["created_at", "user_id", "node_id", "used_traffic"],
            select_stmt,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["created_at", "user_id", "node_id"],
            set_={"used_traffic": NodeUserUsage.used_traffic + stmt.excluded.used_traffic},
        )
        return [
            (
                stmt,
                {
                    "uids": [param["uid"] for param in upsert_params],
                    "node_ids": [param["node_id"] for param in upsert_params],
                    "created_ats": [param["created_at"] for param in upsert_params],
                    "traffic_values": [param["value"] for param in upsert_params],
                },
            )
        ]

    if dialect == "mysql":
        # One statement that asyncmy sends as a multi-row VALUES list; building a UNION of
        # one SELECT per row cost more CPU than the write itself. IGNORE turns the foreign key
        # error of a user or node deleted since the stats were read into a warning and skips
        # that row, as the users and nodes join does on the other dialects.
        stmt = (
            mysql_insert(NodeUserUsage)
            .values(
                created_at=bindparam("created_at"),
                user_id=bindparam("uid"),
                node_id=bindparam("node_id"),
                used_traffic=bindparam("value"),
            )
            .prefix_with("IGNORE")
        )
        stmt = stmt.on_duplicate_key_update(used_traffic=NodeUserUsage.used_traffic + stmt.inserted.used_traffic)
        return [(stmt, upsert_params)]

    # SQLite can bind every row to the same statement. Joining both parents
    # inside the write skips users and nodes deleted during stats collection.
    source = (
        select(bindparam("created_at"), User.id, Node.id, bindparam("value"))
        .select_from(User)
        .join(Node, Node.id == bindparam("node_id"))
        .where(User.id == bindparam("uid"))
    )
    stmt = sqlite_insert(NodeUserUsage).from_select(["created_at", "user_id", "node_id", "used_traffic"], source)
    stmt = stmt.on_conflict_do_update(
        index_elements=["created_at", "user_id", "node_id"],
        set_={"used_traffic": NodeUserUsage.used_traffic + stmt.excluded.used_traffic},
    )
    # SQLite compares the bucket key as text. Match the old sqlite3 adapter
    # exactly, including the UTC offset, so a mid-bucket upgrade adds to the
    # existing row. Keep the caller's datetime keys intact for retries.
    params = [dict(row, created_at=row["created_at"].isoformat(" ")) for row in upsert_params]
    return [(stmt, params)]


def build_node_outbound_usage_upsert(dialect: str, upsert_params: list[dict]):
    """Build one executemany UPSERT that adds per-outbound deltas to their bucket rows."""
    values = {
        "node_id": bindparam("node_id"),
        "created_at": bindparam("created_at"),
        "outbound_tag": bindparam("tag"),
        "uplink": bindparam("up"),
        "downlink": bindparam("down"),
    }
    if dialect == "mysql":
        # IGNORE skips a row whose node was deleted after the existing-node check
        stmt = mysql_insert(NodeOutboundUsage).values(**values).prefix_with("IGNORE")
        stmt = stmt.on_duplicate_key_update(
            uplink=NodeOutboundUsage.uplink + stmt.inserted.uplink,
            downlink=NodeOutboundUsage.downlink + stmt.inserted.downlink,
        )
        return [(stmt, upsert_params)]

    insert_fn = pg_insert if dialect == "postgresql" else sqlite_insert
    stmt = insert_fn(NodeOutboundUsage).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["created_at", "node_id", "outbound_tag"],
        set_={
            "uplink": NodeOutboundUsage.uplink + stmt.excluded.uplink,
            "downlink": NodeOutboundUsage.downlink + stmt.excluded.downlink,
        },
    )
    return [(stmt, upsert_params)]


def _pg_users_locked_in_id_order(ids_param: str, *conditions, name: str):
    """Lock users in id order for a standalone online timestamp update.

    The UPDATE alone locks rows in plan order: with a hash join that probes `users` with a sequential scan,
    that is heap order. The usage reset and the bulk writers lock users in id order, so the two could
    deadlock. The UPDATE joins this CTE, which takes the same FOR NO KEY UPDATE locks sorted by id first.
    `ids_param` names the UPDATE's id array parameter; `= ANY(...)` lets the lock use the primary key.
    `conditions` get the CTE's `users` alias, so the lock covers the same rows as the UPDATE.
    """
    users = aliased(User, name=f"{name}_users")
    ids = bindparam(ids_param, type_=ARRAY(BigInteger()))
    return (
        select(users.id)
        .where(users.id == any_(ids), *(condition(users) for condition in conditions))
        .order_by(users.id)
        .with_for_update(of=users, key_share=True)
        .cte(name)
        .prefix_with("MATERIALIZED")
    )


def build_user_traffic_update(dialect: str, usage_params: list[dict]):
    """Build a set-based user traffic update on PostgreSQL and MySQL, an executemany one on SQLite."""
    if dialect in ("postgresql", "mysql"):
        aggregated_usage = defaultdict(int)
        for param in usage_params:
            aggregated_usage[param["uid"]] += param["value"]

        aggregated_usage = dict(sorted(aggregated_usage.items()))

    if dialect == "mysql":
        # asyncmy runs an executemany UPDATE as one round trip per row, so add the
        # deltas of the whole batch in one statement with a CASE on the primary key
        stmt = (
            update(User)
            .where(User.id.in_(list(aggregated_usage)))
            .values(used_traffic=User.used_traffic + case(aggregated_usage, value=User.id))
            .execution_options(synchronize_session=False)
        )
        return stmt, None

    if dialect == "postgresql":
        source = (
            func.unnest(
                bindparam("uids", type_=ARRAY(BigInteger())),
                bindparam("traffic_values", type_=ARRAY(BigInteger())),
            )
            .table_valued("uid", "value")
            .render_derived(name="usage_source")
        )
        # Carry the delta through the ordered lock step instead of matching
        # the same array again via ANY and then joining unnest a second time.
        users = aliased(User, name="locked_usage_users_users")
        locked = (
            select(users.id, source.c.value)
            .join(source, users.id == source.c.uid)
            .order_by(users.id)
            .with_for_update(of=users, key_share=True)
            .cte("locked_usage_users")
            .prefix_with("MATERIALIZED")
        )
        stmt = (
            update(User)
            .where(User.id == locked.c.id)
            .values(used_traffic=User.used_traffic + locked.c.value)
            .execution_options(synchronize_session=False)
        )
        return (
            stmt,
            {
                "uids": list(aggregated_usage),
                "traffic_values": list(aggregated_usage.values()),
            },
        )

    stmt = (
        update(User)
        .where(User.id == bindparam("uid"))
        .values(used_traffic=User.used_traffic + bindparam("value"))
        .execution_options(synchronize_session=False)
    )
    return stmt, usage_params


def build_online_at_updates(dialect: str, user_ids: list[int], now: dt):
    """Build throttled online timestamp updates without per-user statements."""
    if not user_ids:
        return []

    cutoff = now - ONLINE_AT_WRITE_INTERVAL

    def stale(users):
        return or_(users.online_at.is_(None), users.online_at <= cutoff)

    stale_online_at = stale(User)

    if dialect == "postgresql":
        locked = _pg_users_locked_in_id_order("online_user_ids", stale, name="locked_online_users")
        stmt = (
            update(User)
            .where(User.id == locked.c.id, stale_online_at)
            .values(online_at=now)
            .execution_options(synchronize_session=False)
        )
        return [(stmt, {"online_user_ids": user_ids})]

    batch_size = NODE_USER_USAGE_BATCH_SIZE_BY_DIALECT.get(dialect, len(user_ids))
    return [
        (
            update(User)
            .where(User.id.in_(batch), stale_online_at)
            .values(online_at=now)
            .execution_options(synchronize_session=False),
            None,
        )
        for batch in _chunked(user_ids, batch_size)
    ]


def _mysql_json_updates_available() -> bool:
    # server_version_info is populated when the first connection is checked out.
    dialect = engine.dialect
    return dialect.name == "mysql" and not dialect.is_mariadb and (dialect.server_version_info or ()) >= (8, 0, 4)


def _mysql_traffic_update(model, online_at=None):
    # Both table names are fixed. Keep the SQL shape independent of batch size.
    # Each id must appear once, since a joined UPDATE changes a matching row once.
    table = "users" if model is User else "admins"
    params = {}
    timestamp = ""
    if online_at is not None:
        timestamp = (
            ", target.online_at = CASE WHEN target.online_at IS NULL OR target.online_at <= :cutoff "
            "THEN :seen ELSE target.online_at END"
        )
        params.update(seen=online_at, cutoff=online_at - ONLINE_AT_WRITE_INTERVAL)
    stmt = text(
        f"UPDATE {table} AS target JOIN JSON_TABLE(:deltas, '$[*]' COLUMNS ("
        "uid BIGINT PATH '$[0]' ERROR ON ERROR, delta BIGINT PATH '$[1]' ERROR ON ERROR"
        ")) AS src ON target.id = src.uid SET target.used_traffic = target.used_traffic + src.delta" + timestamp
    )
    return stmt, params


def _pg_online_at_value(online_at: dt):
    stale = or_(User.online_at.is_(None), User.online_at <= online_at - ONLINE_AT_WRITE_INTERVAL)
    return case((stale, online_at), else_=User.online_at)


class _UsageWriteRolledBack(Exception):
    """The combined write failed and can be replaced by a traffic-only write."""


async def _write_traffic_with_online_at(combined, combined_params, traffic_only, traffic_params) -> bool:
    """Return whether the timestamps were written, falling back only after rollback."""
    try:
        await safe_execute(combined, combined_params, report_rollback=True)
        return True
    except _UsageWriteRolledBack:
        logger.exception("Failed to write user traffic with online timestamps; retrying traffic alone")
    await safe_execute(traffic_only, traffic_params)
    return False


async def update_users_traffic(usage_params: list[dict], *, online_at: dt | None = None) -> list[int]:
    """Add user traffic deltas, writing due online timestamps in the same statement where supported.

    Returns the ids whose online timestamp was not written when ``online_at`` is given,
    so the caller can update it separately without risking the traffic increment.
    """
    if not usage_params:
        return []

    dialect = await get_dialect()
    ordered_params = sorted(usage_params, key=lambda item: int(item["uid"]))
    async with JOB_SEM:
        if dialect == "postgresql":
            stmt, params = build_user_traffic_update(dialect, ordered_params)
            if online_at is None:
                await safe_execute(stmt, params)
                return []
            combined = stmt.values(online_at=_pg_online_at_value(online_at))
            if await _write_traffic_with_online_at(combined, params, stmt, params):
                return []
            return list(params["uids"])

        if dialect == "mysql" and _mysql_json_updates_available():
            totals = defaultdict(int)
            for row in ordered_params:
                totals[int(row["uid"])] += row["value"]
            traffic_stmt, _ = _mysql_traffic_update(User)
            if online_at is not None:
                combined_stmt, timestamp_params = _mysql_traffic_update(User, online_at)
            untouched = []
            for batch in _chunked(list(totals.items()), MYSQL_JSON_BATCH_SIZE):
                deltas = {"deltas": json.dumps(batch, separators=(",", ":"))}
                if online_at is None:
                    await safe_execute(traffic_stmt, deltas)
                elif not await _write_traffic_with_online_at(
                    combined_stmt, {**timestamp_params, **deltas}, traffic_stmt, deltas
                ):
                    untouched.extend(uid for uid, _ in batch)
            return untouched

        batch_size = USER_TRAFFIC_UPDATE_BATCH_SIZE_BY_DIALECT.get(dialect, len(ordered_params))
        for batch in _chunked(ordered_params, batch_size):
            await safe_execute(*build_user_traffic_update(dialect, batch))

    if online_at is None:
        return []
    return list(dict.fromkeys(int(row["uid"]) for row in ordered_params))


async def touch_users_online_at(user_ids: list[int], now: dt | None = None) -> None:
    if not user_ids:
        return

    now = now or dt.now(UTC)
    dialect = await get_dialect()
    user_ids = sorted(set(user_ids))
    async with JOB_SEM:
        for stmt, params in build_online_at_updates(dialect, user_ids, now):
            await safe_execute(stmt, params)


def build_node_usage_upsert(dialect: str, upsert_param: dict):
    """
    Build UPSERT statement for NodeUsage based on database dialect.

    Args:
        dialect: Database dialect name ('postgresql', 'mysql', or 'sqlite')
        upsert_param: Parameter dict with keys: node_id, created_at, up, down

    Returns:
        tuple: (statements_list, params_list) - For SQLite returns 2 statements, others return 1
    """
    if dialect == "postgresql":
        stmt = pg_insert(NodeUsage).values(
            node_id=bindparam("node_id"),
            created_at=bindparam("created_at"),
            uplink=bindparam("up"),
            downlink=bindparam("down"),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["created_at", "node_id"],
            set_={
                "uplink": NodeUsage.uplink + bindparam("up"),
                "downlink": NodeUsage.downlink + bindparam("down"),
            },
        )
        return [(stmt, [upsert_param])]

    elif dialect == "mysql":
        stmt = mysql_insert(NodeUsage).values(
            node_id=bindparam("node_id"),
            created_at=bindparam("created_at"),
            uplink=bindparam("up"),
            downlink=bindparam("down"),
        )
        stmt = stmt.on_duplicate_key_update(
            uplink=NodeUsage.uplink + stmt.inserted.uplink,
            downlink=NodeUsage.downlink + stmt.inserted.downlink,
        )
        return [(stmt, [upsert_param])]

    else:  # SQLite
        # Insert with OR IGNORE
        insert_stmt = (
            insert(NodeUsage)
            .values(
                node_id=bindparam("node_id"),
                created_at=bindparam("created_at"),
                uplink=0,
                downlink=0,
            )
            .prefix_with("OR IGNORE")
        )

        # Update with renamed bindparams to avoid conflicts
        update_stmt = (
            update(NodeUsage)
            .values(
                uplink=NodeUsage.uplink + bindparam("up"),
                downlink=NodeUsage.downlink + bindparam("down"),
            )
            .where(
                and_(
                    NodeUsage.node_id == bindparam("b_node_id"),
                    NodeUsage.created_at == bindparam("b_created_at"),
                )
            )
        )

        # Remap params for update statement
        update_param = {
            "up": upsert_param["up"],
            "down": upsert_param["down"],
            "b_node_id": upsert_param["node_id"],
            "b_created_at": upsert_param["created_at"],
        }

        return [(insert_stmt, [upsert_param]), (update_stmt, [update_param])]


def _mysql_errno(err) -> int | None:
    orig = getattr(err, "orig", err)
    args = getattr(orig, "args", None)
    if args and isinstance(args[0], int):
        return args[0]
    return None


def _is_retriable_db_error(err) -> bool:
    errno = _mysql_errno(err)
    if errno in (1213, 1205):
        return True
    orig = getattr(err, "orig", err)
    # The asyncpg and psycopg adapters expose the SQLSTATE as `sqlstate`, psycopg2 as `pgcode`
    if "40P01" in (getattr(orig, "sqlstate", None), getattr(orig, "pgcode", None)):
        return True
    message = str(err).lower()
    return "deadlock" in message or "lock wait timeout" in message or "database is locked" in message


async def safe_execute(stmt, params=None, max_retries: int = DEADLOCK_MAX_RETRIES, *, report_rollback: bool = False):
    """
    Safely execute database operations with deadlock and connection handling.
    Creates a fresh DB session for each retry attempt to release locks.

    Args:
        stmt: SQLAlchemy statement to execute
        params (list[dict], optional): Parameters for the statement
        max_retries (int, optional): Maximum number of attempts including the first
        report_rollback (bool, optional): Raise _UsageWriteRolledBack when the statement itself failed,
            so the caller can replace the write. Errors from commit are never retried in this mode.
    """
    statement = stmt

    # Get dialect once before retry loop to avoid repeated DB calls
    dialect = await get_dialect()
    if (
        dialect == "mysql"
        and isinstance(stmt, Insert)
        and (not hasattr(stmt, "_post_values_clause") or stmt._post_values_clause is None)
    ):
        # MySQL-specific IGNORE prefix - but skip if using ON DUPLICATE KEY UPDATE
        statement = stmt.prefix_with("IGNORE")

    connectable = engine
    if dialect == "mysql" and hasattr(engine, "execution_options"):
        # READ COMMITTED avoids gap/next-key locks that amplify MySQL deadlocks
        # during concurrent usage updates and upserts.
        connectable = engine.execution_options(isolation_level="READ COMMITTED")

    for attempt in range(max_retries):
        statement_error = None
        try:
            # engine.begin() ensures commit/rollback + connection return on exit
            acquiring = time.perf_counter()
            async with connectable.begin() as conn:
                record_phase("usage.connect", (time.perf_counter() - acquiring) * 1000)
                try:
                    if params is None:
                        await conn.execute(statement)
                    else:
                        await conn.execute(statement, params)
                except Exception as err:
                    statement_error = err
                    raise
            return

        except (OperationalError, DatabaseError) as err:
            # Session auto-closed by context manager, locks released
            if report_rollback and err is not statement_error:
                # The transaction context rolled back if it propagated the statement
                # error unchanged. An error from commit or cleanup may follow a write
                # that already took effect, so never replay it.
                raise

            mysql_errno = _mysql_errno(err)
            is_sqlite_locked = "database is locked" in str(err).lower()

            if attempt < max_retries - 1 and _is_retriable_db_error(err):
                if is_sqlite_locked and attempt > 0:
                    # When SQLite is overloaded, extra retries become a self-DDOS
                    logger.warning("SQLite lock persisted after retry; dropping operation to prevent retry storm")
                    raise

                # Exponential backoff with jitter. Lock-wait timeouts get a longer base delay.
                base_delay = 0.2 * (2**attempt) if mysql_errno == 1205 else 0.1 * (2**attempt)
                jitter = random.uniform(0, base_delay * 0.5)
                logger.warning(
                    "Retrying usage write after %s (attempt %s/%s)",
                    f"MySQL {mysql_errno}" if mysql_errno else err.__class__.__name__,
                    attempt + 1,
                    max_retries,
                )
                await asyncio.sleep(base_delay + jitter)
                continue

            if attempt >= max_retries - 1 and _is_retriable_db_error(err):
                logger.error("Usage write failed after %s attempts: %s", max_retries, err)
            if report_rollback:
                raise _UsageWriteRolledBack from err
            raise


def _get_time_bucket(now: dt | None = None) -> dt:
    """
    Get 10-minute time bucket instead of hourly to reduce hot row contention.
    This reduces lock contention by 6x (60 minutes / 10 minutes = 6).

    Args:
        now: Optional datetime to use (defaults to current time)

    Returns:
        datetime rounded down to 10-minute bucket
    """
    if now is None:
        now = dt.now(UTC)
    # Round down to 10-minute bucket: minute // 10 * 10
    return now.replace(minute=(now.minute // 10) * 10, second=0, microsecond=0)


def _prepare_node_user_usage_params(
    all_node_params: dict,
    usage_coefficients: dict,
    created_at: dt,
) -> list[dict]:
    """Normalize and aggregate nonzero node-user history deltas."""
    rows = []
    for node_id, params in all_node_params.items():
        if not params:
            continue
        coeff = usage_coefficients.get(node_id, 1.0)
        # Each node appears once. Release its totals before processing the next
        # node and avoid allocating a (user, node) tuple for every sample.
        totals: dict[int, int] = {}
        for param in params:
            value = int(param["value"] * coeff)
            if value:
                uid = int(param["uid"])
                totals[uid] = totals.get(uid, 0) + value
        rows.extend(
            {"uid": uid, "value": value, "node_id": node_id, "created_at": created_at}
            for uid, value in totals.items()
            if value
        )
    return rows


async def _write_node_user_usage_params(dialect: str, upsert_params: list[dict]) -> None:
    """Write prepared history deltas using the existing dialect-specific UPSERTs."""
    if not upsert_params:
        return

    # Consistent lock order reduces InnoDB deadlocks across overlapping writers.
    # Node-major order matters: each row's foreign key takes a shared lock on its
    # nodes.id, so the VALUES list must walk nodes in the same ascending order as
    # the node traffic UPDATE (see issue #1277).
    upsert_params.sort(key=lambda item: (item["node_id"] or 0, item["uid"]))

    batch_size = NODE_USER_USAGE_BATCH_SIZE_BY_DIALECT.get(dialect, len(upsert_params))
    batches = list(_chunked(upsert_params, batch_size))
    if len(batches) > 1:
        logger.debug(
            "Splitting %s node user usage rows into %s %s batches",
            len(upsert_params),
            len(batches),
            dialect,
        )

    # Execute batched UPSERTs with concurrency control
    async with JOB_SEM:
        for batch in batches:
            try:
                with phase("usage.history"):
                    for stmt, stmt_params in build_node_user_usage_upsert(dialect, batch):
                        await safe_execute(stmt, stmt_params)
            except (DataError, IntegrityError) as err:
                # The same rows would be rejected again on every retry and block all later history writes
                logger.error(
                    "Dropped %s node user usage history rows (%s bytes) rejected by the database: %s",
                    len(batch),
                    sum(param["value"] for param in batch),
                    getattr(err, "orig", err),
                )


async def record_user_stats_batched(all_node_params: dict, usage_coefficients: dict):
    """Record node-user history immediately using batched dialect-specific UPSERTs."""
    if not all_node_params:
        return

    created_at = _get_time_bucket()
    dialect = await get_dialect()
    upsert_params = _prepare_node_user_usage_params(all_node_params, usage_coefficients, created_at)
    await _write_node_user_usage_params(dialect, upsert_params)


def _drop_stale_pending_user_usage_history() -> None:
    """Keep failed flushes from piling up history without limit."""
    buckets = sorted({created_at for created_at, _, _ in _pending_user_usage_history})
    if len(buckets) <= USER_USAGE_HISTORY_MAX_PENDING_BUCKETS:
        return
    cutoff = buckets[-USER_USAGE_HISTORY_MAX_PENDING_BUCKETS]
    stale_keys = [key for key in _pending_user_usage_history if key[0] < cutoff]
    for key in stale_keys:
        del _pending_user_usage_history[key]
    logger.error(
        "Dropped %s buffered node user usage history rows older than %s after repeated flush failures",
        len(stale_keys),
        cutoff.isoformat(),
    )


async def _flush_pending_user_usage_history_locked(now_monotonic: float | None = None) -> int:
    """Flush buffered history while the caller holds the history buffer lock."""
    global _user_usage_history_last_flush

    if not _pending_user_usage_history:
        return 0

    upsert_params = [
        {
            "uid": uid,
            "value": value,
            "node_id": node_id,
            "created_at": created_at,
        }
        for (created_at, uid, node_id), value in _pending_user_usage_history.items()
        if value
    ]
    if upsert_params:
        dialect = await get_dialect()
        upsert_params.sort(key=lambda item: (item["uid"], item["node_id"]))
        batch_size = NODE_USER_USAGE_BATCH_SIZE_BY_DIALECT.get(dialect, len(upsert_params))
        for batch in _chunked(upsert_params, batch_size):
            try:
                await _write_node_user_usage_params(dialect, batch)
            except Exception:
                _drop_stale_pending_user_usage_history()
                raise
            # Each batch commits on its own, so a later failed batch must not retry this one
            for param in batch:
                del _pending_user_usage_history[(param["created_at"], param["uid"], param["node_id"])]
    _pending_user_usage_history.clear()
    _user_usage_history_last_flush = now_monotonic if now_monotonic is not None else _monotonic_now()
    return len(upsert_params)


async def flush_user_usage_history_if_due(now_monotonic: float | None = None) -> int:
    """Flush buffered history once its configured deadline passes."""
    global _user_usage_history_last_flush

    if not _pending_user_usage_history:
        return 0

    now_monotonic = now_monotonic if now_monotonic is not None else _monotonic_now()
    async with _user_usage_history_lock:
        if _user_usage_history_last_flush is None:
            _user_usage_history_last_flush = now_monotonic
            return 0
        flush_due = now_monotonic - _user_usage_history_last_flush >= usage_settings.user_usage_history_flush_interval
        if not flush_due:
            return 0
        return await _flush_pending_user_usage_history_locked(now_monotonic)


async def record_user_stats(all_node_params: dict, usage_coefficients: dict) -> None:
    """Coalesce PostgreSQL and MySQL history writes while preserving the immediate SQLite path."""
    if not all_node_params:
        return

    dialect = await get_dialect()
    if dialect not in BUFFERED_USER_USAGE_HISTORY_DIALECTS:
        await record_user_stats_batched(all_node_params, usage_coefficients)
        return

    created_at = _get_time_bucket()
    upsert_params = _prepare_node_user_usage_params(all_node_params, usage_coefficients, created_at)
    if not upsert_params:
        return

    now_monotonic = _monotonic_now()
    async with _user_usage_history_lock:
        bucket_changed = any(key[0] != created_at for key in _pending_user_usage_history)
        if bucket_changed:
            try:
                flushed_rows = await _flush_pending_user_usage_history_locked(now_monotonic)
                logger.debug("Flushed %s node user usage history rows before bucket rollover", flushed_rows)
            except Exception:
                for param in upsert_params:
                    key = (param["created_at"], param["uid"], param["node_id"])
                    _pending_user_usage_history[key] += param["value"]
                raise

        for param in upsert_params:
            key = (param["created_at"], param["uid"], param["node_id"])
            _pending_user_usage_history[key] += param["value"]

        if _user_usage_history_last_flush is None:
            # Preserve the established contract that the first sample is
            # immediately queryable. Later samples are coalesced until the
            # configured interval or bucket rollover.
            flushed_rows = await _flush_pending_user_usage_history_locked(now_monotonic)
            logger.debug("Flushed %s initial node user usage history rows", flushed_rows)
            return
        flush_due = now_monotonic - _user_usage_history_last_flush >= usage_settings.user_usage_history_flush_interval
        if flush_due:
            flushed_rows = await _flush_pending_user_usage_history_locked(now_monotonic)
            logger.debug("Flushed %s coalesced node user usage history rows", flushed_rows)


@on_shutdown
async def _flush_user_usage_history_on_shutdown() -> None:
    """Best-effort flush of buffered analytical history during graceful shutdown."""
    async with _user_usage_history_lock:
        if not _pending_user_usage_history:
            return
        try:
            flushed_rows = await _flush_pending_user_usage_history_locked()
            logger.info("Flushed %s pending node user usage history rows on shutdown", flushed_rows)
        except Exception:
            logger.exception("Failed to flush pending node user usage history during shutdown")


async def record_node_stats_batched(all_node_params: dict, created_at: dt | None = None):
    """
    Record node-level statistics for ALL nodes in batched operations.
    This reduces write amplification and lock contention.

    Args:
        all_node_params: Dict mapping node_id -> list of node stat params
        created_at: Bucket to write into; defaults to the current one
    """
    if not all_node_params:
        return

    created_at = created_at or _get_time_bucket()
    dialect = await get_dialect()

    # Process each node's stats with concurrency control
    async def _record_single_node(node_id: int, params: list[dict]):
        if not params:
            return

        # Aggregate uplink and downlink from params
        total_up = sum(p.get("up", 0) for p in params)
        total_down = sum(p.get("down", 0) for p in params)

        if not (total_up or total_down):
            return

        upsert_param = {
            "node_id": node_id,
            "created_at": created_at,
            "up": total_up,
            "down": total_down,
        }

        # Execute with concurrency control
        async with JOB_SEM:
            queries = build_node_usage_upsert(dialect, upsert_param)
            for stmt, stmt_params in queries:
                await safe_execute(stmt, stmt_params)

    # Execute all node stats with limited concurrency
    tasks = [_record_single_node(node_id, params) for node_id, params in all_node_params.items()]
    if tasks:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for node_id, result in zip(all_node_params, results):
            if isinstance(result, Exception):
                logger.error("Failed to record node usage history for node %s: %s", node_id, result)


def _prepare_node_outbound_usage_params(all_node_params: dict, created_at: dt) -> list[dict]:
    """Fold outbound deltas into one nonzero row per node and tag."""
    aggregated: dict[tuple[int, str], list[int]] = {}
    for node_id, params in all_node_params.items():
        for param in params or ():
            tag = (param.get("tag") or "")[:OUTBOUND_TAG_MAX_LENGTH]
            if not tag:
                continue
            totals = aggregated.setdefault((node_id, tag), [0, 0])
            totals[0] += param.get("up", 0)
            totals[1] += param.get("down", 0)

    return [
        {"node_id": node_id, "tag": tag, "up": up, "down": down, "created_at": created_at}
        for (node_id, tag), (up, down) in sorted(aggregated.items())
        if up or down
    ]


async def record_outbound_stats_batched(all_node_params: dict, created_at: dt | None = None) -> None:
    """Record per-outbound history for nodes that still exist."""
    upsert_params = _prepare_node_outbound_usage_params(all_node_params, created_at or _get_time_bucket())
    if not upsert_params:
        return

    # A node deleted since its stats were read would fail the whole batch on its foreign key
    async with GetDB() as db:
        existing_ids = set(
            (
                await db.execute(select(Node.id).where(Node.id.in_({param["node_id"] for param in upsert_params})))
            ).scalars()
        )
    upsert_params = [param for param in upsert_params if param["node_id"] in existing_ids]
    if not upsert_params:
        return

    dialect = await get_dialect()
    async with JOB_SEM:
        try:
            for stmt, stmt_params in build_node_outbound_usage_upsert(dialect, upsert_params):
                await safe_execute(stmt, stmt_params)
        except (DataError, IntegrityError) as err:
            logger.error(
                "Dropped %s node outbound usage rows rejected by the database: %s",
                len(upsert_params),
                getattr(err, "orig", err),
            )


def _process_users_stats_response(stats_response):
    """
    Process stats response (CPU-bound operation) - runs in thread pool.
    Pure function designed for thread-safe execution.
    Returns tuple: (validated_params, invalid_uids) for logging outside thread.
    """
    params = defaultdict(int)
    for stat in filter(attrgetter("value"), stats_response.stats):
        params[stat.name] += stat.value

    validated_params = []
    invalid_uids = []
    for uid, value in params.items():
        try:
            validated_params.append({"uid": int(uid), "value": value})
        except ValueError, TypeError:
            invalid_uids.append(uid)

    return validated_params, invalid_uids


def _usage_job_hint(interval_env: str, interval: int) -> str:
    return (
        f"Lengthen {interval_env} (currently {interval}s) or cut node stats RPC latency. "
        "Raising UVICORN_WORKERS will not help — only one worker records usage."
    )


async def _await_usage_job(job_name: str, impl, interval: int, interval_env: str) -> None:
    # No global wait_for kill: get_stats uses reset=True, so cancelling mid-run drops traffic.
    start = time.monotonic()
    try:
        with phase(job_name):
            await impl()
    except asyncio.CancelledError:
        logger.warning("%s was cancelled", job_name)
    elapsed = time.monotonic() - start
    if interval > 0 and elapsed > interval:
        logger.warning(
            "%s took %.1fs which exceeds the %ss interval; later ticks will be skipped until this run finishes. %s",
            job_name,
            elapsed,
            interval,
            _usage_job_hint(interval_env, interval),
        )


async def _node_usage_coefficient(node: PasarGuardNode, node_id: int) -> float:
    now = time.monotonic()
    cached = _usage_coefficient_cache.get(node_id)
    if cached is not None and cached[1] > now:
        return cached[0]
    try:
        extra = await node.get_extra()
        raw_coeff = extra.get("usage_coefficient") if extra else None
        coeff = float(raw_coeff) if raw_coeff is not None else 1.0
    except Exception as exc:
        logger.warning("Failed to get extra data for node %s: %s", node_id, exc)
        coeff = cached[0] if cached is not None else 1.0
    _usage_coefficient_cache[node_id] = (coeff, now + USAGE_COEFFICIENT_TTL_S)
    return coeff


async def _collect_node_user_usage(node: PasarGuardNode, node_id: int) -> tuple[int, float, list]:
    """Fetch coefficient and user stats under one RPC slot so extra+stats overlap."""
    async with API_SEM:
        coeff_result, stats_result = await asyncio.gather(
            _node_usage_coefficient(node, node_id),
            get_users_stats(node, node_id),
            return_exceptions=True,
        )
    if isinstance(coeff_result, Exception):
        logger.warning("Failed to get extra data for node %s: %s", node_id, coeff_result)
        coeff = 1.0
    else:
        coeff = coeff_result
    if isinstance(stats_result, Exception):
        logger.warning("Failed to get stats for node %s: %s", node_id, stats_result)
        stats: list = []
    else:
        stats = stats_result
    return node_id, coeff, stats


async def _bounded_node_rpc(coro):
    async with API_SEM:
        return await coro


async def get_users_stats(node: PasarGuardNode, node_id: int | None = None):
    """Fetch and fold user stats from one node. Dict folding stays on the event loop."""
    node_label = node_id if node_id is not None else getattr(node, "node_id", "unknown")
    try:
        # Caller holds API_SEM so extra+stats can share one slot without deadlock.
        stats_response = await node.get_stats(stat_type=StatType.UsersStat, reset=True, timeout=30)
        validated_params, invalid_uids = _process_users_stats_response(stats_response)

        if invalid_uids:
            for uid in invalid_uids:
                logger.warning("Skipping invalid UID: %s", uid)

        return validated_params
    except NodeAPIError as e:
        logger.error("Failed to get users stats from node %s, error: %s", node_label, e.detail)
        return []
    except Exception as e:
        logger.error("Failed to get users stats from node %s, unknown error: %s", node_label, e)
        return []


def _process_outbounds_stats_response(stats_response):
    """Fold outbound uplink/downlink stats into per-row params, keeping each outbound tag."""
    params = [
        {"tag": stat.name, "up": stat.value, "down": 0}
        if stat.type == "uplink"
        else {"tag": stat.name, "up": 0, "down": stat.value}
        for stat in filter(attrgetter("value"), stats_response.stats)
    ]
    return params


async def get_outbounds_stats(node: PasarGuardNode, node_id: int | None = None):
    """Fetch and fold outbound stats from one node. Dict folding stays on the event loop."""
    node_label = node_id if node_id is not None else getattr(node, "node_id", "unknown")
    try:
        # Caller holds API_SEM so node RPCs stay bounded.
        stats_response = await node.get_stats(stat_type=StatType.Outbounds, reset=True, timeout=10)
        return _process_outbounds_stats_response(stats_response)
    except NodeAPIError as e:
        logger.error("Failed to get outbounds stats from node %s, error: %s", node_label, e.detail)
        return []
    except Exception as e:
        logger.error("Failed to get outbounds stats from node %s, unknown error: %s", node_label, e)
        return []


async def calculate_admin_usage(users_usage: list) -> tuple[dict, set[int]]:
    if not users_usage:
        return {}, set()

    deltas: dict[int, int] = {}
    for usage in users_usage:
        uid = int(usage["uid"])
        deltas[uid] = deltas.get(uid, 0) + usage["value"]

    admin_usage = defaultdict(int)
    valid_ids = set()
    users = User.__table__.c
    lookup = select(users.id, users.admin_id)
    async with GetDB() as db:
        # Consume one batch at a time instead of retaining every database row
        # and a second full mapping from user to admin.
        dialect = db.bind.dialect.name
        batch_size = 8_000 if dialect in ("postgresql", "mysql") else USER_ADMIN_LOOKUP_BATCH_SIZE
        for batch in _chunked(sorted(deltas), batch_size):
            # A sorted set with no gaps needs only two bound parameters.
            if batch[-1] - batch[0] + 1 == len(batch):
                condition = users.id.between(batch[0], batch[-1])
            else:
                condition = users.id.in_(batch)
            for uid, admin_id in await db.execute(lookup.where(condition)):
                valid_ids.add(uid)
                if admin_id:
                    admin_usage[admin_id] += deltas[uid]

    return admin_usage, valid_ids


async def calculate_users_usage(api_params: dict, usage_coefficient: dict) -> list:
    """Aggregate user usage across nodes with coefficients applied."""
    if not api_params:
        return []

    users_usage: dict[int, int] = defaultdict(int)
    for node_id, params in api_params.items():
        if not params:
            continue
        coeff = usage_coefficient.get(node_id, 1)
        for param in params:
            users_usage[int(param["uid"])] += int(param["value"] * coeff)

    return [{"uid": uid, "value": value} for uid, value in users_usage.items()]


async def _record_user_usages_impl():
    """
    Internal implementation of record_user_usages.
    Separated to allow timeout wrapper.
    """
    job_start_time = time.time()
    try:
        flushed_rows = await flush_user_usage_history_if_due()
        if flushed_rows:
            logger.debug("Flushed %s due node user usage history rows", flushed_rows)
    except Exception:
        logger.exception("Failed to flush due node user usage history; pending rows will be retried")

    nodes: tuple[int, PasarGuardNode] = await node_manager.get_healthy_nodes()

    if not nodes:
        logger.debug("No healthy nodes found, skipping user usage recording")
        return

    logger.debug(f"Starting user usage recording for {len(nodes)} nodes")

    try:
        collected = await asyncio.gather(
            *[_collect_node_user_usage(node, node_id) for node_id, node in nodes],
            return_exceptions=True,
        )
        usage_coefficient = {}
        api_params = {}
        for i, result in enumerate(collected):
            node_id = nodes[i][0]
            if isinstance(result, Exception):
                logger.warning("Failed to collect usage for node %s: %s", node_id, result)
                usage_coefficient[node_id] = 1.0
                api_params[node_id] = []
                continue
            _, coeff, stats = result
            usage_coefficient[node_id] = coeff
            api_params[node_id] = stats

        users_usage = await calculate_users_usage(api_params, usage_coefficient)
        if not users_usage:
            logger.debug("No user usage to record")
            return

        admin_usage, valid_user_ids = await calculate_admin_usage(users_usage)
        if not valid_user_ids:
            logger.warning("Skipping user usage recording; no matching users found for received stats")
            return

        # Filter valid users - only include users with actual non-zero traffic
        valid_users_usage = [
            usage for usage in users_usage if int(usage["uid"]) in valid_user_ids and usage["value"] > 0
        ]

        # Update User table with concurrency control
        if valid_users_usage:
            online_at = dt.now(UTC)
            # Supported engines update each row once, including a due online timestamp.
            untouched = await update_users_traffic(valid_users_usage, online_at=online_at)
            if untouched:
                try:
                    await touch_users_online_at(untouched, online_at)
                except Exception:
                    # Traffic totals are authoritative. A delayed online timestamp is
                    # preferable to aborting the rest of the usage accounting cycle.
                    logger.exception("Failed to update throttled user online timestamps")
            logger.debug(f"Updated {len(valid_users_usage)} users")

        # Update Admin table with concurrency control
        if admin_usage:
            ordered = sorted(admin_usage.items())
            async with JOB_SEM:
                if await get_dialect() == "mysql" and _mysql_json_updates_available() and len(ordered) > 1:
                    # Bound each payload while keeping all admin increments in one transaction.
                    stmt, _ = _mysql_traffic_update(Admin)
                    params = [
                        {"deltas": json.dumps(batch, separators=(",", ":"))}
                        for batch in _chunked(ordered, MYSQL_JSON_BATCH_SIZE)
                    ]
                    await safe_execute(stmt, params)
                else:
                    admin_stmt = (
                        update(Admin)
                        .where(Admin.id == bindparam("admin_id"))
                        .values(used_traffic=Admin.used_traffic + bindparam("value"))
                        .execution_options(synchronize_session=False)
                    )
                    await safe_execute(admin_stmt, [{"admin_id": aid, "value": val} for aid, val in ordered])
            logger.debug(f"Updated {len(ordered)} admins")
            try:
                await enforce_admin_limits_now(logger=logger)
            except Exception:
                logger.exception("Failed to enforce admin limits after usage recording")
        if not (await general_settings()).usage.record_node_usage:
            return

        # Batch all node user usage writes into single operation
        # Filter params to only valid users
        filtered_node_params = {}
        for node_id, params in api_params.items():
            filtered_params = [param for param in params if int(param["uid"]) in valid_user_ids]
            if filtered_params:
                filtered_node_params[node_id] = filtered_params

        if filtered_node_params:
            await record_user_stats(filtered_node_params, usage_coefficient)
            total_records = sum(len(params) for params in filtered_node_params.values())
            logger.debug(f"Processed {total_records} node user usage deltas across {len(filtered_node_params)} nodes")

        job_duration = time.time() - job_start_time
        logger.debug(
            f"User usage recording completed in {job_duration:.2f}s: "
            f"{len(valid_users_usage)} users, {len(admin_usage)} admins, "
            f"{len(filtered_node_params)} nodes"
        )

    except Exception:
        job_duration = time.time() - job_start_time
        logger.exception(f"User usage recording failed after {job_duration:.2f}s")
        raise


async def record_user_usages():
    """Record user usages. Overlapping ticks are skipped; there is no global kill.

    ``get_stats(..., reset=True)`` zeros node counters, so a 120s cancel after
    that drop can lose traffic. If this job is skipped, lengthen
    JOB_RECORD_USER_USAGES_INTERVAL or cut node RPC latency — extra Uvicorn
    workers will not help.
    """
    global _user_usage_running
    if _user_usage_running:
        skipped_usage_jobs.add(1, {"job": "record_user_usages"})
        logger.warning(
            "record_user_usages skipped; previous run still in progress. %s",
            _usage_job_hint("JOB_RECORD_USER_USAGES_INTERVAL", job_settings.record_user_usages_interval),
        )
        return

    _user_usage_running = True
    try:
        await _await_usage_job(
            "record_user_usages",
            _record_user_usages_impl,
            job_settings.record_user_usages_interval,
            "JOB_RECORD_USER_USAGES_INTERVAL",
        )
    finally:
        _user_usage_running = False


async def _record_node_usages_impl():
    """
    Internal implementation of record_node_usages.
    Separated to allow timeout wrapper.
    """
    job_start_time = time.time()
    nodes = await node_manager.get_healthy_nodes()

    if not nodes:
        logger.debug("No healthy nodes found, skipping node usage recording")
        return

    logger.debug(f"Starting node usage recording for {len(nodes)} nodes")

    try:
        # Get healthy nodes and gather stats directly
        stats_results = await asyncio.gather(
            *[_bounded_node_rpc(get_outbounds_stats(node, node_id)) for node_id, node in nodes],
            return_exceptions=True,
        )
        api_params = {}
        for i, result in enumerate(stats_results):
            node_id = nodes[i][0]
            if isinstance(result, Exception):
                logger.warning(f"Failed to get outbounds stats for node {node_id}: {result}")
                api_params[node_id] = []
            else:
                api_params[node_id] = result

        # Calculate per-node totals
        node_totals = {
            node_id: {
                "up": sum(param["up"] for param in params),
                "down": sum(param["down"] for param in params),
            }
            for node_id, params in api_params.items()
        }

        # Calculate system totals from node totals
        total_up = sum(node_data["up"] for node_data in node_totals.values())
        total_down = sum(node_data["down"] for node_data in node_totals.values())

        if not (total_up or total_down):
            logger.debug("No node usage to record")
            return

        # Update each node's uplink/downlink with concurrency control
        node_update_params = [
            {"node_id": node_id, "up": node_data["up"], "down": node_data["down"]}
            for node_id, node_data in sorted(node_totals.items())
            if node_data["up"] or node_data["down"]
        ]

        if node_update_params:
            node_update_stmt = (
                update(Node)
                .where(Node.id == bindparam("node_id"))
                .values(uplink=Node.uplink + bindparam("up"), downlink=Node.downlink + bindparam("down"))
                .execution_options(synchronize_session=False)
            )
            async with JOB_SEM:
                await safe_execute(node_update_stmt, node_update_params)
            logger.debug(f"Updated {len(node_update_params)} nodes")

        # Update system totals with concurrency control
        system_update_stmt = update(System).values(
            uplink=System.uplink + total_up, downlink=System.downlink + total_down
        )
        async with JOB_SEM:
            await safe_execute(system_update_stmt)

        usage = (await general_settings()).usage
        if not (usage.record_node_usage or usage.record_outbound_usage):
            return

        # One bucket for both histories, so a tick that crosses a boundary keeps them aligned
        created_at = _get_time_bucket()
        if usage.record_node_usage:
            await record_node_stats_batched(api_params, created_at)

        if usage.record_outbound_usage:
            try:
                await record_outbound_stats_batched(api_params, created_at)
            except Exception:
                # Node totals are already recorded; per-outbound history is optional
                logger.exception("Failed to record node outbound usage history")

        job_duration = time.time() - job_start_time
        logger.debug(
            f"Node usage recording completed in {job_duration:.2f}s: "
            f"{len(node_update_params)} nodes, total: {total_up + total_down} bytes"
        )

    except Exception:
        job_duration = time.time() - job_start_time
        logger.exception(f"Node usage recording failed after {job_duration:.2f}s")
        raise


async def record_node_usages():
    """Record node usages. Same skip rules as ``record_user_usages``."""
    global _node_usage_running
    if _node_usage_running:
        skipped_usage_jobs.add(1, {"job": "record_node_usages"})
        logger.warning(
            "record_node_usages skipped; previous run still in progress. %s",
            _usage_job_hint("JOB_RECORD_NODE_USAGES_INTERVAL", job_settings.record_node_usages_interval),
        )
        return

    _node_usage_running = True
    try:
        await _await_usage_job(
            "record_node_usages",
            _record_node_usages_impl,
            job_settings.record_node_usages_interval,
            "JOB_RECORD_NODE_USAGES_INTERVAL",
        )
    finally:
        _node_usage_running = False


if runtime_settings.role.runs_node:
    scheduler.add_job(
        record_user_usages,
        "interval",
        seconds=job_settings.record_user_usages_interval,
        start_date=dt.now(UTC) + td(seconds=30),
        coalesce=True,
        max_instances=1,
        id="record_user_usages",
        replace_existing=True,
    )

    scheduler.add_job(
        record_node_usages,
        "interval",
        seconds=job_settings.record_node_usages_interval,
        start_date=dt.now(UTC) + td(seconds=15),
        coalesce=True,
        max_instances=1,
        id="record_node_usages",
        replace_existing=True,
    )
