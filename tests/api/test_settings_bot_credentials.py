"""The Telegram bot settings belong to the owner; other admins never receive a bot token or the webhook secret."""

import asyncio

import pytest
from fastapi import status
from sqlalchemy import select, update

from app.db.models import Admin, Settings
from app.models.admin import hash_password
from app.models.settings import HIDDEN_TOKEN
from app.operation.settings import SettingsOperation
from tests.api import TestSession, client
from tests.api.helpers import auth_headers, create_admin, delete_admin, strong_password, unique_name

BOT_TOKEN = "12345678:" + "A" * 35
WEBHOOK_SECRET = "stored-webhook-secret"
NOTIFICATION_TOKEN = "87654321:" + "B" * 35

TELEGRAM = {
    "enable": False,
    "token": BOT_TOKEN,
    "webhook_url": "https://panel.example.com",
    "webhook_secret": WEBHOOK_SECRET,
    "method": "webhook",
    "mini_app_login": True,
    "for_admins_only": True,
}
NOTIFICATIONS = {
    "notify_telegram": True,
    "notify_discord": False,
    "telegram_api_token": NOTIFICATION_TOKEN,
    "telegram_chat_id": 1000,
    "max_retries": 3,
}


async def _read_db_sections() -> dict:
    async with TestSession() as session:
        row = (await session.execute(select(Settings.telegram, Settings.notification_settings))).one()
        return {"telegram": row.telegram, "notification_settings": row.notification_settings}


async def _write_db_sections(**sections) -> None:
    async with TestSession() as session:
        await session.execute(update(Settings).values(**sections))
        await session.commit()


@pytest.fixture(autouse=True)
def stored_bot_settings(monkeypatch):
    async def no_restart(*_args):
        return None

    monkeypatch.setattr(SettingsOperation, "reset_services", staticmethod(no_restart))
    original = asyncio.run(_read_db_sections())
    asyncio.run(_write_db_sections(telegram=TELEGRAM, notification_settings=NOTIFICATIONS))
    try:
        yield
    finally:
        asyncio.run(_write_db_sections(**original))


def _login(username: str, password: str) -> str:
    response = client.post(
        "/api/admin/token", data={"username": username, "password": password, "grant_type": "password"}
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()["access_token"]


@pytest.fixture
def owner_token():
    """Token of an owner with a database row: the env admin of the tests cannot create API keys."""
    username, password = unique_name("owner"), strong_password("Owner")

    async def add() -> None:
        async with TestSession() as session:
            session.add(Admin(username=username, hashed_password=await hash_password(password), role_id=1))
            await session.commit()

    async def remove() -> None:
        async with TestSession() as session:
            await session.delete((await session.execute(select(Admin).where(Admin.username == username))).scalar_one())
            await session.commit()

    asyncio.run(add())
    yield _login(username, password)
    asyncio.run(remove())


@pytest.fixture
def settings_admin(access_token):
    """Token of a non-owner admin that may read and update the settings."""
    response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("role_settings"),
            "permissions": {"settings": {"read": True, "read_general": True, "update": True}},
            "limits": {},
            "features": {},
            "access": {},
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    role = response.json()
    admin = create_admin(access_token, role_id=role["id"])

    yield _login(admin["username"], admin["password"])

    delete_admin(access_token, admin["username"])
    client.delete(f"/api/admin-role/{role['id']}", headers=auth_headers(access_token))


def _assert_no_credentials(response) -> None:
    assert response.status_code == status.HTTP_200_OK, response.text
    for secret in (BOT_TOKEN, WEBHOOK_SECRET, NOTIFICATION_TOKEN):
        assert secret not in response.text
    assert response.json()["telegram"] is None
    assert response.json()["notification_settings"]["telegram_api_token"] == HIDDEN_TOKEN


def test_owner_reads_the_bot_credentials(access_token):
    response = client.get("/api/settings", headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json()["telegram"]["token"] == BOT_TOKEN
    assert response.json()["telegram"]["webhook_secret"] == WEBHOOK_SECRET
    assert response.json()["notification_settings"]["telegram_api_token"] == NOTIFICATION_TOKEN


def test_other_admins_do_not_read_the_bot_credentials(settings_admin):
    _assert_no_credentials(client.get("/api/settings", headers=auth_headers(settings_admin)))


def test_custom_api_key_of_the_owner_does_not_read_the_bot_credentials(owner_token):
    response = client.post(
        "/api/api_key",
        headers=auth_headers(owner_token),
        json={
            "name": unique_name("settings_key"),
            "inherit_permissions": False,
            "permissions": {"settings": {"read": True}},
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    key = response.json()
    try:
        _assert_no_credentials(client.get("/api/settings", headers={"X-Api-Key": key["api_key"]}))
    finally:
        client.delete(f"/api/api_key/{key['id']}", headers=auth_headers(owner_token))


@pytest.mark.parametrize(
    "change",
    [{"token": "11111111:" + "C" * 35}, {"webhook_url": "https://other.example.com"}, {}],
    ids=["token", "webhook-url", "unchanged"],
)
def test_other_admins_do_not_change_the_telegram_settings(settings_admin, change):
    response = client.put("/api/settings", headers=auth_headers(settings_admin), json={"telegram": TELEGRAM | change})

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.text
    assert asyncio.run(_read_db_sections())["telegram"] == TELEGRAM


def test_owner_changes_the_telegram_settings(access_token):
    new_token = "11111111:" + "C" * 35
    response = client.put(
        "/api/settings", headers=auth_headers(access_token), json={"telegram": TELEGRAM | {"token": new_token}}
    )

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json()["telegram"]["token"] == new_token
    assert asyncio.run(_read_db_sections())["telegram"]["token"] == new_token


def test_saving_what_was_read_keeps_the_stored_credentials(settings_admin):
    body = client.get("/api/settings", headers=auth_headers(settings_admin)).json()
    body["notification_settings"]["telegram_chat_id"] = 2000

    _assert_no_credentials(client.put("/api/settings", headers=auth_headers(settings_admin), json=body))

    stored = asyncio.run(_read_db_sections())
    assert stored["telegram"] == TELEGRAM
    assert stored["notification_settings"]["telegram_api_token"] == NOTIFICATION_TOKEN
    assert stored["notification_settings"]["telegram_chat_id"] == 2000


def test_other_admins_can_replace_the_notification_token(settings_admin):
    new_token = "22222222:" + "D" * 35
    response = client.put(
        "/api/settings",
        headers=auth_headers(settings_admin),
        json={"notification_settings": NOTIFICATIONS | {"telegram_api_token": new_token}},
    )

    _assert_no_credentials(response)
    assert new_token not in response.text
    assert asyncio.run(_read_db_sections())["notification_settings"]["telegram_api_token"] == new_token


def test_hidden_token_is_never_stored(settings_admin):
    """The token can be cleared while another admin has the form open."""
    cleared = {"notify_telegram": False, "notify_discord": False, "max_retries": 3}
    asyncio.run(_write_db_sections(notification_settings=cleared))

    response = client.put(
        "/api/settings",
        headers=auth_headers(settings_admin),
        json={"notification_settings": NOTIFICATIONS | {"telegram_api_token": HIDDEN_TOKEN}},
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, response.text
    assert asyncio.run(_read_db_sections())["notification_settings"] == cleared
