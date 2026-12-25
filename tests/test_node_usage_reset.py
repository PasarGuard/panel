"""Scheduled node usage resets run once per period, and a reset keeps the traffic recorded while it runs."""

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
        if last_reset < node_crud._scheduled_reset(now, DataLimitResetStrategy.week, reset_time) <= now:
            last_reset = now + timedelta(seconds=5)  # the log row is written a moment later
            resets.append(now)
        now += timedelta(minutes=10)

    assert len(resets) >= 6
    assert {later - earlier for earlier, later in pairwise(resets[1:])} == {timedelta(days=7)}


@pytest.mark.parametrize(
    ("strategy", "reset_time", "now", "expected"),
    [
        ("day", 6 * 3600, datetime(2026, 3, 10, 7), datetime(2026, 3, 10, 6)),
        ("week", 2 * DAY, datetime(2026, 3, 10, 23), datetime(2026, 3, 11)),
        ("week", 0, datetime(2026, 3, 1, 23), datetime(2026, 2, 23)),
        ("month", 15 * DAY + 60, datetime(2026, 3, 20), datetime(2026, 3, 15, 0, 1)),
        ("month", 31 * DAY, datetime(2026, 2, 1), datetime(2026, 2, 28)),
        ("month", 0, datetime(2026, 3, 1), datetime(2026, 3, 1)),
        ("year", 32 * DAY, datetime(2026, 3, 1), datetime(2026, 2, 1)),
    ],
)
def test_scheduled_reset(strategy, reset_time, now, expected):
    scheduled = node_crud._scheduled_reset(now.replace(tzinfo=UTC), DataLimitResetStrategy(strategy), reset_time)

    assert scheduled == expected.replace(tzinfo=UTC)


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
            [node] = await node_crud.bulk_reset_node_usage(db, [node])
        else:
            node = await node_crud.reset_node_usage(db, node)

    async with sessions() as db:
        [log] = (await db.scalars(select(NodeUsageResetLogs))).all()
    assert (node.uplink + log.uplink, node.downlink + log.downlink) == (1030, 2040)
