"""Route-level tests for the per-user online stats and IP list endpoints (#1195).

The companion module `test_node_user_ip_overhead.py` pins the query overhead of the
operation layer. These tests go through HTTP so the response bodies, node ids, 404s
and the partial-failure behaviour of the all-nodes route stay visible end to end.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import status
from PasarGuardNodeBridge import NodeAPIError

from tests.api import client
from tests.api.helpers import auth_headers, create_user

ALL_NODES_IPS = "/api/node/online_stats/{user_id}/ip"
NODE_STATS = "/api/node/{node_id}/online_stats/{user_id}"
NODE_IPS = "/api/node/{node_id}/online_stats/{user_id}/ip"


def _node(stats: int = 0, ips: dict[str, int] | None = None, error: Exception | None = None):
    ip_list = AsyncMock(return_value=SimpleNamespace(ips=ips if ips is not None else {}))
    if error is not None:
        ip_list = AsyncMock(side_effect=error)
    return SimpleNamespace(
        get_user_online_stats=AsyncMock(return_value=SimpleNamespace(value=stats)),
        get_user_online_ip_list=ip_list,
    )


def _patch_nodes(monkeypatch, nodes: dict[int, SimpleNamespace]) -> None:
    """Replace the node manager: healthy nodes are exactly the keys, the rest of the ids are absent."""
    monkeypatch.setattr(
        "app.operation.node.node_manager",
        SimpleNamespace(
            get_node=AsyncMock(side_effect=lambda node_id: nodes.get(node_id)),
            get_healthy_nodes=AsyncMock(return_value=list(nodes.items())),
        ),
    )


@pytest.fixture
def route_user(access_token):
    user = create_user(access_token)
    yield user
    client.delete(f"/api/user/by-id/{user['id']}", headers=auth_headers(access_token))


def test_all_nodes_ip_route_returns_each_healthy_node_map(access_token, route_user, monkeypatch):
    _patch_nodes(
        monkeypatch,
        {3: _node(ips={"1.2.3.4": 2}), 9: _node(ips={"5.6.7.8": 5, "1.2.3.4": 1})},
    )

    response = client.get(ALL_NODES_IPS.format(user_id=route_user["id"]), headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json() == {
        "nodes": {
            "3": {"ips": {"1.2.3.4": 2}},
            "9": {"ips": {"5.6.7.8": 5, "1.2.3.4": 1}},
        }
    }


def test_all_nodes_ip_route_skips_a_failing_node(access_token, route_user, monkeypatch):
    _patch_nodes(
        monkeypatch,
        {3: _node(ips={"1.2.3.4": 2}), 9: _node(error=NodeAPIError(500, "node exploded"))},
    )

    response = client.get(ALL_NODES_IPS.format(user_id=route_user["id"]), headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json() == {"nodes": {"3": {"ips": {"1.2.3.4": 2}}}}


def test_all_nodes_ip_route_hides_offline_users_as_empty_maps(access_token, route_user, monkeypatch):
    _patch_nodes(monkeypatch, {3: _node(), 9: _node()})

    response = client.get(ALL_NODES_IPS.format(user_id=route_user["id"]), headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json() == {"nodes": {"3": {"ips": {}}, "9": {"ips": {}}}}


def test_node_ip_route_returns_the_node_map(access_token, route_user, monkeypatch):
    _patch_nodes(monkeypatch, {5: _node(ips={"1.2.3.4": 2})})

    response = client.get(NODE_IPS.format(node_id=5, user_id=route_user["id"]), headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json() == {"ips": {"1.2.3.4": 2}}


def test_node_stats_route_returns_the_node_count(access_token, route_user, monkeypatch):
    _patch_nodes(monkeypatch, {5: _node(stats=2)})

    response = client.get(NODE_STATS.format(node_id=5, user_id=route_user["id"]), headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json() == {"5": 2}


@pytest.mark.parametrize("path", [ALL_NODES_IPS, NODE_STATS, NODE_IPS], ids=["all-nodes-ips", "node-stats", "node-ips"])
def test_routes_answer_404_for_a_missing_user(access_token, monkeypatch, path):
    _patch_nodes(monkeypatch, {5: _node(stats=2, ips={"1.2.3.4": 2})})

    response = client.get(path.format(node_id=5, user_id=999999), headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.text
    assert response.json()["detail"] == "User not found"


@pytest.mark.parametrize(
    ("path", "detail"),
    [
        pytest.param(NODE_STATS, "Node not found", id="node-stats"),
        pytest.param(NODE_IPS, "Node unavailable or user not found", id="node-ips"),
    ],
)
def test_per_node_routes_answer_404_for_a_missing_node(access_token, route_user, monkeypatch, path, detail):
    _patch_nodes(monkeypatch, {})

    response = client.get(path.format(node_id=404404, user_id=route_user["id"]), headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.text
    assert response.json()["detail"] == detail
