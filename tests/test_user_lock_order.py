"""Multi-row user writers lock rows in id order, so two of them cannot deadlock.

PostgreSQL locks the rows of a plain multi-row UPDATE in plan order. On a large table that is a hash or a
sequential scan, so a row that was rewritten later comes later. Writers that lock in id order and writers
that lock in plan order used to deadlock.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text, update

from app.db.crud.bulk import reset_all_users_data_usage
from app.db.crud.locking import locked_in_id_order
from app.db.crud.user import get_user_by_id, update_users_status
from app.db.models import NodeUserUsage, User, UserStatus
from app.db.retry import is_retriable_db_error
from app.jobs import record_usages
from app.models.proxy import ProxyTable
from tests.test_record_usages import session_factory  # noqa: F401


def _user(username: str) -> User:
    user = User(username=username, proxy_settings=ProxyTable().dict(no_obj=True), used_traffic=0)
    user.created_at = datetime.now(UTC) - timedelta(days=1)
    return user


# Without an index scan PostgreSQL meets the rows in heap order, as it does on a large users table
HEAP_ORDER_PLAN = ("enable_indexscan", "enable_bitmapscan")
# Also rules out the nested loop over the id list, so a join probes `users` with a sequential scan
HEAP_ORDER_JOIN = (*HEAP_ORDER_PLAN, "enable_nestloop", "enable_mergejoin")


async def _wait_until_blocked_by(session_factory, writer: asyncio.Task, writer_pid: int, blocker_pid: int):  # noqa: F811
    """Wait until PostgreSQL shows the writer's backend waiting for a lock held by `blocker_pid`."""
    deadline = asyncio.get_running_loop().time() + 10
    async with session_factory() as probe_db:
        while True:
            if writer.done():
                writer.result()  # raises the writer's own error, if any
                pytest.fail("the writer finished without waiting for the lock on the lower id")
            blockers = (await probe_db.execute(text("SELECT pg_blocking_pids(:pid)"), {"pid": writer_pid})).scalar_one()
            await probe_db.rollback()
            if blocker_pid in blockers:
                return
            if asyncio.get_running_loop().time() > deadline:
                pytest.fail("timed out waiting for the writer to wait for the lock on the lower id")
            await asyncio.sleep(0.02)


async def _crossing_writes(session_factory, write, *, fillers: int = 0, disabled_plans=HEAP_ORDER_PLAN):  # noqa: F811
    """Run `write(db, user_ids)` while another transaction updates the same two users in id order."""
    async with session_factory() as db:
        if db.bind.dialect.name != "postgresql":
            pytest.skip("plan-order row locking is PostgreSQL behavior")
        low, high = _user("lock_order_low"), _user("lock_order_high")
        db.add_all([low, high, *(_user(f"lock_order_filler{index}") for index in range(fillers))])
        await db.commit()
        low_id, high_id = low.id, high.id
        # Rewriting the lower id moves its row version after the higher one, so a scan meets `high` first
        await db.execute(update(User).where(User.id == low_id).values(used_traffic=0))
        await db.commit()

    async with session_factory() as ordered_db, session_factory() as writer_db:
        for setting in disabled_plans:
            await writer_db.execute(text(f"SET LOCAL {setting} = off"))
        writer_pid = (await writer_db.execute(text("SELECT pg_backend_pid()"))).scalar_one()

        bump = update(User).values(used_traffic=User.used_traffic + 1)
        await ordered_db.execute(bump.where(User.id == low_id))
        ordered_pid = (await ordered_db.execute(text("SELECT pg_backend_pid()"))).scalar_one()

        writer = asyncio.create_task(write(writer_db, [low_id, high_id]))
        # The writer must be waiting for `low` before `high` is touched; with plan-order locking it holds `high`
        await _wait_until_blocked_by(session_factory, writer, writer_pid, ordered_pid)

        await asyncio.wait_for(ordered_db.execute(bump.where(User.id == high_id)), timeout=10)
        await ordered_db.commit()
        await asyncio.wait_for(writer, timeout=10)

    async with session_factory() as db:
        rows = (await db.execute(select(User.id, User.used_traffic, User.status).order_by(User.id))).all()
    return {row.id: row for row in rows}, low_id, high_id


@pytest.mark.asyncio
async def test_update_users_status_does_not_deadlock_with_usage_writes(session_factory):  # noqa: F811
    async def write(db, user_ids):
        users = [await get_user_by_id(db, user_id, load_usage_logs=False) for user_id in user_ids]
        await update_users_status(db, users, UserStatus.limited)

    rows, low_id, high_id = await _crossing_writes(session_factory, write)

    assert rows[low_id].status == rows[high_id].status == UserStatus.limited
    assert rows[low_id].used_traffic == rows[high_id].used_traffic == 1


@pytest.mark.asyncio
async def test_reset_all_users_usage_does_not_deadlock_with_usage_writes(session_factory):  # noqa: F811
    async def write(db, _user_ids):
        await reset_all_users_data_usage(db)

    rows, low_id, high_id = await _crossing_writes(session_factory, write)

    # The reset waited for the usage transaction, so it zeroes the traffic that one added
    assert rows[low_id].used_traffic == rows[high_id].used_traffic == 0


@pytest.mark.asyncio
async def test_usage_traffic_update_does_not_deadlock_with_ordered_writers(session_factory):  # noqa: F811
    async def write(db, user_ids):
        stmt, params = record_usages.build_user_traffic_update(
            "postgresql", [{"uid": user_id, "value": 10} for user_id in user_ids]
        )
        await db.execute(stmt, params)
        await db.commit()

    rows, low_id, high_id = await _crossing_writes(session_factory, write, fillers=500, disabled_plans=HEAP_ORDER_JOIN)

    assert rows[low_id].used_traffic == rows[high_id].used_traffic == 11


@pytest.mark.asyncio
async def test_online_at_update_does_not_deadlock_with_ordered_writers(session_factory):  # noqa: F811
    async def write(db, user_ids):
        for stmt, params in record_usages.build_online_at_updates("postgresql", user_ids, datetime.now(UTC)):
            await db.execute(stmt, params)
        await db.commit()

    rows, low_id, high_id = await _crossing_writes(session_factory, write, fillers=500, disabled_plans=HEAP_ORDER_JOIN)

    assert rows[low_id].used_traffic == rows[high_id].used_traffic == 1


@pytest.mark.asyncio
async def test_id_order_lock_does_not_wait_for_usage_history_inserts(session_factory):  # noqa: F811
    """A usage-history insert holds FOR KEY SHARE on its user through the foreign key. The id-order lock of a
    multi-row update must not conflict with it, just like a plain UPDATE does not."""
    async with session_factory() as db:
        if db.bind.dialect.name != "postgresql":
            pytest.skip("row lock strengths are PostgreSQL behavior")
        user = _user("lock_order_key_share")
        db.add(user)
        await db.commit()
        user_id = user.id

    async with session_factory() as history_db, session_factory() as writer_db:
        history_db.add(NodeUserUsage(created_at=datetime.now(UTC), user_id=user_id, node_id=None, used_traffic=1))
        await history_db.flush()

        locked_update = (
            update(User).where(locked_in_id_order(writer_db, User, User.id == user_id)).values(used_traffic=5)
        )
        await asyncio.wait_for(writer_db.execute(locked_update), timeout=5)
        await writer_db.rollback()
        await history_db.rollback()


class _Err(Exception):
    def __init__(self, message: str, **orig_attrs):
        super().__init__(message)
        self.orig = SimpleNamespace(args=(message,), **orig_attrs)


def test_postgres_deadlock_is_retriable_by_sqlstate():
    # asyncpg's adapter error carries the SQLSTATE as `sqlstate` (and `pgcode`), not as `code`
    assert is_retriable_db_error(_Err("could not serialize", sqlstate="40P01", pgcode="40P01"))
    assert is_retriable_db_error(_Err("could not serialize", pgcode="40P01"))


def test_other_postgres_errors_are_not_retried():
    assert not is_retriable_db_error(_Err("unique violation", sqlstate="23505", pgcode="23505"))
