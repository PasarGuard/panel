from unittest.mock import AsyncMock

import pytest

from app.telegram.handlers.client import show_info
from app.telegram.utils import shared


class _TextValue(str):
    def __call__(self, *args, **kwargs):
        return str(self)


class _DummyTexts:
    def __getattr__(self, name):
        return _TextValue(name)


@pytest.fixture(autouse=True)
def patch_texts(monkeypatch, fake_message):
    monkeypatch.setattr(show_info, "Texts", _DummyTexts())
    monkeypatch.setattr(shared, "Message", type(fake_message))


@pytest.mark.asyncio
async def test_get_user_client_links_as_text(monkeypatch, fake_user, fake_message):
    event = type(fake_message)(text="/sub/token")

    monkeypatch.setattr(show_info.user_operations, "get_validated_sub", AsyncMock(return_value=fake_user))
    monkeypatch.setattr(show_info.user_operations, "validate_user", AsyncMock(return_value=fake_user))
    monkeypatch.setattr(show_info.subscription_operations, "validated_user", AsyncMock(return_value=fake_user))
    monkeypatch.setattr(show_info.subscription_operations, "fetch_config", AsyncMock(return_value=("vmess://a", None)))

    await show_info.get_user(event, db=object())

    event.bot.delete_messages.assert_awaited_once_with(event.chat.id, [event.message_id])
    assert event.answer.await_count == 2


@pytest.mark.asyncio
async def test_get_user_client_links_as_file(monkeypatch, fake_user, fake_message):
    event = type(fake_message)(text="/sub/token")

    monkeypatch.setattr(show_info.user_operations, "get_validated_sub", AsyncMock(return_value=fake_user))
    monkeypatch.setattr(show_info.user_operations, "validate_user", AsyncMock(return_value=fake_user))
    monkeypatch.setattr(show_info.subscription_operations, "validated_user", AsyncMock(return_value=fake_user))
    monkeypatch.setattr(show_info.subscription_operations, "fetch_config", AsyncMock(return_value=("x" * 5000, None)))

    await show_info.get_user(event, db=object())

    event.answer_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_user_client_not_found(monkeypatch, fake_message):
    event = type(fake_message)(text="/sub/token")

    monkeypatch.setattr(show_info.user_operations, "get_validated_sub", AsyncMock(side_effect=ValueError("missing")))

    await show_info.get_user(event, db=object())

    event.bot.delete_messages.assert_awaited_once_with(event.chat.id, [event.message_id])
    event.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_user_client_links_are_escaped(monkeypatch, fake_user, fake_message):
    event = type(fake_message)(text="/sub/token")

    monkeypatch.setattr(show_info.user_operations, "get_validated_sub", AsyncMock(return_value=fake_user))
    monkeypatch.setattr(show_info.user_operations, "validate_user", AsyncMock(return_value=fake_user))
    monkeypatch.setattr(show_info.subscription_operations, "validated_user", AsyncMock(return_value=fake_user))
    monkeypatch.setattr(
        show_info.subscription_operations, "fetch_config", AsyncMock(return_value=("vless://a?x=1&y=2#<r>", None))
    )

    await show_info.get_user(event, db=object())

    assert event.answer.await_args.args[0] == "<pre>vless://a?x=1&amp;y=2#&lt;r&gt;</pre>"
