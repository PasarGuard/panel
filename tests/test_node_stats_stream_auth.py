from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.db.base import Base
from app.db.crud.api_key import create_api_key
from app.db.models import Admin, AdminRole, APIKey, APIKeyStatus
from app.models.api_key import APIKeyCreate
from app.routers import authentication, node


@pytest.mark.parametrize("change", ["permission", "expired", "disabled", "revoked", "quota", "raised", "unlimited"])
async def test_stats_stream_counts_one_request_and_rechecks_the_key(monkeypatch, change):
    raw_key = f"pg_key_{uuid4()}"
    admin = Admin(username="stats-admin", hashed_password="unused")
    admin.role = AdminRole(name="stats", permissions={"nodes": {"stats": True}})
    key = APIKey(admin_id=1, name="stats-key", key_hash="unused", api_key_trimmed="unused", max_requests=2)
    key.id = 1
    key.admin = admin
    lookup = AsyncMock(return_value=key)

    async def increment(_db, _key_id):
        key.request_count += 1
        return key.request_count

    charge = AsyncMock(side_effect=increment)
    sample = SimpleNamespace(model_dump_json=lambda: '{"cpu_usage": 10}')
    monkeypatch.setattr(authentication, "get_api_key_by_raw_key", lookup)
    monkeypatch.setattr(authentication, "increment_api_key_usage", charge)
    monkeypatch.setattr(node, "GetDB", MagicMock())
    monkeypatch.setattr(node.node_operator, "get_node_system_stats", AsyncMock(return_value=sample))
    monkeypatch.setattr(node, "_next_sample", AsyncMock(return_value=sample))

    request = Request({"type": "http", "headers": [(b"x-api-key", raw_key.encode())]})
    response = await node.stream_node_stats(1, request, token=None)
    assert await anext(response.body_iterator) == sample.model_dump_json()
    assert await anext(response.body_iterator) == sample.model_dump_json()
    assert key.request_count == 1

    # A separate request spends the last slot. Admission remains valid, but
    # every recheck below must still detect credential or permission changes.
    key.request_count = key.max_requests
    assert await anext(response.body_iterator) == sample.model_dump_json()

    if change in ("raised", "unlimited"):
        # Observe the increase, then reduce back to the original exhausted limit.
        key.max_requests = 3 if change == "raised" else None
        assert await anext(response.body_iterator) == sample.model_dump_json()
        key.max_requests = 2
    elif change == "permission":
        admin.role.permissions = {}
    elif change == "expired":
        key.expire_date = datetime.now(UTC) - timedelta(seconds=1)
    elif change == "disabled":
        key.status = APIKeyStatus.disabled
    elif change == "revoked":
        lookup.return_value = None
    else:
        key.max_requests = 1

    with pytest.raises(StopAsyncIteration):
        await anext(response.body_iterator)
    charge.assert_awaited_once()


@pytest.mark.parametrize("delete_on_limit,extend", [(False, False), (True, False), (True, True)])
async def test_last_request_stream_survives_quota_but_rejects_new_connections(monkeypatch, delete_on_limit, extend):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            admin = Admin(username="stats-admin", hashed_password="unused")
            admin.role = AdminRole(name="stats", permissions={"nodes": {"stats": True}})
            db.add(admin)
            await db.flush()
            raw, key = await create_api_key(
                db, admin.id, APIKeyCreate(name="last", max_requests=1, delete_on_limit=delete_on_limit)
            )
            await db.commit()

        sample = SimpleNamespace(model_dump_json=lambda: '{"cpu_usage": 10}')
        notify = AsyncMock()
        monkeypatch.setattr(authentication, "notify_delete_api_key", notify)
        monkeypatch.setattr(node, "GetDB", sessions)
        monkeypatch.setattr(node.node_operator, "get_node_system_stats", AsyncMock(return_value=sample))
        monkeypatch.setattr(node, "_next_sample", AsyncMock(return_value=sample))
        request = Request({"type": "http", "headers": [(b"x-api-key", raw.encode())]})
        response = await node.stream_node_stats(1, request, token=None)
        events = response.body_iterator
        assert await anext(events) == sample.model_dump_json()
        with pytest.raises(HTTPException) as exc:
            await node.stream_node_stats(1, request, token=None)
        assert exc.value.status_code == 401
        assert await anext(events) == sample.model_dump_json()
        async with sessions() as db:
            current = await db.get(APIKey, key.id)
            assert current.request_count == 1
            if extend:
                current.max_requests = 10
                await db.commit()
        await events.aclose()
        if response.background:
            await response.background()
        async with sessions() as db:
            current = await db.get(APIKey, key.id)
            if delete_on_limit and not extend:
                assert current is None
                notify.assert_awaited_once()
            else:
                assert current.request_count == 1
                notify.assert_not_awaited()
    finally:
        await engine.dispose()
