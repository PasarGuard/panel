"""API tests for the panel agent: status, chat, knowledge base and the landing page."""

from __future__ import annotations

import pytest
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


@pytest.fixture
def operator_token(access_token: str) -> str:
    """An operator (role 3) can read/chat with the agent but must not configure it."""
    admin = create_admin(access_token)
    return _login(admin["username"], admin["password"])


@pytest.fixture(scope="module")
def synced_knowledge():
    # Sync once for the whole module: it reads the repository docs and builds the OpenAPI snapshot.
    token = client.post(
        "/api/admin/token",
        data={"username": "testadmin", "password": "testadmin", "grant_type": "password"},
    ).json()["access_token"]
    response = client.post("/api/agent/knowledge/sync", headers=auth_headers(token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


def test_agent_status_reports_defaults(access_token: str) -> None:
    response = client.get("/api/agent/status", headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["enabled"] is True
    assert body["provider"] == "offline"
    assert body["landing_slug"] == "share"
    assert isinstance(body["documents"], int)
    assert isinstance(body["sources"], int)


def test_agent_tools_lists_available_toolbelt(access_token: str) -> None:
    response = client.get("/api/agent/tools", headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK
    tools = {tool["name"]: tool for tool in response.json()}
    assert {"knowledge_search", "panel_status"} <= set(tools)
    assert tools["admin_create_user"]["write"] is True
    assert tools["panel_status"]["write"] is False


def test_operator_has_agent_chat_but_not_configure(operator_token: str, synced_knowledge) -> None:
    chat = client.post("/api/agent/chat", headers=auth_headers(operator_token), json={"text": "سلام"})
    assert chat.status_code == status.HTTP_200_OK

    denied = client.post("/api/agent/knowledge/sync", headers=auth_headers(operator_token))
    assert denied.status_code == status.HTTP_403_FORBIDDEN

    status_response = client.get("/api/agent/status", headers=auth_headers(operator_token))
    assert status_response.status_code == status.HTTP_200_OK


def test_knowledge_sync_indexes_every_builtin_source(synced_knowledge) -> None:
    body = synced_knowledge

    assert body["documents"] > 0
    sources = {item["source"]: item for item in body["sources"]}
    assert {"curated-guides", "repository-docs", "panel-api", "panel-snapshot"} <= set(sources)
    assert all(item["status"] in {"ok", "skipped"} for item in sources.values())
    assert sources["curated-guides"]["documents"] > 0
    assert sources["repository-docs"]["documents"] > 0
    assert sources["panel-api"]["documents"] > 0


def test_knowledge_search_finds_persian_guides(access_token: str, synced_knowledge) -> None:
    response = client.get(
        "/api/agent/knowledge/search",
        headers=auth_headers(access_token),
        params={"q": "ساخت حساب مالک"},
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["query"]
    assert body["hits"]
    assert body["hits"][0]["score"] > 0
    assert body["hits"][0]["snippet"]


def test_knowledge_documents_and_sources_are_listed(access_token: str, synced_knowledge) -> None:
    documents = client.get(
        "/api/agent/knowledge/documents",
        headers=auth_headers(access_token),
        params={"limit": 5},
    )
    assert documents.status_code == status.HTTP_200_OK
    assert len(documents.json()) == 5
    assert documents.json()[0]["doc_key"]

    sources = client.get("/api/agent/knowledge/sources", headers=auth_headers(access_token))
    assert sources.status_code == status.HTTP_200_OK
    assert any(source["builtin"] for source in sources.json())


def test_knowledge_source_crud(access_token: str) -> None:
    name = unique_name("kb_source")
    url = f"https://example.com/{name}.md"

    missing_url = client.post(
        "/api/agent/knowledge/sources",
        headers=auth_headers(access_token),
        json={"name": unique_name("kb_bad"), "kind": "remote_url", "language": "fa", "priority": 50},
    )
    assert missing_url.status_code == status.HTTP_400_BAD_REQUEST

    created = client.post(
        "/api/agent/knowledge/sources",
        headers=auth_headers(access_token),
        json={"name": name, "kind": "remote_url", "url": url, "language": "fa", "priority": 50},
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    source_id = created.json()["id"]

    duplicate = client.post(
        "/api/agent/knowledge/sources",
        headers=auth_headers(access_token),
        json={"name": name, "kind": "remote_url", "url": url, "language": "fa", "priority": 50},
    )
    assert duplicate.status_code == status.HTTP_409_CONFLICT

    patched = client.patch(
        f"/api/agent/knowledge/sources/{source_id}",
        headers=auth_headers(access_token),
        json={"enabled": False, "priority": 60},
    )
    assert patched.status_code == status.HTTP_200_OK
    assert patched.json()["enabled"] is False
    assert patched.json()["priority"] == 60

    deleted = client.delete(f"/api/agent/knowledge/sources/{source_id}", headers=auth_headers(access_token))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT


def test_builtin_knowledge_sources_cannot_be_deleted(access_token: str) -> None:
    sources = client.get("/api/agent/knowledge/sources", headers=auth_headers(access_token)).json()
    builtin = next(source for source in sources if source["builtin"])

    response = client.delete(f"/api/agent/knowledge/sources/{builtin['id']}", headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_409_CONFLICT


def test_chat_greeting_returns_a_session(access_token: str) -> None:
    response = client.post("/api/agent/chat", headers=auth_headers(access_token), json={"text": "سلام"})

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["intent"] == "greeting"
    assert body["provider"] == "offline"
    assert body["session_key"].startswith("api:")
    assert body["reply"]


def test_chat_answers_from_the_knowledge_base(access_token: str, synced_knowledge) -> None:
    response = client.post(
        "/api/agent/chat",
        headers=auth_headers(access_token),
        json={"text": "نصب پنل و ساخت مالک"},
    )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["reply"]
    assert body["citations"], "the knowledge base should cite at least one document"
    assert body["citations"][0]["source"]


def test_chat_rejects_empty_and_too_long_messages(access_token: str) -> None:
    empty = client.post("/api/agent/chat", headers=auth_headers(access_token), json={"text": "   "})
    assert empty.status_code == status.HTTP_400_BAD_REQUEST

    # Above the runtime message budget (2000 characters) but still schema-valid.
    too_long = client.post("/api/agent/chat", headers=auth_headers(access_token), json={"text": "a" * 5000})
    assert too_long.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE

    # Beyond the request model limit pydantic rejects the body outright.
    oversized = client.post("/api/agent/chat", headers=auth_headers(access_token), json={"text": "a" * 9000})
    assert oversized.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_conversation_history_is_stored(access_token: str) -> None:
    chat = client.post(
        "/api/agent/chat",
        headers=auth_headers(access_token),
        json={"text": "وضعیت اشتراک من", "session_key": "api:test:history"},
    )
    assert chat.status_code == status.HTTP_200_OK

    conversations = client.get("/api/agent/conversations", headers=auth_headers(access_token))
    assert conversations.status_code == status.HTTP_200_OK
    keys = {row["session_key"] for row in conversations.json()["conversations"]}
    assert "api:test:history" in keys

    messages = client.get(
        "/api/agent/conversations/api:test:history/messages",
        headers=auth_headers(access_token),
    )
    assert messages.status_code == status.HTTP_200_OK
    roles = [message["role"] for message in messages.json()]
    assert roles == ["user", "assistant"]


def test_actions_and_landing_config(access_token: str) -> None:
    actions = client.get("/api/agent/actions", headers=auth_headers(access_token))
    assert actions.status_code == status.HTTP_200_OK
    assert isinstance(actions.json(), list)

    landing = client.get("/api/agent/landing", headers=auth_headers(access_token))
    assert landing.status_code == status.HTTP_200_OK
    assert landing.json()["slug"] == "share"
    assert landing.json()["show_plans"] is True

    url = client.get("/api/agent/landing/url", headers=auth_headers(access_token))
    assert url.status_code == status.HTTP_200_OK
    assert url.json()["url"].endswith("/share/testadmin")


def test_public_landing_page_renders_for_an_admin(access_token: str) -> None:
    response = client.get("/share/testadmin")

    assert response.status_code == status.HTTP_200_OK
    assert "text/html" in response.headers["content-type"]
    assert "no-store" in response.headers["cache-control"]
    assert response.text.lstrip().startswith("<!doctype html>")
    assert 'dir="rtl"' in response.text


def test_landing_page_renders_the_same_shell_for_unknown_admins() -> None:
    response = client.get("/share/definitely-not-an-admin")

    assert response.status_code == status.HTTP_200_OK
    # No 404 leak: an unknown username renders the same page shell, without any admin profile.
    assert response.text.lstrip().startswith("<!doctype html>")


def test_landing_page_rejects_suspicious_usernames() -> None:
    for username in ("bad%20name", "user%40host", "a%2Fb"):
        response = client.get(f"/share/{username}")
        assert response.status_code == status.HTTP_404_NOT_FOUND, username
