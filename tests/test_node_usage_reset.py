"""Scheduled node usage resets run once per period, and a reset keeps what other writers changed in the meantime."""

import asyncio
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.crud import node as node_crud
from app.db.models import DataLimitResetStrategy, Node, NodeStatus, NodeUsageResetLogs

DAY = 86400
WEEK_START = datetime(2026, 11, 30, tzinfo=UTC)  # a Monday


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'nodes.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _add_node(sessions, **fields) -> int:
    async with sessions() as db:
        node = Node(
            name="eu",
            address="203.0.113.10",
            port=62050,
            api_port=62051,
            server_ca="",
            api_key=None,
            core_config_id=None,
            status=NodeStatus.connected,
            **fields,
        )
        db.add(node)
        await db.commit()
        return node.id


@pytest.mark.parametrize(
    "reset_time",
    [0, 3 * DAY + 12 * 3600, 6 * DAY + 22 * 3600],
    ids=["monday-00:00", "thursday-12:00", "sunday-22:00"],
)
def test_weekly_schedule_comes_round_every_seven_days(reset_time):
    """Walk the clock in steps of 10 minutes, the way the job does, and reset whenever the schedule says so."""
    last_reset = WEEK_START - timedelta(days=3)
    resets = []
    now = WEEK_START
    while now < WEEK_START + timedelta(weeks=6):
        if node_crud._is_reset_due(now, last_reset, DataLimitResetStrategy.week, reset_time):
            last_reset = now + timedelta(seconds=5)  # the log row is written a moment later
            resets.append(now)
        now += timedelta(minutes=10)

    assert len(resets) >= 6
    assert {later - earlier for earlier, later in pairwise(resets[1:])} == {timedelta(days=7)}


@pytest.mark.parametrize(
    ("strategy", "reset_time", "scheduled"),
    [
        ("day", 6 * 3600, datetime(2026, 3, 10, 6)),
        ("week", 0, datetime(2026, 2, 23)),
        ("week", 2 * DAY + 60, datetime(2026, 3, 11, 0, 1)),
        ("month", 0, datetime(2026, 3, 1)),
        ("month", 15 * DAY + 60, datetime(2026, 3, 15, 0, 1)),
        ("month", 31 * DAY, datetime(2026, 2, 28)),
        ("year", 32 * DAY, datetime(2026, 2, 1)),
    ],
)
def test_reset_is_due_once_from_the_scheduled_moment_on(strategy, reset_time, scheduled):
    scheduled, second = scheduled.replace(tzinfo=UTC), timedelta(seconds=1)

    def due(now, last_reset):
        return node_crud._is_reset_due(now, last_reset, DataLimitResetStrategy(strategy), reset_time)

    assert not due(scheduled - second, scheduled - 2 * second)
    assert due(scheduled, scheduled - second)
    assert not due(scheduled + second, scheduled)


@pytest.mark.parametrize(
    ("strategy", "reset_time", "last_reset", "due"),
    [
        pytest.param("week", DAY + 11 * 3600, datetime(2026, 12, 1, 11, 5), True, id="week-after-an-on-time-reset"),
        pytest.param("week", DAY + 11 * 3600, datetime(2026, 12, 8, 11, 5), False, id="week-already-reset"),
        pytest.param("month", 5 * DAY, None, True, id="month-moment-has-passed"),
        # An old node that just got its schedule waits for the first moment
        pytest.param("day", 18 * 3600, None, False, id="day-ahead"),
        pytest.param("week", 3 * DAY, None, False, id="week-ahead"),
        pytest.param("month", 25 * DAY, None, False, id="month-ahead"),
        pytest.param("year", 350 * DAY, None, False, id="year-ahead"),
        pytest.param("week", 20 * DAY, None, False, id="outside-the-week"),
        # The API accepts these, and one of them must not stop the resets of the other nodes
        pytest.param("day", -(10**12), None, False, id="before-any-date"),
        pytest.param("year", 10**15, None, False, id="after-any-date"),
    ],
)
async def test_nodes_to_reset(sessions, monkeypatch, strategy, reset_time, last_reset, due):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 8, 12, tzinfo=tz)  # a Tuesday

    monkeypatch.setattr(node_crud, "datetime", Clock)
    node_id = await _add_node(
        sessions, data_limit=1, data_limit_reset_strategy=DataLimitResetStrategy(strategy), reset_time=reset_time
    )
    async with sessions() as db:
        await db.execute(update(Node).values(created_at=datetime(2025, 10, 1, tzinfo=UTC)))
        if last_reset:
            log = NodeUsageResetLogs(node_id=node_id, uplink=1, downlink=1)
            log.created_at = last_reset.replace(tzinfo=UTC)
            db.add(log)
        await db.commit()

        nodes = await node_crud.get_nodes_to_reset_usage(db)

    assert [node.id for node in nodes] == ([node_id] if due else [])


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
async def test_traffic_recorded_during_a_reset_is_kept(sessions, bulk):
    node_id = await _add_node(sessions, uplink=1000, downlink=2000)

    async with sessions() as db:
        node = await db.get(Node, node_id)
        async with sessions() as recorder:
            await recorder.execute(update(Node).values(uplink=Node.uplink + 30, downlink=Node.downlink + 40))
            await recorder.commit()
        if bulk:
            [node], _ = await node_crud.bulk_reset_node_usage(db, [node])
        else:
            node, _ = await node_crud.reset_node_usage(db, node)

    async with sessions() as db:
        [log] = (await db.scalars(select(NodeUsageResetLogs))).all()
    assert (node.uplink + log.uplink, node.downlink + log.downlink) == (1030, 2040)


async def test_overlapping_resets_count_the_traffic_once(sessions):
    node_id = await _add_node(sessions, uplink=1000, downlink=2000)

    async with sessions() as first, sessions() as second:
        node, same_node = await first.get(Node, node_id), await second.get(Node, node_id)
        await asyncio.gather(
            node_crud.reset_node_usage(first, node), node_crud.bulk_reset_node_usage(second, [same_node])
        )

    async with sessions() as db:
        node = await db.get(Node, node_id)
        logs = (await db.scalars(select(NodeUsageResetLogs))).all()
    assert (node.uplink, node.downlink) == (0, 0)
    assert (sum(log.uplink for log in logs), sum(log.downlink for log in logs)) == (1000, 2000)


@pytest.mark.parametrize(
    ("changed_to", "expected"),
    [(NodeStatus.limited, NodeStatus.connecting), (NodeStatus.disabled, NodeStatus.disabled)],
)
@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
async def test_reset_reconnects_a_limited_node_unless_it_was_disabled_meanwhile(sessions, bulk, changed_to, expected):
    node_id = await _add_node(sessions, uplink=10, data_limit=5)
    async with sessions() as db:
        await db.execute(update(Node).values(status=NodeStatus.limited))
        await db.commit()

    async with sessions() as db:
        node = await db.get(Node, node_id)
        async with sessions() as other:
            await other.execute(update(Node).values(status=changed_to))
            await other.commit()
        if bulk:
            [node], _ = await node_crud.bulk_reset_node_usage(db, [node])
        else:
            node, _ = await node_crud.reset_node_usage(db, node)

    assert node.status == expected


@pytest.fixture
async def due_node(sessions) -> int:
    """A limited node whose daily reset is due."""
    node_id = await _add_node(
        sessions, uplink=10, data_limit=5, data_limit_reset_strategy=DataLimitResetStrategy.day, reset_time=0
    )
    async with sessions() as db:
        await db.execute(update(Node).values(status=NodeStatus.limited, created_at=datetime(2025, 10, 1, tzinfo=UTC)))
        await db.commit()
    return node_id


@pytest.mark.parametrize("change", ["manual-reset", "schedule-off", "disabled", "removed"])
async def test_scheduled_reset_skips_a_node_that_is_no_longer_due(sessions, due_node, monkeypatch, change):
    """Another writer changes the node after the job has selected it."""
    select_due = node_crud.get_nodes_to_reset_usage
    changed = False

    async def select_then_change(db, *args, **kwargs):
        nonlocal changed
        nodes = await select_due(db, *args, **kwargs)
        if not changed:
            changed = True
            async with sessions() as other:
                if change == "manual-reset":
                    await node_crud.reset_node_usage(other, await other.get(Node, due_node))
                elif change == "schedule-off":
                    await other.execute(update(Node).values(data_limit_reset_strategy=DataLimitResetStrategy.no_reset))
                elif change == "disabled":
                    await other.execute(update(Node).values(status=NodeStatus.disabled))
                else:
                    await node_crud.remove_nodes(other, [due_node])
                await other.commit()
        return nodes

    monkeypatch.setattr(node_crud, "get_nodes_to_reset_usage", select_then_change)
    async with sessions() as db:
        nodes, reconnect_ids = await node_crud.reset_scheduled_node_usage(db)

    assert changed
    assert (nodes, reconnect_ids) == ([], set())
    async with sessions() as db:
        logs = (await db.scalars(select(NodeUsageResetLogs))).all()
    assert len(logs) == (1 if change == "manual-reset" else 0)


async def test_scheduled_reset_resets_a_due_node_once(sessions, due_node):
    async with sessions() as db:
        [node], reconnect_ids = await node_crud.reset_scheduled_node_usage(db)
        again = await node_crud.reset_scheduled_node_usage(db)

    assert (node.uplink, node.status, reconnect_ids) == (0, NodeStatus.connecting, {due_node})
    assert again == ([], set())


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
async def test_reset_reports_whether_it_moved_a_node_from_limited(sessions, bulk):
    """The status counts at the moment of the reset, not when the node was loaded."""
    node_id = await _add_node(sessions, uplink=10, data_limit=5)
    async with sessions() as db:
        node = await db.get(Node, node_id)
        async with sessions() as other:
            await other.execute(update(Node).values(status=NodeStatus.limited))
            await other.commit()
        if bulk:
            reported = [(await node_crud.bulk_reset_node_usage(db, [node]))[1] for _ in range(2)]
        else:
            reported = [(await node_crud.reset_node_usage(db, node))[1] for _ in range(2)]

    assert reported == ([{node_id}, set()] if bulk else [True, False])
