"""Split roles: a restart nobody received and a failed user sync reach the caller."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nats.errors
import pytest
from fastapi import HTTPException

from app.nats.node_rpc import NodeNatsClient, NodeWorkerUnavailableError
from app.node.worker import NodeWorkerService
from app.operation import OperationError, OperatorType, node as node_operation_module
from app.operation.node import NodeOperation


def _client(monkeypatch, request):
    client = NodeNatsClient()
    monkeypatch.setattr(client, "_get_client", AsyncMock(return_value=SimpleNamespace(request=request)))
    return client


async def test_command_without_a_node_worker_fails(monkeypatch):
    client = _client(monkeypatch, AsyncMock(side_effect=nats.errors.NoRespondersError()))
    with pytest.raises(NodeWorkerUnavailableError) as raised:
        await client.send("connect_node", {"node_id": 1})
    assert raised.value.code == 503


async def test_command_without_a_receipt_counts_as_sent(monkeypatch):
    # A busy worker, or one of a version that sends no receipts, has the command
    await _client(monkeypatch, AsyncMock(side_effect=nats.errors.TimeoutError())).send("connect_node", {"node_id": 1})


@pytest.mark.parametrize("force_start", [True, False])
async def test_only_a_requested_restart_fails_without_a_node_worker(monkeypatch, force_start):
    send = AsyncMock(side_effect=NodeWorkerUnavailableError("No node worker is running"))
    monkeypatch.setattr(node_operation_module.node_nats_client, "send", send)
    operation = NodeOperation(OperatorType.API)
    if force_start:
        with pytest.raises(HTTPException) as raised:
            await operation._connect_single_node_remote(None, 1, force_start=True)
        assert raised.value.status_code == 503
    else:
        await operation._connect_single_node_remote(None, 1)


async def test_worker_confirms_a_command_before_it_runs():
    worker = NodeWorkerService()
    started, finish = asyncio.Event(), asyncio.Event()

    async def _handler(data):
        started.set()
        await finish.wait()

    worker.register_command_handler("connect_node", _handler)
    message = SimpleNamespace(
        data=json.dumps({"action": "connect_node", "payload": {}}).encode(), reply="inbox", respond=AsyncMock()
    )
    await worker._handle_command(message)
    await asyncio.wait_for(started.wait(), 1)
    finish.set()

    message.respond.assert_awaited_once()


async def test_worker_removes_the_shared_state_of_a_deleted_node(monkeypatch):
    worker = NodeWorkerService()
    remove = AsyncMock()
    monkeypatch.setattr(worker._node_operator, "_remove_node_impl", remove)
    await worker._remove_node({"node_id": 5})
    remove.assert_awaited_once_with(5)


async def test_sync_error_keeps_its_code_on_the_way_to_the_api(monkeypatch):
    worker = NodeWorkerService()
    worker.register_rpc_handler("sync_node_users", AsyncMock(side_effect=OperationError("Node is not connected", 406)))
    message = SimpleNamespace(respond=AsyncMock())
    await worker._run_rpc(message, "sync_node_users", {})
    answer = json.loads(message.respond.await_args.args[0])
    assert (answer["code"], answer["error"]) == (406, "Node is not connected")


@pytest.mark.parametrize(("error", "code"), [(nats.errors.NoRespondersError(), 503), (nats.errors.TimeoutError(), 504)])
async def test_unanswered_sync_is_an_error(monkeypatch, error, code):
    monkeypatch.setattr(node_operation_module.node_nats_client, "request", AsyncMock(side_effect=error))
    operation = NodeOperation(OperatorType.API)
    monkeypatch.setattr(operation, "get_validated_node", AsyncMock())
    with pytest.raises(HTTPException) as raised:
        await operation._sync_node_users_remote(None, 1, True)
    assert raised.value.status_code == code
