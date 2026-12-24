"""API tests for the shared free-subscription pool."""

from __future__ import annotations

import pytest
from fastapi import status

from app.agent import net
from tests.api import client
from tests.api.helpers import auth_headers, create_admin, unique_name

VLESS_A = "vless://11111111-2222-3333-4444-555555555555@a.example.com:443?type=tcp&security=reality#a"
VLESS_B = "vless://99999999-8888-7777-6666-555555555555@b.example.com:8443?type=ws#b"
HY2_A = "hysteria2://pass@c.example.com:8443?sni=c.example.com#c"
PRIVATE = "vless://11111111-2222-3333-4444-555555555555@127.0.0.1:443#local"


def _login(username: str, password: str) -> str:
    response = client.post(
        "/api/admin/token",
        data={"username": username, "password": password, "grant_type": "password"},
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()["access_token"]


@pytest.fixture
def operator_token(access_token: str) -> str:
    admin = create_admin(access_token)
    return _login(admin["username"], admin["password"])


@pytest.fixture
def fake_fetch(monkeypatch: pytest.MonkeyPatch):
    """Serve a fixed subscription body instead of hitting the network."""

    body = f"# shared\n{VLESS_A}\n{VLESS_A}\n{VLESS_B}\n{HY2_A}\n{PRIVATE}\n"

    async def _fetch_text(url: str, *, max_bytes: int = 0, **kwargs) -> str:
        return body

    monkeypatch.setattr(net, "fetch_text", _fetch_text)
    return body


def test_builtin_sources_are_seeded(access_token: str) -> None:
    response = client.get("/api/agent/shared-subs/sources", headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK
    sources = response.json()
    builtins = [source for source in sources if source["builtin"]]
    assert len(builtins) >= 5
    assert all(source["interval_minutes"] > 0 for source in builtins)
    assert all(0 <= source["health_score"] <= 100 for source in sources)


def test_shared_sub_source_crud(access_token: str) -> None:
    name = unique_name("shared_src")
    url = f"https://subs.example.com/{name}.txt"

    created = client.post(
        "/api/agent/shared-subs/sources",
        headers=auth_headers(access_token),
        json={"name": name, "url": url, "provider": "custom", "enabled": False, "interval_minutes": 120},
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    source_id = created.json()["id"]
    assert created.json()["builtin"] is False

    duplicate = client.post(
        "/api/agent/shared-subs/sources",
        headers=auth_headers(access_token),
        json={"name": name, "url": url, "provider": "custom", "enabled": False, "interval_minutes": 120},
    )
    assert duplicate.status_code == status.HTTP_409_CONFLICT

    patched = client.patch(
        f"/api/agent/shared-subs/sources/{source_id}",
        headers=auth_headers(access_token),
        json={"enabled": True, "interval_minutes": 60},
    )
    assert patched.status_code == status.HTTP_200_OK
    assert patched.json()["enabled"] is True
    assert patched.json()["interval_minutes"] == 60

    deleted = client.delete(f"/api/agent/shared-subs/sources/{source_id}", headers=auth_headers(access_token))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT


def test_shared_sub_sources_block_ssrf_targets(access_token: str) -> None:
    for url in ("http://127.0.0.1/sub.txt", "http://10.1.2.3/sub.txt", "http://localhost/sub.txt"):
        response = client.post(
            "/api/agent/shared-subs/sources",
            headers=auth_headers(access_token),
            json={
                "name": unique_name("ssrf"),
                "url": url,
                "provider": "custom",
                "enabled": False,
                "interval_minutes": 60,
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, url


def test_builtin_shared_sub_sources_cannot_be_deleted(access_token: str) -> None:
    sources = client.get("/api/agent/shared-subs/sources", headers=auth_headers(access_token)).json()
    builtin = next(source for source in sources if source["builtin"])

    response = client.delete(
        f"/api/agent/shared-subs/sources/{builtin['id']}",
        headers=auth_headers(access_token),
    )

    assert response.status_code == status.HTTP_409_CONFLICT


def test_sync_fills_the_pool_without_duplicates(access_token: str, fake_fetch) -> None:
    name = unique_name("sync_src")
    created = client.post(
        "/api/agent/shared-subs/sources",
        headers=auth_headers(access_token),
        json={
            "name": name,
            "url": f"https://subs.example.com/{name}.txt",
            "provider": "custom",
            "enabled": True,
            "interval_minutes": 60,
        },
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text

    sync = client.post("/api/agent/shared-subs/sync", headers=auth_headers(access_token), params={"force": True})
    assert sync.status_code == status.HTTP_200_OK, sync.text
    body = sync.json()
    item = next(source for source in body["sources"] if source["source"] == name)
    assert item["status"] == "ok"
    assert item["fetched"] == 3  # the duplicated link and the loopback host are dropped
    assert item["added"] + item["refreshed"] == 3
    assert body["configs"] >= 3
    assert body["healthy"] >= 3

    stats = client.get("/api/agent/shared-subs/stats", headers=auth_headers(access_token))
    assert stats.status_code == status.HTTP_200_OK
    assert stats.json()["configs"] >= 3
    assert stats.json()["enabled_sources"] >= 1
    assert stats.json()["by_protocol"]["vless"] >= 2

    pool = client.get(
        "/api/agent/shared-subs/pool",
        headers=auth_headers(access_token),
        params={"protocol": "vless", "limit": 20},
    )
    assert pool.status_code == status.HTTP_200_OK
    assert pool.json()
    assert {entry["protocol"] for entry in pool.json()} == {"vless"}
    assert all(entry["host"] != "127.0.0.1" for entry in pool.json())

    client.delete(f"/api/agent/shared-subs/sources/{created.json()['id']}", headers=auth_headers(access_token))


def test_operator_can_read_but_not_configure_the_pool(operator_token: str) -> None:
    stats = client.get("/api/agent/shared-subs/stats", headers=auth_headers(operator_token))
    assert stats.status_code == status.HTTP_200_OK

    denied = client.post(
        "/api/agent/shared-subs/sources",
        headers=auth_headers(operator_token),
        json={
            "name": unique_name("denied"),
            "url": "https://subs.example.com/denied.txt",
            "provider": "custom",
            "enabled": False,
            "interval_minutes": 60,
        },
    )
    assert denied.status_code == status.HTTP_403_FORBIDDEN

    sync = client.post("/api/agent/shared-subs/sync", headers=auth_headers(operator_token))
    assert sync.status_code == status.HTTP_403_FORBIDDEN
