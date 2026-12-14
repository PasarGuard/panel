from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from starlette.requests import Request

from app.db.models import Admin, AdminRole, APIKey, APIKeyStatus
from app.routers import authentication, node


@pytest.mark.parametrize("change", ["permission", "expired", "disabled", "revoked", "quota"])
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

    if change == "permission":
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
