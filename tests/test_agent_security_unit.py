"""Unit tests for the agent guard rails that do not need a database.

Covers the fixes for the automated review findings: wallet identity on checkout, stale
confirmation ids, per-actor conversation ownership and the ``agent.execute`` gate on write tools.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.agent import shop, tools
from app.agent.access import AgentActor
from app.agent.runtime import AgentRuntime
from app.models.agent import AgentTier
from app.models.settings import AgentSettings

# ---------------------------------------------------------------------------
# Checkout wallets follow the authenticated identity
# ---------------------------------------------------------------------------


def test_checkout_keeps_the_telegram_identity_of_the_actor() -> None:
    actor = AgentActor(tier=AgentTier.USER, telegram_id=7)

    assert shop.checkout_telegram_id(actor, None) == 7
    assert shop.checkout_telegram_id(actor, 7) == 7


def test_checkout_rejects_a_foreign_telegram_id() -> None:
    actor = AgentActor(tier=AgentTier.USER, telegram_id=7)

    with pytest.raises(shop.ShopError):
        shop.checkout_telegram_id(actor, 8)


def test_checkout_cannot_pick_a_telegram_id_for_an_api_session() -> None:
    actor = AgentActor(tier=AgentTier.USER, user_id=3)

    with pytest.raises(shop.ShopError):
        shop.checkout_telegram_id(actor, 8)

    assert shop.checkout_telegram_id(actor, None) is None


# ---------------------------------------------------------------------------
# Confirmations only run the action they were issued for
# ---------------------------------------------------------------------------


def test_a_matching_confirmation_is_accepted() -> None:
    assert AgentRuntime._confirmation_decision("yes", 5, {"id": 5}) == "confirm"


def test_a_stale_confirmation_id_is_ignored() -> None:
    assert AgentRuntime._confirmation_decision("yes", 4, {"id": 5}) is None


def test_a_confirmation_without_a_pending_action_is_ignored() -> None:
    assert AgentRuntime._confirmation_decision("yes", 5, None) is None


def test_free_form_words_still_confirm_the_pending_action() -> None:
    assert AgentRuntime._confirmation_decision("yes please", None, {"id": 5}) == "confirm"
    assert AgentRuntime._confirmation_decision("no", None, {"id": 5}) == "reject"


# ---------------------------------------------------------------------------
# Conversations belong to the identity that opened them
# ---------------------------------------------------------------------------


def test_conversation_ownership_follows_the_actor() -> None:
    conversation = SimpleNamespace(admin_id=None, user_id=3, telegram_id=None)

    assert AgentRuntime._owns_conversation(conversation, AgentActor(tier=AgentTier.USER, user_id=3)) is True
    assert AgentRuntime._owns_conversation(conversation, AgentActor(tier=AgentTier.USER, user_id=4)) is False


# ---------------------------------------------------------------------------
# Write tools additionally need agent.execute
# ---------------------------------------------------------------------------


def test_write_tools_need_agent_execute(monkeypatch: pytest.MonkeyPatch) -> None:
    actor = AgentActor(tier=AgentTier.ADMIN, admin=SimpleNamespace(username="admin", is_owner=False))
    granted: set[tuple[str, str]] = {("agent", "chat"), ("agent", "execute"), ("users", "create")}
    monkeypatch.setattr(AgentActor, "can", lambda self, resource, action: (resource, action) in granted)

    create_user = tools.TOOLS["admin_create_user"]
    assert tools.is_available(create_user, actor, AgentSettings()) is True

    granted.discard(("agent", "execute"))
    assert tools.is_available(create_user, actor, AgentSettings()) is False


def test_read_tools_do_not_need_agent_execute(monkeypatch: pytest.MonkeyPatch) -> None:
    actor = AgentActor(tier=AgentTier.ADMIN, admin=SimpleNamespace(username="admin", is_owner=False))
    monkeypatch.setattr(AgentActor, "can", lambda self, resource, action: (resource, action) == ("agent", "read"))

    list_nodes = tools.TOOLS["admin_list_nodes"]
    assert tools.is_available(list_nodes, actor, AgentSettings()) is True
