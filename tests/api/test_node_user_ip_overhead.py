"""The routes load the user and check access, so the per-node lookups behind them must not query it again."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from app.operation import OperatorType
from app.operation.node import NodeOperation
from tests.api import TestSession, engine


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "arguments"),
    [
        ("_get_user_online_stats_local", {"node_id": 7}),
        ("_get_user_ip_list_local", {"node_id": 7}),
        ("_get_user_ip_list_all_local", {}),
    ],
)
async def test_local_user_lookups_run_no_queries(method_name, arguments, monkeypatch):
    node = SimpleNamespace(
        get_user_online_stats=AsyncMock(return_value=SimpleNamespace(value=2)),
        get_user_online_ip_list=AsyncMock(return_value=SimpleNamespace(ips={"1.2.3.4": 2})),
    )
    manager = SimpleNamespace(
        get_node=AsyncMock(return_value=node), get_healthy_nodes=AsyncMock(return_value=[(7, node)])
    )
    monkeypatch.setattr("app.operation.node.node_manager", manager)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        async with TestSession() as db:
            operator = NodeOperation(operator_type=OperatorType.API)
            result = await getattr(operator, method_name)(db=db, user_id=42, **arguments)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert result
    assert statements == []
    calls = node.get_user_online_stats.await_args_list + node.get_user_online_ip_list.await_args_list
    assert [call.kwargs["email"] for call in calls] == ["42"]
