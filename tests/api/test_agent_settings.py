"""API tests for the agent settings and the Markdown operating principles."""

from __future__ import annotations

import pytest
from fastapi import status

from app.agent import instructions
from tests.api import client
from tests.api.helpers import auth_headers, create_admin

CUSTOM_RULES = "# قانون تیم ما\n۱) همیشه فارسی و کوتاه جواب بده.\n۲) هیچ رمزی را بازگو نکن."


def _login(username: str, password: str) -> str:
    response = client.post(
        "/api/admin/token",
        data={"username": username, "password": password, "grant_type": "password"},
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()["access_token"]


@pytest.fixture
def operator_token(access_token: str) -> str:
    """Operators may chat with the agent but must not read or change its configuration."""
    admin = create_admin(access_token)
    return _login(admin["username"], admin["password"])


@pytest.fixture(autouse=True)
def restore_agent_configuration(access_token: str):
    """Leave the database as we found it so other modules keep their defaults."""
    original = client.get("/api/agent/settings", headers=auth_headers(access_token)).json()
    yield
    client.put("/api/agent/settings", headers=auth_headers(access_token), json=original)
    client.post("/api/agent/instructions/reset", headers=auth_headers(access_token))


def test_agent_settings_are_readable_and_the_key_is_masked(access_token: str) -> None:
    response = client.get("/api/agent/settings", headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["provider"] in {"offline", "openai"}
    assert body["api_key"] in (None, "***")
    assert body["limits"]["max_tool_calls"] >= 0
    assert body["smart_connection"]["enabled"] is True


def test_operator_cannot_read_or_change_agent_settings(operator_token: str) -> None:
    read = client.get("/api/agent/settings", headers=auth_headers(operator_token))
    assert read.status_code == status.HTTP_403_FORBIDDEN

    write = client.put(
        "/api/agent/settings",
        headers=auth_headers(operator_token),
        json={"model": "gpt-4o-mini"},
    )
    assert write.status_code == status.HTTP_403_FORBIDDEN

    rules = client.put(
        "/api/agent/instructions",
        headers=auth_headers(operator_token),
        json={"content": CUSTOM_RULES},
    )
    assert rules.status_code == status.HTTP_403_FORBIDDEN


def test_partial_update_keeps_the_other_fields(access_token: str) -> None:
    original = client.get("/api/agent/settings", headers=auth_headers(access_token)).json()

    updated = client.put(
        "/api/agent/settings",
        headers=auth_headers(access_token),
        json={"temperature": 0.4, "max_tokens": 512},
    )

    assert updated.status_code == status.HTTP_200_OK, updated.text
    body = updated.json()
    assert body["temperature"] == 0.4
    assert body["max_tokens"] == 512
    assert body["language"] == original["language"]
    assert body["model"] == original["model"]
    assert body["knowledge"]["top_k"] == original["knowledge"]["top_k"]


def test_api_key_never_leaves_the_panel(access_token: str) -> None:
    secret = "sk-test-0123456789abcdef"

    updated = client.put(
        "/api/agent/settings",
        headers=auth_headers(access_token),
        json={"api_key": secret},
    )

    assert updated.status_code == status.HTTP_200_OK, updated.text
    assert updated.json()["api_key"] == "***"
    assert secret not in updated.text

    fetched = client.get("/api/agent/settings", headers=auth_headers(access_token))
    assert fetched.json()["api_key"] == "***"
    assert secret not in fetched.text

    # The dashboard round-trips the masked value; the stored key must stay intact.
    again = client.put(
        "/api/agent/settings",
        headers=auth_headers(access_token),
        json={"api_key": "***", "timeout_seconds": 45},
    )
    assert again.status_code == status.HTTP_200_OK
    assert again.json()["api_key"] == "***"
    assert again.json()["timeout_seconds"] == 45

    cleared = client.put(
        "/api/agent/settings",
        headers=auth_headers(access_token),
        json={"api_key": None},
    )
    assert cleared.status_code == status.HTTP_200_OK
    assert cleared.json()["api_key"] is None


def test_openai_provider_requires_a_stored_key(access_token: str) -> None:
    client.put("/api/agent/settings", headers=auth_headers(access_token), json={"api_key": None})

    response = client.put(
        "/api/agent/settings",
        headers=auth_headers(access_token),
        json={"provider": "openai"},
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "api_key" in response.json()["detail"]

    # Nothing was persisted: the agent stayed on the offline provider.
    current = client.get("/api/agent/settings", headers=auth_headers(access_token)).json()
    assert current["provider"] == "offline"


def test_agent_settings_reject_unknown_fields(access_token: str) -> None:
    response = client.put(
        "/api/agent/settings",
        headers=auth_headers(access_token),
        json={"api_key": "sk-x", "root_shell": True},
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_instructions_default_to_the_bundled_file(access_token: str) -> None:
    response = client.get("/api/agent/instructions", headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["is_default"] is True
    assert body["content"] == body["default_content"]
    assert "اصول کار دستیار پنل" in body["content"]
    assert body["max_chars"] == instructions.MAX_INSTRUCTIONS_CHARS
    assert body["prompt_chars"] == instructions.PROMPT_CHARS


def test_custom_instructions_are_stored_and_served_back(access_token: str) -> None:
    saved = client.put(
        "/api/agent/instructions",
        headers=auth_headers(access_token),
        json={"content": CUSTOM_RULES},
    )

    assert saved.status_code == status.HTTP_200_OK, saved.text
    assert saved.json()["is_default"] is False
    assert saved.json()["content"] == CUSTOM_RULES

    fetched = client.get("/api/agent/instructions", headers=auth_headers(access_token))
    assert fetched.json()["content"] == CUSTOM_RULES
    assert fetched.json()["is_default"] is False

    status_response = client.get("/api/agent/status", headers=auth_headers(access_token))
    assert status_response.status_code == status.HTTP_200_OK
    assert status_response.json()["instructions_custom"] is True
    assert status_response.json()["instructions_chars"] == len(CUSTOM_RULES)


def test_blank_instructions_fall_back_to_the_file(access_token: str) -> None:
    client.put("/api/agent/instructions", headers=auth_headers(access_token), json={"content": CUSTOM_RULES})

    cleared = client.put(
        "/api/agent/instructions",
        headers=auth_headers(access_token),
        json={"content": "   \n\t "},
    )

    assert cleared.status_code == status.HTTP_200_OK
    assert cleared.json()["is_default"] is True
    assert "اصول کار دستیار پنل" in cleared.json()["content"]


def test_reset_restores_the_bundled_principles(access_token: str) -> None:
    client.put("/api/agent/instructions", headers=auth_headers(access_token), json={"content": CUSTOM_RULES})

    reset = client.post("/api/agent/instructions/reset", headers=auth_headers(access_token))

    assert reset.status_code == status.HTTP_200_OK
    assert reset.json()["is_default"] is True
    assert reset.json()["content"] == reset.json()["default_content"]


def test_oversized_instructions_are_rejected(access_token: str) -> None:
    response = client.put(
        "/api/agent/instructions",
        headers=auth_headers(access_token),
        json={"content": "x" * (instructions.MAX_INSTRUCTIONS_CHARS + 1)},
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
