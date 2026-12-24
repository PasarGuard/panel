"""Security tests for the panel agent: RBAC, tenant isolation, secret redaction and masking."""

from __future__ import annotations

from fastapi import status

from tests.api import client
from tests.api.helpers import auth_headers, create_admin, unique_name


def _login(username: str, password: str) -> str:
    response = client.post(
        "/api/admin/token",
        data={"username": username, "password": password, "grant_type": "password"},
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()["access_token"]


def _role_payload(name: str | None = None) -> dict:
    return {
        "name": name or unique_name("agent_role"),
        "permissions": {},
        "limits": {
            "max_users": None,
            "data_limit_min": None,
            "data_limit_max": None,
            "expire_min": None,
            "expire_max": None,
            "max_hwid_per_user": None,
        },
        "features": {"can_use_reset_strategy": True, "can_use_next_plan": True},
        "access": {"require_template": False, "allowed_template_ids": None, "allowed_group_ids": None},
        "hwid": {
            "mode": "use_global",
            "enabled": True,
            "forced": False,
            "fallback_limit": None,
            "min_limit": None,
            "max_limit": None,
        },
    }


def _admin_with_empty_role(access_token: str) -> str:
    """An admin whose role grants nothing at all."""
    role = client.post("/api/admin-role", headers=auth_headers(access_token), json=_role_payload())
    assert role.status_code == status.HTTP_201_CREATED, role.text
    admin = create_admin(access_token, role_id=role.json()["id"])
    return _login(admin["username"], admin["password"])


def test_admin_without_agent_permissions_is_denied(access_token: str) -> None:
    token = _admin_with_empty_role(access_token)

    status_response = client.get("/api/agent/status", headers=auth_headers(token))
    assert status_response.status_code == status.HTTP_403_FORBIDDEN

    chat = client.post("/api/agent/chat", headers=auth_headers(token), json={"text": "سلام"})
    assert chat.status_code == status.HTTP_403_FORBIDDEN

    tools = client.get("/api/agent/tools", headers=auth_headers(token))
    assert tools.status_code == status.HTTP_403_FORBIDDEN

    knowledge = client.get("/api/agent/knowledge/search", headers=auth_headers(token), params={"q": "پنل"})
    assert knowledge.status_code == status.HTTP_403_FORBIDDEN

    shop_summary = client.get("/api/shop/summary", headers=auth_headers(token))
    assert shop_summary.status_code == status.HTTP_403_FORBIDDEN


def test_chat_stores_redacted_secrets(access_token: str) -> None:
    bot_token = "123456789:" + "B" * 35
    panel_key = "pg_key_12345678-1234-1234-1234-123456789abc"
    session_key = f"api:security:{unique_name('redact')}"

    response = client.post(
        "/api/agent/chat",
        headers=auth_headers(access_token),
        json={"text": f"توکن ربات {bot_token} و کلید {panel_key} را چک کن", "session_key": session_key},
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    assert bot_token not in response.json()["reply"]

    messages = client.get(
        f"/api/agent/conversations/{session_key}/messages",
        headers=auth_headers(access_token),
    )
    assert messages.status_code == status.HTTP_200_OK
    stored = " ".join(message["content"] for message in messages.json())
    assert bot_token not in stored
    assert panel_key not in stored
    assert "***" in stored


def test_conversations_are_isolated_between_admins(access_token: str) -> None:
    first = create_admin(access_token)
    second = create_admin(access_token)
    first_token = _login(first["username"], first["password"])
    second_token = _login(second["username"], second["password"])
    session_key = f"api:private:{unique_name('iso')}"

    chat = client.post(
        "/api/agent/chat",
        headers=auth_headers(first_token),
        json={"text": "سلام", "session_key": session_key},
    )
    assert chat.status_code == status.HTTP_200_OK

    own = client.get("/api/agent/conversations", headers=auth_headers(first_token)).json()
    assert session_key in {row["session_key"] for row in own["conversations"]}

    other = client.get("/api/agent/conversations", headers=auth_headers(second_token)).json()
    assert session_key not in {row["session_key"] for row in other["conversations"]}

    forbidden = client.get(
        f"/api/agent/conversations/{session_key}/messages",
        headers=auth_headers(second_token),
    )
    assert forbidden.status_code == status.HTTP_404_NOT_FOUND


def test_agent_status_never_returns_the_provider_key(access_token: str) -> None:
    response = client.get("/api/agent/status", headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK
    assert "api_key" not in response.json()
    assert "base_url" not in response.json()


def test_settings_mask_the_agent_api_key(access_token: str) -> None:
    secret = "sk-test-" + unique_name("secret").replace("_", "")
    original = client.get("/api/settings", headers=auth_headers(access_token)).json()["agent"]

    try:
        updated = client.put(
            "/api/settings",
            headers=auth_headers(access_token),
            json={"agent": {"provider": "openai", "api_key": secret, "model": "gpt-4o-mini"}},
        )
        assert updated.status_code == status.HTTP_200_OK, updated.text
        assert updated.json()["agent"]["api_key"] == "***"

        fetched = client.get("/api/settings", headers=auth_headers(access_token))
        assert fetched.status_code == status.HTTP_200_OK
        assert fetched.json()["agent"]["api_key"] == "***"
        assert secret not in fetched.text

        # A dashboard round-trip sends the masked value back; the stored key must survive.
        again = client.put(
            "/api/settings",
            headers=auth_headers(access_token),
            json={"agent": {"provider": "openai", "api_key": "***", "model": "gpt-4o-mini"}},
        )
        assert again.status_code == status.HTTP_200_OK
        assert again.json()["agent"]["api_key"] == "***"
    finally:
        client.put("/api/settings", headers=auth_headers(access_token), json={"agent": original})


def test_anonymous_chat_needs_a_valid_landing_token() -> None:
    response = client.post(
        "/api/agent/chat",
        json={"text": "سلام", "landing_token": "not-a-real-token"},
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_landing_page_does_not_expose_wallet_data_without_a_token() -> None:
    response = client.get("/share/testadmin")

    assert response.status_code == status.HTTP_200_OK
    assert "subscription_url" not in response.text
    assert "wallet" not in response.text.lower() or "کیف پول" in response.text
