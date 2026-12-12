"""Multi-row user writers lock rows in id order, so they cannot deadlock with the id-ordered usage writes.

PostgreSQL locks the rows of a plain multi-row UPDATE in plan order. On a large table that is a hash or a
sequential scan, so a row that was rewritten later comes later. The usage job and the usage reset lock users
in id order, and the two used to deadlock.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text, update

from app.db.crud.bulk import reset_all_users_data_usage
from app.db.crud.user import get_user_by_id, update_users_status
from app.db.models import User, UserStatus
from app.jobs import record_usages
from app.models.proxy import ProxyTable
from tests.test_record_usages import session_factory  # noqa: F401


def _user(username: str) -> User:
    user = User(username=username, proxy_settings=ProxyTable().dict(no_obj=True), used_traffic=0)
    user.created_at = datetime.now(UTC) - timedelta(days=1)
    return user


async def _crossing_writes(session_factory, write):  # noqa: F811
    """Run `write(db, user_ids)` while another transaction updates the same two users in id order."""
    async with session_factory() as db:
        if db.bind.dialect.name != "postgresql":
            pytest.skip("plan-order row locking is PostgreSQL behavior")
        low, high = _user("lock_order_low"), _user("lock_order_high")
        db.add_all([low, high])
        await db.commit()
        low_id, high_id = low.id, high.id
        # Rewriting the lower id moves its row version after the higher one, so a scan meets `high` first
        await db.execute(update(User).where(User.id == low_id).values(used_traffic=0))
        await db.commit()

    async with session_factory() as usage_db, session_factory() as writer_db:
        # The writer gets the plan a large users table gets: no index scan, rows in heap order
        await writer_db.execute(text("SET LOCAL enable_indexscan = off"))
        await writer_db.execute(text("SET LOCAL enable_bitmapscan = off"))

        bump = update(User).values(used_traffic=User.used_traffic + 1)
        await usage_db.execute(bump.where(User.id == low_id))

        writer = asyncio.create_task(write(writer_db, [low_id, high_id]))
        # Let the writer reach the lock on `low`; with plan-order locking it holds `high` by now
        await asyncio.sleep(0.5)
        assert not writer.done(), "the writer should be waiting for the lock on the lower id"

        await asyncio.wait_for(usage_db.execute(bump.where(User.id == high_id)), timeout=10)
        await usage_db.commit()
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


class _Err(Exception):
    def __init__(self, message: str, **orig_attrs):
        super().__init__(message)
        self.orig = SimpleNamespace(args=(message,), **orig_attrs)


def test_postgres_deadlock_is_retriable_by_sqlstate():
    # asyncpg's adapter error carries the SQLSTATE as `sqlstate` (and `pgcode`), not as `code`
    assert record_usages._is_retriable_db_error(_Err("could not serialize", sqlstate="40P01", pgcode="40P01"))
    assert record_usages._is_retriable_db_error(_Err("could not serialize", pgcode="40P01"))


def test_other_postgres_errors_are_not_retried():
    assert not record_usages._is_retriable_db_error(_Err("unique violation", sqlstate="23505", pgcode="23505"))
