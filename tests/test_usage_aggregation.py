import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.models import Admin, Group, ProxyInbound, User, UserStatus
from app.jobs import record_usages as jobs
from app.node.user import core_users
from tests.test_record_usages import DummyNode, _patch_record_node_usage, session_factory  # noqa: F401


@pytest.mark.asyncio
async def test_admin_usage_dense_and_sparse_batches(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                User.__table__.insert(),
                [
                    {"id": uid, "username": f"user{uid}", "admin_id": owner, "created_at": datetime.now(UTC)}
                    for uid, owner in enumerate([10, 20, None, 10, 20, 20], start=1)
                ],
            )
        monkeypatch.setattr(jobs, "GetDB", async_sessionmaker(engine))
        monkeypatch.setattr(jobs, "USER_ADMIN_LOOKUP_BATCH_SIZE", 3)
        # The first batch is contiguous. User 5 is silent and user 9 is missing.
        samples = [(6, 7), ("1", 2), (9, 100), (1, 4), (3, 8), (4, -1), (2, 3)]
        totals, valid = await jobs.calculate_admin_usage([{"uid": uid, "value": n} for uid, n in samples])
        assert totals == {10: 5, 20: 10}
        assert valid == {1, 2, 3, 4, 6}
        assert await jobs.calculate_admin_usage([]) == ({}, set())
    finally:
        await engine.dispose()


def test_history_rounds_each_sample_and_cancels_within_node():
    now = datetime.now(UTC)
    reports = {
        1: [{"uid": "1", "value": 3}, {"uid": 1, "value": 3}, {"uid": 2, "value": 1}],
        2: [{"uid": 1, "value": 4}, {"uid": 2, "value": 5}, {"uid": 2, "value": -5}],
    }
    assert jobs._prepare_node_user_usage_params(reports, {1: 0.5}, now) == [
        {"uid": 1, "node_id": 1, "value": 2, "created_at": now},
        {"uid": 1, "node_id": 2, "value": 4, "created_at": now},
    ]


@pytest.mark.asyncio
async def test_refresh_shared_groups_and_disabled_memberships(session_factory):  # noqa: F811
    async with session_factory() as db:
        shared = ProxyInbound(tag="shared")
        first = Group(name="first", inbounds=[shared, ProxyInbound(tag="exclusive")])
        second = Group(name="second", inbounds=[shared])
        disabled = Group(name="disabled", is_disabled=True, inbounds=[ProxyInbound(tag="hidden")])
        users = [User(username=f"refresh{i}") for i in range(4)]
        users[0].groups = [first, second, disabled]
        users[1].groups = [second]
        users[2].groups = [disabled]
        users[3].groups = [first]
        users[3].status = UserStatus.disabled
        db.add_all(users)
        await db.commit()
        ids = [u.id for u in users]
        payload = await core_users(db, user_ids=ids)
        assert {int(p.email): sorted(p.inbounds) for p in payload} == {
            ids[0]: ["exclusive", "shared"],
            ids[1]: ["shared"],
        }
        filtered = await core_users(db, user_ids=ids, inbound_tags=["exclusive"])
        assert [(int(p.email), list(p.inbounds)) for p in filtered] == [(ids[0], ["exclusive"])]


@pytest.mark.asyncio
async def test_combined_traffic_throttles_timestamp_without_losing_deltas(session_factory):  # noqa: F811
    async with session_factory() as db:
        user = User(username="combined")
        db.add(user)
        await db.commit()
        uid = user.id
        if db.bind.dialect.name != "postgresql" and not jobs._mysql_json_updates_available():
            pytest.skip("combined traffic update requires PostgreSQL or MySQL 8")
    start = datetime.now(UTC).replace(microsecond=0)
    for tick, seconds in enumerate((0, 30, 60), 1):
        await jobs.update_users_traffic(
            [{"uid": uid, "value": 2}, {"uid": uid, "value": 3}],
            online_at=start + timedelta(seconds=seconds),
        )
        async with session_factory() as db:
            saved = await db.get(User, uid)
            assert saved.used_traffic == 5 * tick
            assert saved.online_at.replace(tzinfo=UTC) == start + timedelta(seconds=60 if seconds == 60 else 0)


async def _create_users(session_factory, count, **fields):  # noqa: F811
    async with session_factory() as db:
        users = [User(username=f"traffic{i}", **fields) for i in range(count)]
        db.add_all(users)
        await db.commit()
        return [user.id for user in users]


async def _saved_users(session_factory, ids):  # noqa: F811
    async with session_factory() as db:
        rows = await db.execute(select(User.id, User.used_traffic, User.online_at).where(User.id.in_(ids)))
        return {row.id: (row.used_traffic, row.online_at) for row in rows}


@pytest.mark.asyncio
async def test_failed_timestamp_write_keeps_traffic_and_reports_untouched_users(monkeypatch, session_factory):  # noqa: F811
    ids = await _create_users(session_factory, 3)
    monkeypatch.setattr(jobs, "MYSQL_JSON_BATCH_SIZE", 2)
    real_execute = jobs.safe_execute
    failures = []

    async def fail_first_timestamp_write(stmt, params=None, **kwargs):
        if not failures and "online_at" in str(stmt):
            failures.append(stmt)
            return await real_execute(text("UPDATE users SET online_at = missing_timestamp_column"), **kwargs)
        return await real_execute(stmt, params, **kwargs)

    monkeypatch.setattr(jobs, "safe_execute", fail_first_timestamp_write)
    now = datetime.now(UTC).replace(microsecond=0)
    samples = [{"uid": uid, "value": 7} for uid in ids] + [{"uid": ids[0], "value": 3}]
    untouched = await jobs.update_users_traffic(samples, online_at=now)

    combined = jobs.engine.dialect.name == "postgresql" or jobs._mysql_json_updates_available()
    # Only MySQL splits users into batches. Its second batch keeps the combined write.
    expected = ids[:2] if jobs.engine.dialect.name == "mysql" and combined else ids
    assert sorted(untouched) == expected
    saved = await _saved_users(session_factory, ids)
    assert {uid: traffic for uid, (traffic, _) in saved.items()} == {ids[0]: 10, ids[1]: 7, ids[2]: 7}
    assert [uid for uid, (_, online_at) in saved.items() if online_at is not None] == sorted(set(ids) - set(expected))

    monkeypatch.setattr(jobs, "safe_execute", real_execute)
    await jobs.touch_users_online_at(untouched, now)
    saved = await _saved_users(session_factory, ids)
    assert all(online_at.replace(tzinfo=UTC) == now for _, online_at in saved.values())
    assert {uid: traffic for uid, (traffic, _) in saved.items()} == {ids[0]: 10, ids[1]: 7, ids[2]: 7}


@pytest.mark.asyncio
async def test_lost_connection_during_combined_write_does_not_replay_traffic(monkeypatch, session_factory):  # noqa: F811
    if jobs.engine.dialect.name != "postgresql" and not jobs._mysql_json_updates_available():
        pytest.skip("combined traffic update requires PostgreSQL or MySQL 8")
    ids = await _create_users(session_factory, 1)
    real_execute = jobs.safe_execute
    calls = []

    async def commit_then_lose_connection(stmt, params=None, **kwargs):
        calls.append(stmt)
        await real_execute(stmt, params, **kwargs)
        raise OperationalError("COMMIT", {}, Exception("connection lost"), connection_invalidated=True)

    monkeypatch.setattr(jobs, "safe_execute", commit_then_lose_connection)
    with pytest.raises(OperationalError):
        await jobs.update_users_traffic([{"uid": ids[0], "value": 7}], online_at=datetime.now(UTC))
    assert len(calls) == 1
    assert (await _saved_users(session_factory, ids))[ids[0]][0] == 7


@pytest.mark.asyncio
async def test_concurrent_overlapping_traffic_writes_count_every_delta(monkeypatch, session_factory):  # noqa: F811
    if jobs.engine.dialect.name == "sqlite":
        pytest.skip("SQLite serializes writers and drops a write that stays locked")
    ids = await _create_users(session_factory, 9)
    # Small batches put the overlapping users on different batch boundaries.
    monkeypatch.setattr(jobs, "MYSQL_JSON_BATCH_SIZE", 2)
    now = datetime.now(UTC).replace(microsecond=0)
    writers = [
        [{"uid": uid, "value": writer + 1} for uid in (ids if writer % 2 else reversed(ids))] for writer in range(6)
    ]
    results = await asyncio.gather(*(jobs.update_users_traffic(samples, online_at=now) for samples in writers))
    combined = jobs.engine.dialect.name == "postgresql" or jobs._mysql_json_updates_available()
    assert all((result == []) is combined for result in results)
    if not combined:
        # Engines without the combined write leave timestamps to the caller.
        await jobs.touch_users_online_at(ids, now)
    saved = await _saved_users(session_factory, ids)
    assert {traffic for traffic, _ in saved.values()} == {sum(range(1, 7))}
    assert all(online_at.replace(tzinfo=UTC) == now for _, online_at in saved.values())


@pytest.mark.asyncio
async def test_mysql_admin_increments_span_batches(monkeypatch, session_factory):  # noqa: F811
    async with session_factory() as db:
        admins = [Admin(username=f"batch-admin{i}", hashed_password="secret", role_id=3) for i in range(5)]
        db.add_all(admins)
        await db.flush()
        admin_ids = [admin.id for admin in admins]
        users = [User(username=f"owned{i}", admin_id=admin_ids[i % 5]) for i in range(10)]
        users.append(User(username="unowned"))
        db.add_all(users)
        await db.commit()
        user_ids = [user.id for user in users]

    monkeypatch.setattr(jobs, "MYSQL_JSON_BATCH_SIZE", 2)
    monkeypatch.setattr(jobs, "enforce_admin_limits_now", AsyncMock())
    monkeypatch.setattr(jobs.node_manager, "get_healthy_nodes", AsyncMock(return_value=[(1, DummyNode(1))]))
    stats = [{"uid": str(uid), "value": index + 1} for index, uid in enumerate(user_ids)]
    stats.append({"uid": str(max(user_ids) + 1000), "value": 999})  # deleted user
    monkeypatch.setattr(jobs, "get_users_stats", AsyncMock(return_value=stats))
    _patch_record_node_usage(monkeypatch, False)

    await jobs.record_user_usages()

    async with session_factory() as db:
        totals = dict((await db.execute(select(Admin.id, Admin.used_traffic).where(Admin.id.in_(admin_ids)))).all())
    expected = {aid: 0 for aid in admin_ids}
    for index in range(10):
        expected[admin_ids[index % 5]] += index + 1
    assert totals == expected
    saved = await _saved_users(session_factory, user_ids)
    assert [saved[uid][0] for uid in user_ids] == list(range(1, 12))
