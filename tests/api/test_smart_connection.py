"""API tests for the smart-connection tuning flow."""

from __future__ import annotations

import pytest
from fastapi import status

from app.models.settings import AgentSettings, SmartConnectionSettings
from tests.api import client
from tests.api.helpers import auth_headers


def _payload(**overrides) -> dict:
    payload = {
        "network": {
            "isp": "MCI",
            "asn": "AS197207",
            "country": "IR",
            "connection": "cellular",
            "operator": "MCI",
        },
        "restrictions": {
            "udp_blocked": True,
            "tls_blocked": False,
            "sni_blocked": False,
            "dns_poisoned": False,
            "throttling": False,
            "captcha": False,
            "blocked_ports": [],
        },
        "probes": [
            {"protocol": "hysteria2", "transport": "udp", "ok": False, "error": "udp blocked"},
            {
                "protocol": "vless",
                "transport": "reality",
                "ok": True,
                "latency_ms": 120,
                "handshake_ms": 45,
                "packet_loss": 0.0,
                "throughput_kbps": 9000,
            },
        ],
        "device": {"platform": "android", "app": "v2rayNG", "app_version": "1.9.0"},
        "latency_ms": 120,
        "jitter_ms": 12,
        "packet_loss": 0.0,
        "throughput_kbps": 9000,
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def smart_settings(monkeypatch: pytest.MonkeyPatch):
    """Replace the agent settings the smart-connection router reads."""

    def _apply(**kwargs) -> AgentSettings:
        settings = AgentSettings(smart_connection=SmartConnectionSettings(**kwargs))

        async def _get() -> AgentSettings:
            return settings

        monkeypatch.setattr("app.routers.agent.agent_settings", _get)
        return settings

    return _apply


def test_submit_smart_test_returns_a_recipe(access_token: str) -> None:
    response = client.post(
        "/api/agent/smart-connection/tests",
        headers=auth_headers(access_token),
        json=_payload(),
    )

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()

    assert body["profile_token"]
    assert body["grade"] in {"A", "B", "C", "D"}
    assert 0 <= body["score"] <= 100
    assert body["best_transport"]
    assert "udp_blocked" in body["restrictions_detected"]
    assert body["explanation"]
    assert set(body["client_snippet"]) == {"outbound", "hint"}
    assert body["client_snippet"]["outbound"]["server_port"] > 0
    assert body["recommended"]["protocol"] == "vless"
    assert body["recommended"]["fingerprint"]
    assert body["recommended"]["fragment"] is not None


def test_every_profile_gets_a_unique_recipe(access_token: str) -> None:
    fingerprints = []
    for _ in range(3):
        response = client.post(
            "/api/agent/smart-connection/tests",
            headers=auth_headers(access_token),
            json=_payload(),
        )
        assert response.status_code == status.HTTP_200_OK, response.text
        fingerprints.append(response.json()["recommended"]["fingerprint"])

    assert len(set(fingerprints)) == 3, "recipes must never be shared between profiles"


def test_repeated_tests_of_one_profile_reuse_its_recipe(access_token: str) -> None:
    first = client.post("/api/agent/smart-connection/tests", headers=auth_headers(access_token), json=_payload())
    assert first.status_code == status.HTTP_200_OK, first.text
    token = first.json()["profile_token"]
    fingerprint = first.json()["recommended"]["fingerprint"]

    seen = [fingerprint]
    for _ in range(3):
        again = client.post(
            "/api/agent/smart-connection/tests",
            headers=auth_headers(access_token),
            json=_payload(token=token),
        )
        assert again.status_code == status.HTTP_200_OK, again.text
        seen.append(again.json()["recommended"]["fingerprint"])

    # A profile keeps the recipe it owns; without reuse the 17th test would answer 409 forever.
    assert set(seen) == {fingerprint}


def test_smart_test_requires_a_subscription_token_for_anonymous_users() -> None:
    response = client.post("/api/agent/smart-connection/tests", json=_payload())

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_smart_test_needs_at_least_one_signal(access_token: str, smart_settings) -> None:
    smart_settings(require_token=True)

    anonymous = client.post(
        "/api/agent/smart-connection/tests",
        json=_payload(probes=[], network={}, restrictions={}, latency_ms=None),
    )
    assert anonymous.status_code == status.HTTP_401_UNAUTHORIZED

    smart_settings(require_token=False)
    empty = client.post(
        "/api/agent/smart-connection/tests",
        headers=auth_headers(access_token),
        json=_payload(probes=[], network={}, restrictions={}, latency_ms=None),
    )
    assert empty.status_code == status.HTTP_400_BAD_REQUEST


def test_smart_test_rejects_oversized_probe_lists(access_token: str) -> None:
    probes = [{"protocol": "vless", "transport": "tcp", "ok": True} for _ in range(25)]

    response = client.post(
        "/api/agent/smart-connection/tests",
        headers=auth_headers(access_token),
        json=_payload(probes=probes),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_smart_test_is_disabled_by_settings(access_token: str, smart_settings) -> None:
    smart_settings(enabled=False)

    response = client.post(
        "/api/agent/smart-connection/tests",
        headers=auth_headers(access_token),
        json=_payload(),
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_smart_test_daily_limit_per_profile(access_token: str, smart_settings) -> None:
    smart_settings(max_tests_per_day=1)

    first = client.post(
        "/api/agent/smart-connection/tests",
        headers=auth_headers(access_token),
        json=_payload(),
    )
    assert first.status_code == status.HTTP_200_OK, first.text
    token = first.json()["profile_token"]

    second = client.post(
        "/api/agent/smart-connection/tests",
        headers=auth_headers(access_token),
        json=_payload(token=token),
    )
    assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS


def test_profiles_are_listed_for_admins(access_token: str) -> None:
    client.post(
        "/api/agent/smart-connection/tests",
        headers=auth_headers(access_token),
        json=_payload(),
    )

    response = client.get("/api/agent/smart-connection/profiles", headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["total"] >= 1
    assert body["profiles"][0]["session_token"]
    assert body["profiles"][0]["channel"] in {"api", "web", "landing", "telegram"}
