"""The subscription-update cleanup keeps each user's newest updates with statements of fixed size. Runs on SQLite
by default and on PostgreSQL/MySQL/MariaDB with TEST_FROM=github."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, insert, select

from app.db.models import User, UserSubscriptionUpdate
from app.jobs import cleanup_subscription_updates as job
from app.models.proxy import ProxyTable
from app.models.settings import Subscription
from tests.test_record_usages import reset_user_usage_history_buffer, session_factory  # noqa: F401

LIMIT = 3


@pytest.fixture
def cleanup_db(session_factory, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    class _GetDB:
        def __init__(self):
            self.db = session_factory()

        async def __aenter__(self):
            return self.db

        async def __aexit__(self, *_exc):
            await self.db.close()

    monkeypatch.setattr(job, "GetDB", _GetDB)
    monkeypatch.setattr(job, "flush_user_sub_updates", AsyncMock())
    _patch_clients_limit(monkeypatch, LIMIT)
    return session_factory


def _patch_clients_limit(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    subscription = Subscription.model_construct(clients_limit=limit)

    async def get_subscription_settings():
        return subscription

    monkeypatch.setattr(job, "subscription_settings", get_subscription_settings)


async def _seed(session_factory, rows_per_user: list[int], prefix: str) -> dict[int, list[int]]:  # noqa: F811
    """Give each user its number of updates, one second apart; return their ids newest first."""
    now = datetime.now(UTC).replace(microsecond=0)
    async with session_factory() as db:
        users = [
            User(username=f"{prefix}{index}", proxy_settings=ProxyTable().dict(no_obj=True))
            for index in range(len(rows_per_user))
        ]
        db.add_all(users)
        await db.flush()
        rows = [
            {"user_id": user.id, "user_agent": "v2rayNG/1.8", "created_at": now - timedelta(seconds=age)}
            for user, count in zip(users, rows_per_user)
            for age in range(count)
        ]
        if rows:
            await db.execute(insert(UserSubscriptionUpdate), rows)
        await db.commit()
        user_ids = [user.id for user in users]
    return await _updates_by_user(session_factory, user_ids)


async def _updates_by_user(session_factory, user_ids: list[int]) -> dict[int, list[int]]:  # noqa: F811
    async with session_factory() as db:
        rows = (
            await db.execute(
                select(UserSubscriptionUpdate.user_id, UserSubscriptionUpdate.id)
                .where(UserSubscriptionUpdate.user_id.in_(user_ids))
                .order_by(UserSubscriptionUpdate.created_at.desc())
            )
        ).all()
    updates = {user_id: [] for user_id in user_ids}
    for row in rows:
        updates[row.user_id].append(row.id)
    return updates


@pytest.mark.asyncio
async def test_cleanup_keeps_the_newest_updates_of_each_user(cleanup_db):
    before = await _seed(cleanup_db, [LIMIT + 4, LIMIT + 1, LIMIT, 1, 0], "keep")

    await job.cleanup_user_subscription_updates()

    after = await _updates_by_user(cleanup_db, list(before))
    assert after == {user_id: ids[:LIMIT] for user_id, ids in before.items()}


@pytest.mark.asyncio
async def test_cleanup_statement_does_not_grow_with_users(cleanup_db):
    async def cost_for(users: int, prefix: str) -> tuple[int, int]:
        await _seed(cleanup_db, [LIMIT + 2] * users, prefix)
        statements: list[int] = []
        async with cleanup_db() as db:
            sync_engine = db.bind.sync_engine

        def count(_conn, _cursor, _statement, parameters, *_args):
            statements.append(len(parameters or ()))

        event.listen(sync_engine, "before_cursor_execute", count)
        try:
            await job.cleanup_user_subscription_updates()
        finally:
            event.remove(sync_engine, "before_cursor_execute", count)
        # (statements, most bind parameters in one statement): asyncpg rejects more than 32767 parameters
        return len(statements), max(statements, default=0)

    few = await cost_for(3, "few")
    many = await cost_for(30, "many")
    assert many == few, f"(statements, max parameters): {few} for 3 users, {many} for 30"


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1])
async def test_cleanup_is_off_when_the_clients_limit_is_not_positive(cleanup_db, monkeypatch, limit):
    _patch_clients_limit(monkeypatch, limit)
    before = await _seed(cleanup_db, [LIMIT + 4, 1], f"off{-limit}_")

    await job.cleanup_user_subscription_updates()

    assert await _updates_by_user(cleanup_db, list(before)) == before
    job.flush_user_sub_updates.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_leaves_users_within_limit_untouched(cleanup_db):
    before = await _seed(cleanup_db, [LIMIT, LIMIT - 1, 1, 0], "within_")

    await job.cleanup_user_subscription_updates()

    assert await _updates_by_user(cleanup_db, list(before)) == before


@pytest.mark.asyncio
async def test_cleanup_orders_equal_timestamps_by_id_desc(cleanup_db):
    same_ts = datetime.now(UTC).replace(microsecond=0)
    async with cleanup_db() as db:
        over_user = User(username="tie_over", proxy_settings=ProxyTable().dict(no_obj=True))
        exact_user = User(username="tie_exact", proxy_settings=ProxyTable().dict(no_obj=True))
        db.add_all([over_user, exact_user])
        await db.flush()

        over_ids: list[int] = []
        for _ in range(LIMIT + 3):
            row = UserSubscriptionUpdate(user_id=over_user.id, user_agent="ClashMeta/1.19")
            row.created_at = same_ts
            db.add(row)
            await db.flush()
            over_ids.append(row.id)

        exact_ids: list[int] = []
        for _ in range(LIMIT):
            row = UserSubscriptionUpdate(user_id=exact_user.id, user_agent="ClashMeta/1.19")
            row.created_at = same_ts
            db.add(row)
            await db.flush()
            exact_ids.append(row.id)

        await db.commit()
        over_user_id = over_user.id
        exact_user_id = exact_user.id

    await job.cleanup_user_subscription_updates()

    async with cleanup_db() as db:
        remaining_over = (
            (
                await db.execute(
                    select(UserSubscriptionUpdate.id)
                    .where(UserSubscriptionUpdate.user_id == over_user_id)
                    .order_by(UserSubscriptionUpdate.id.desc())
                )
            )
            .scalars()
            .all()
        )
        remaining_exact = (
            (
                await db.execute(
                    select(UserSubscriptionUpdate.id)
                    .where(UserSubscriptionUpdate.user_id == exact_user_id)
                    .order_by(UserSubscriptionUpdate.id.desc())
                )
            )
            .scalars()
            .all()
        )

    assert remaining_over == list(reversed(over_ids))[:LIMIT]
    assert remaining_exact == list(reversed(exact_ids))


async def _run_and_count_deletes(session_factory) -> int:  # noqa: F811
    deletes = 0
    async with session_factory() as db:
        sync_engine = db.bind.sync_engine

    def record(_conn, _cursor, statement, *_args):
        nonlocal deletes
        deletes += statement.lstrip().upper().startswith("DELETE")

    event.listen(sync_engine, "before_cursor_execute", record)
    try:
        await job.cleanup_user_subscription_updates()
    finally:
        event.remove(sync_engine, "before_cursor_execute", record)
    return deletes


@pytest.mark.asyncio
async def test_cleanup_runs_no_delete_when_nobody_is_over_the_limit(cleanup_db):
    before = await _seed(cleanup_db, [LIMIT, 1, 0], "none_over")

    assert await _run_and_count_deletes(cleanup_db) == 0
    assert await _updates_by_user(cleanup_db, list(before)) == before


@pytest.mark.asyncio
async def test_cleanup_covers_every_user_when_split_into_several_deletes(cleanup_db, monkeypatch):
    monkeypatch.setattr(job, "USERS_PER_DELETE", 2)
    # Five users are over the limit, so two per statement needs three deletes
    before = await _seed(cleanup_db, [LIMIT + 1, LIMIT + 2, LIMIT, LIMIT + 3, LIMIT + 4, LIMIT + 5], "split")

    assert await _run_and_count_deletes(cleanup_db) == 3
    after = await _updates_by_user(cleanup_db, list(before))
    assert after == {user_id: ids[:LIMIT] for user_id, ids in before.items()}


@pytest.mark.asyncio
async def test_cleanup_deletes_under_read_committed_on_mysql(cleanup_db):
    # Under REPEATABLE READ the delete deadlocks with the buffered subscription-update inserts (#1244)
    await _seed(cleanup_db, [LIMIT + 2], "isolation")
    async with cleanup_db() as db:
        sync_engine = db.bind.sync_engine
        dialect = db.bind.dialect.name
    levels: list[str | None] = []

    def record(conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("DELETE FROM USER_SUBSCRIPTION_UPDATES"):
            levels.append(conn.get_execution_options().get("isolation_level"))

    event.listen(sync_engine, "before_cursor_execute", record)
    try:
        await job.cleanup_user_subscription_updates()
    finally:
        event.remove(sync_engine, "before_cursor_execute", record)

    expected = "READ COMMITTED" if dialect in ("mysql", "mariadb") else None
    assert levels == [expected]
