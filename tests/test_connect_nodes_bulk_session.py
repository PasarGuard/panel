"""Bulk connect: status writes must not roll back the caller's session (#1243 review)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.db.models import CoreType, NodeStatus
from app.operation import node as node_module
from app.operation.node import NodeOperation


@pytest.mark.asyncio
async def test_bulk_connect_writes_status_on_its_own_session(monkeypatch):
    caller_db = object()
    status_db = object()
    sessions_used = []

    class FakeGetDB:
        async def __aenter__(self):
            return status_db

        async def __aexit__(self, *exc_info):
            return False

    async def fake_bulk_update(db, updates):
        sessions_used.append(db)

    async def fake_connect_node(self, db_node, core, users, *, force_start=False, stop_first=True):
        return {
            "node_id": db_node.id,
            "status": NodeStatus.connected,
            "message": "",
            "xray_version": "1.8.0",
            "node_version": "0.1.0",
            "old_status": NodeStatus.connected,
        }

    monkeypatch.setattr(node_module, "GetDB", FakeGetDB)
    monkeypatch.setattr(node_module, "bulk_update_node_status", fake_bulk_update)
    monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
    monkeypatch.setattr(
        NodeOperation,
        "_get_core_users_map",
        AsyncMock(return_value=({1: SimpleNamespace(type=CoreType.xray)}, {1: []})),
    )
    monkeypatch.setattr(NodeOperation, "connect_node", fake_connect_node)

    op = object.__new__(NodeOperation)
    node = SimpleNamespace(id=1, name="n1", status=NodeStatus.connected, core_config_id=1)

    await op._connect_nodes_bulk_local(caller_db, [node])

    assert sessions_used == [status_db]
