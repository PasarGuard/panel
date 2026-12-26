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
from tests.api.helpers import auth_headers, create_admin, create_user, delete_admin, unique_name

ALL_NODES_IPS = "/api/node/online_stats/{user_id}/ip"
NODE_STATS = "/api/node/{node_id}/online_stats/{user_id}"
NODE_IPS = "/api/node/{node_id}/online_stats/{user_id}/ip"

ROUTES = [ALL_NODES_IPS, NODE_STATS, NODE_IPS]
STATS_READER_PERMISSIONS = {
    "nodes": {"stats": True},
    "users": {"read": {"scope": 2}},
    "api_keys": {"create": True},
}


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


def _login(username: str, password: str) -> str:
    response = client.post(
        "/api/admin/token", data={"username": username, "password": password, "grant_type": "password"}
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()["access_token"]


def _api_key_request_count(access_token: str, key_id: int) -> int:
    response = client.get(f"/api/api_key/{key_id}", headers=auth_headers(access_token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()["request_count"]


@pytest.fixture
def stats_reader(access_token):
    """A non-owner admin whose role grants nodes.stats and users.read on every scope."""
    role_response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("role_stats_reader"),
            "permissions": STATS_READER_PERMISSIONS,
            "limits": {},
            "features": {},
            "access": {},
        },
    )
    assert role_response.status_code == status.HTTP_201_CREATED, role_response.text
    role_id = role_response.json()["id"]

    admin = create_admin(access_token, role_id=role_id)
    admin["token"] = _login(admin["username"], admin["password"])
    try:
        yield admin
    finally:
        client.put(
            f"/api/admin/{admin['id']}",
            headers=auth_headers(access_token),
            json={"password": admin["password"], "status": "active"},
        )
        delete_admin(access_token, admin["username"])
        client.delete(f"/api/admin-role/{role_id}", headers=auth_headers(access_token))


@pytest.mark.parametrize("path", ROUTES, ids=["all-nodes-ips", "node-stats", "node-ips"])
def test_routes_refuse_a_disabled_admin(access_token, route_user, stats_reader, monkeypatch, path):
    """Disabling the admin withdraws the three read routes from its token and its API keys alike."""
    _patch_nodes(monkeypatch, {5: _node(stats=1, ips={"1.2.3.4": 1})})
    route = path.format(node_id=5, user_id=route_user["id"])
    key_response = client.post(
        "/api/api_key",
        headers=auth_headers(stats_reader["token"]),
        json={"name": unique_name("disabled_reader_key")},
    )
    assert key_response.status_code == status.HTTP_201_CREATED, key_response.text
    key = key_response.json()
    try:
        assert client.get(route, headers=auth_headers(stats_reader["token"])).status_code == status.HTTP_200_OK

        disable_response = client.put(
            f"/api/admin/{stats_reader['id']}",
            headers=auth_headers(access_token),
            # No password here: a password change alone would already invalidate the token
            json={"status": "disabled"},
        )
        assert disable_response.status_code == status.HTTP_200_OK, disable_response.text

        token_response = client.get(route, headers=auth_headers(stats_reader["token"]))
        assert token_response.status_code == status.HTTP_403_FORBIDDEN, token_response.text
        assert token_response.json()["detail"] == "your account has been disabled"

        key_route_response = client.get(route, headers={"X-Api-Key": key["api_key"]})
        assert key_route_response.status_code == status.HTTP_401_UNAUTHORIZED, key_route_response.text
        assert key_route_response.json()["detail"] == "Could not validate credentials"
    finally:
        client.delete(f"/api/api_key/{key['id']}", headers=auth_headers(access_token))


def test_routes_account_api_key_usage(access_token, route_user, stats_reader, monkeypatch):
    """Every request the three routes answer through an API key is counted against that key."""
    _patch_nodes(monkeypatch, {5: _node(stats=1, ips={"1.2.3.4": 1})})

    create_response = client.post(
        "/api/api_key",
        headers=auth_headers(stats_reader["token"]),
        json={"name": unique_name("stats_reader_key")},
    )
    assert create_response.status_code == status.HTTP_201_CREATED, create_response.text
    key = create_response.json()
    try:
        before = _api_key_request_count(access_token, key["id"])
        for path in ROUTES:
            response = client.get(
                path.format(node_id=5, user_id=route_user["id"]), headers={"X-Api-Key": key["api_key"]}
            )
            assert response.status_code == status.HTTP_200_OK, response.text
        assert _api_key_request_count(access_token, key["id"]) - before == len(ROUTES)
    finally:
        client.delete(f"/api/api_key/{key['id']}", headers=auth_headers(access_token))


@pytest.mark.parametrize("path", ROUTES, ids=["all-nodes-ips", "node-stats", "node-ips"])
def test_routes_enforce_own_user_scope_without_loading_admin_relation(access_token, route_user, monkeypatch, path):
    """An admin scoped to own users can query their own user but gets 404 for another admin's user."""
    _patch_nodes(monkeypatch, {5: _node(stats=1, ips={"1.2.3.4": 1})})

    role_response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("role_own_stats"),
            "permissions": {
                "nodes": {"stats": True},
                "users": {"read": {"scope": 1}, "create": True, "delete": {"scope": 1}},
            },
            "limits": {},
            "features": {},
            "access": {},
        },
    )
    assert role_response.status_code == status.HTTP_201_CREATED, role_response.text
    role_id = role_response.json()["id"]
    scoped_admin = create_admin(access_token, role_id=role_id)
    scoped_token = _login(scoped_admin["username"], scoped_admin["password"])
    own_user = create_user(scoped_token)
    try:
        own_response = client.get(path.format(node_id=5, user_id=own_user["id"]), headers=auth_headers(scoped_token))
        assert own_response.status_code == status.HTTP_200_OK, own_response.text

        foreign_response = client.get(
            path.format(node_id=5, user_id=route_user["id"]), headers=auth_headers(scoped_token)
        )
        assert foreign_response.status_code == status.HTTP_404_NOT_FOUND, foreign_response.text
        assert foreign_response.json()["detail"] == "User not found"
    finally:
        client.delete(f"/api/user/by-id/{own_user['id']}", headers=auth_headers(access_token))
        delete_admin(access_token, scoped_admin["username"])
        client.delete(f"/api/admin-role/{role_id}", headers=auth_headers(access_token))
