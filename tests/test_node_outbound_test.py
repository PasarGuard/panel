"""Live outbound tests: the endpoint, and the way from the API process through the node worker to the bridge."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PasarGuardNodeBridge import NodeAPIError

from app.models.admin import AdminDetails
from app.models.stats import NodeOutboundTestRequest
from app.node.worker import NodeWorkerService
from app.operation import OperatorType, node as node_operation
from app.operation.node import NodeOperation
from app.routers import node as node_router
from app.routers.authentication import get_current

OUTBOUNDS = [{"tag": "proxy", "protocol": "socks", "settings": {"address": "192.0.2.1", "port": 1080}}]
RESULT = {
    "tag": "proxy",
    "success": True,
    "error": "",
    "mode": "real",
    "delay": 61,
    "tls_delay": 20,
    "first_byte_delay": 60,
    "http_status": 204,
    "exit_ip": "",
    "exit_country": "",
}


@pytest.fixture
def node(monkeypatch):
    response = SimpleNamespace(results=[SimpleNamespace(**RESULT)])
    node = SimpleNamespace(test_outbounds=AsyncMock(return_value=response))
    monkeypatch.setattr(node_operation.node_manager, "get_node", AsyncMock(return_value=node))
    return node


async def test_request_and_results_survive_the_trip_through_the_node_worker(monkeypatch, node):
    worker = NodeWorkerService()
    rpc_timeouts = []

    async def rpc(action, payload, timeout=None):
        rpc_timeouts.append(timeout)
        data = await worker._dispatch_rpc(action, json.loads(json.dumps(payload)))
        return json.loads(json.dumps(data))

    monkeypatch.setattr(node_operation.node_nats_client, "request", rpc)
    request = NodeOutboundTestRequest(
        outbounds=OUTBOUNDS, tags=["proxy"], mode="real", dns={"servers": ["1.1.1.1"]}, timeout=7
    )
    response = await NodeOperation(OperatorType.API)._test_outbounds_remote(3, request)

    assert response.model_dump() == {"results": [RESULT]}
    node.test_outbounds.assert_awaited_once_with(
        outbounds=json.dumps(OUTBOUNDS),
        tags=["proxy"],
        mode="real",
        url="https://www.google.com/generate_204",
        dns=json.dumps({"servers": ["1.1.1.1"]}),
        test_timeout=7,
    )
    # The bridge waits for the node for the test timeout plus 20 s, and the worker has to answer after that.
    assert rpc_timeouts[0] > 7 + 20


@pytest.mark.parametrize(
    ("error", "code", "detail"),
    [
        (NodeAPIError(404, "HTTP error: 404 page not found"), 501, "This node is too old"),
        (
            NodeAPIError(501, "unknown method TestOutbounds for service service.NodeService"),
            501,
            "This node is too old",
        ),
        (NodeAPIError(501, "outbound tests are only supported by the xray backend"), 501, "only supported by the xray"),
        (NodeAPIError(-1, "Request timed out"), 408, "Request timed out"),
    ],
)
async def test_failed_call_says_why(node, error, code, detail):
    node.test_outbounds.side_effect = error
    request = NodeOutboundTestRequest(outbounds=OUTBOUNDS, tags=["proxy"])
    with pytest.raises(HTTPException) as exc:
        await NodeOperation(OperatorType.API)._test_outbounds_local(3, request)
    assert exc.value.status_code == code
    assert detail in exc.value.detail


@pytest.fixture
def post_as(node):
    """Call the endpoint as an admin whose role has the given permissions."""
    app = FastAPI()
    app.include_router(node_router.router)

    def post(permissions: dict, **changes):
        role = {"is_owner": False, "permissions": permissions, "limits": {}, "features": {}, "access": {}}
        app.dependency_overrides[get_current] = lambda: AdminDetails(id=1, username="tester", role=role)
        body = {"outbounds": OUTBOUNDS, "tags": ["proxy"], **changes}
        return TestClient(app).post("/api/node/3/outbounds_test", json=body)

    return post


NODE_STATS_AND_CORE_UPDATE = {"nodes": {"stats": True}, "cores": {"update": True}}


def test_endpoint_returns_the_results(post_as, node):
    response = post_as(NODE_STATS_AND_CORE_UPDATE)
    assert response.status_code == 200, response.text
    assert response.json() == {"results": [RESULT]}
    assert node.test_outbounds.await_args.kwargs["mode"] == "http"


@pytest.mark.parametrize("permissions", [{"nodes": {"stats": True}}, {"cores": {"update": True}}])
def test_endpoint_needs_node_stats_and_core_update(post_as, node, permissions):
    assert post_as(permissions).status_code == 403
    node.test_outbounds.assert_not_awaited()


@pytest.mark.parametrize(
    "changes",
    [
        {"tags": []},
        {"tags": ["proxy"] * 17},
        {"mode": "ping"},
        {"url": "file:///etc/passwd"},
        {"url": "example.com"},
        {"timeout": 0},
        {"timeout": 31},
    ],
)
def test_endpoint_rejects_invalid_requests(post_as, node, changes):
    assert post_as(NODE_STATS_AND_CORE_UPDATE, **changes).status_code == 422
    node.test_outbounds.assert_not_awaited()
