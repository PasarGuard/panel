from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.models import Group, ProxyInbound, User, UserStatus
from app.jobs import record_usages as jobs
from app.node.user import core_users
from tests.test_record_usages import session_factory  # noqa: F401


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
