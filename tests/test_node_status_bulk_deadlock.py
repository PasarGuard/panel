"""bulk_update_node_status: stable row order and deadlock retry (#1243)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import DBAPIError, OperationalError

from app.db.crud import node as node_crud_module
from app.db.models import NodeStatus


class _PostgresDeadlock(Exception):
    sqlstate = "40P01"


DEADLOCKS = {
    "mysql": OperationalError("statement", {}, OSError(1213, "Deadlock found when trying to get lock")),
    "postgresql": DBAPIError("statement", {}, _PostgresDeadlock("could not finish")),
}


@pytest.mark.asyncio
async def test_bulk_update_node_status_sorts_by_node_id():
    execute = AsyncMock()
    db = SimpleNamespace(connection=AsyncMock(return_value=SimpleNamespace(execute=execute)), commit=AsyncMock())
    updates = [
        {"node_id": 5, "status": NodeStatus.connected, "message": "", "xray_version": "1", "node_version": "2"},
        {"node_id": 1, "status": NodeStatus.error, "message": "down", "xray_version": "1", "node_version": "2"},
    ]

    await node_crud_module.bulk_update_node_status(db, updates)

    params = execute.await_args.args[1]
    assert [row["node_id"] for row in params] == [1, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", DEADLOCKS)
async def test_bulk_update_node_status_retries_on_a_deadlock(dialect):
    execute = AsyncMock(side_effect=[DEADLOCKS[dialect], None])
    db = SimpleNamespace(
        connection=AsyncMock(return_value=SimpleNamespace(execute=execute)),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    updates = [
        {"node_id": 1, "status": NodeStatus.connected, "message": "", "xray_version": "1", "node_version": "2"},
    ]

    await node_crud_module.bulk_update_node_status(db, updates)

    assert execute.await_count == 2
    db.rollback.assert_awaited_once()
    db.commit.assert_awaited_once()
