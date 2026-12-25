"""Split roles: a restart nobody received and a failed user sync reach the caller."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nats.errors
import pytest
from fastapi import HTTPException

from app.nats.node_rpc import NodeNatsClient, NodeWorkerUnavailableError, node_sync_subject
from app.node.worker import NodeWorkerService
from app.operation import OperationError, OperatorType, node as node_operation_module
from app.operation.node import NodeOperation
from app.routers import core as core_router
from config import nats_settings
from tests.api import client
from tests.api.helpers import auth_headers, create_core, unique_name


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


@pytest.fixture
def without_worker(monkeypatch):
    """An API-only process whose node worker is not running."""
    send = AsyncMock(side_effect=NodeWorkerUnavailableError("No node worker is running"))
    monkeypatch.setattr(node_operation_module.node_nats_client, "send", send)

    def use(operation: NodeOperation) -> NodeOperation:
        monkeypatch.setattr(operation, "_connect_single_impl", operation._connect_single_node_remote)
        monkeypatch.setattr(operation, "_connect_bulk_impl", operation._connect_nodes_bulk_remote)
        monkeypatch.setattr(operation, "_restart_all_impl", operation._restart_all_nodes_remote)
        return operation

    use.send = send
    return use


async def test_requested_restarts_fail_without_a_node_worker(without_worker, monkeypatch):
    operation = without_worker(NodeOperation(OperatorType.API))
    nodes = [SimpleNamespace(id=1, name="n")]
    monkeypatch.setattr(operation, "_get_validated_nodes", AsyncMock(return_value=nodes))
    admin = SimpleNamespace(username="a")
    for restart in (
        operation.restart_node(None, 1, admin),
        operation.restart_all_node(None, admin),
        operation.bulk_restart_nodes(None, SimpleNamespace(ids=[1]), admin),
    ):
        with pytest.raises(HTTPException) as raised:
            await restart
        assert raised.value.status_code == 503


async def test_starts_after_a_saved_change_only_log_without_a_node_worker(without_worker):
    operation = without_worker(NodeOperation(OperatorType.API))
    admin = SimpleNamespace(username="a")
    await operation.connect_single_node(None, 1)
    await operation._connect_single_node_background(1, force_start=True)
    await operation.connect_nodes_bulk(None, [SimpleNamespace(id=1)], force_start=True)
    await operation.restart_all_node(None, admin, after_save=True)
    assert without_worker.send.await_count == 4


def test_saved_core_answers_success_without_a_node_worker(access_token, without_worker):
    without_worker(core_router.node_operator)
    core = create_core(access_token)
    headers = auth_headers(access_token)
    body = {**{key: core[key] for key in ("config", "exclude_inbound_tags", "fallbacks_inbound_tags")}}
    saved = client.put(
        f"/api/core/{core['id']}",
        params={"restart_nodes": True},
        json={**body, "name": unique_name("saved_core")},
        headers=headers,
    )
    assert saved.status_code == 200
    without_worker.send.assert_awaited_once()

    explicit = client.post(f"/api/core/{core['id']}/restart", headers=headers)
    assert explicit.status_code == 503

    deleted = client.delete(f"/api/core/{core['id']}", params={"restart_nodes": True}, headers=headers)
    assert deleted.status_code == 204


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
    monkeypatch.setattr(worker, "_sync_node_users", AsyncMock(side_effect=OperationError("Node is not connected", 406)))
    message = SimpleNamespace(data=b'{"action": "sync_node_users", "payload": {}}', respond=AsyncMock())
    await worker._run_sync(message)
    answer = json.loads(message.respond.await_args.args[0])
    assert (answer["code"], answer["error"]) == (406, "Node is not connected")


async def test_each_sync_goes_to_one_worker_outside_of_the_rpc_subject(monkeypatch):
    connection = SimpleNamespace(subscribe=AsyncMock())
    monkeypatch.setattr("app.nats.rpc_service.create_nats_client", AsyncMock(return_value=connection))
    await NodeWorkerService().start()
    groups = {call.args[0]: call.kwargs.get("queue") for call in connection.subscribe.await_args_list}
    # Workers of older versions listen on the other two subjects and would answer "Unknown action"
    assert groups == {
        nats_settings.node_rpc_subject: None,
        nats_settings.node_command_subject: None,
        node_sync_subject(): "node-workers",
    }

    request = AsyncMock(side_effect=nats.errors.TimeoutError())
    client = _client(monkeypatch, request)
    with pytest.raises(TimeoutError):
        await client.request("sync_node_users", {}, subject=node_sync_subject())
    assert request.await_args.args[0] == node_sync_subject()


@pytest.mark.parametrize(("error", "code"), [(nats.errors.NoRespondersError(), 503), (nats.errors.TimeoutError(), 504)])
async def test_unanswered_sync_is_an_error(monkeypatch, error, code):
    monkeypatch.setattr(node_operation_module.node_nats_client, "request", AsyncMock(side_effect=error))
    operation = NodeOperation(OperatorType.API)
    monkeypatch.setattr(operation, "get_validated_node", AsyncMock())
    with pytest.raises(HTTPException) as raised:
        await operation._sync_node_users_remote(None, 1, True)
    assert raised.value.status_code == code


async def test_sync_answer_does_not_carry_the_node(monkeypatch):
    # A node holds its API key; the API reads the node from the database instead
    worker = NodeWorkerService()
    node = SimpleNamespace(model_dump=lambda **_: {"api_key": "secret"})
    monkeypatch.setattr("app.node.worker.core_manager", AsyncMock())
    monkeypatch.setattr(worker, "_node_operator", SimpleNamespace(sync_node_users=AsyncMock(return_value=node)))
    message = SimpleNamespace(data=b'{"action": "sync_node_users", "payload": {"node_id": 1}}', respond=AsyncMock())
    await worker._run_sync(message)
    assert json.loads(message.respond.await_args.args[0]) == {"ok": True, "data": None}

    monkeypatch.setattr(node_operation_module.node_nats_client, "request", AsyncMock(return_value=None))
    operation = NodeOperation(OperatorType.API)
    monkeypatch.setattr(operation, "get_validated_node", AsyncMock(side_effect=["before", "after"]))
    monkeypatch.setattr(node_operation_module.NodeResponse, "model_validate", staticmethod(lambda value: value))
    assert await operation._sync_node_users_remote(None, 1, True) == "after"
