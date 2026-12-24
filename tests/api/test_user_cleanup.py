from datetime import UTC, datetime as dt, timedelta as td

import pytest
from fastapi import status
from sqlalchemy import select, update

from app.db.models import User
from app.models.user import UserStatus
from tests.api import TestSession, client
from tests.api.helpers import auth_headers, create_admin, create_user, delete_admin

NOW = dt.now(UTC)
CUTOFF = (NOW - td(days=30)).isoformat()


async def _set_activity(user_id: int, *, online_at: dt | None, created_at: dt, user_status: UserStatus | None = None):
    async with TestSession() as session:
        db_user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
        db_user.online_at = online_at
        db_user.created_at = created_at
        if user_status is not None:
            db_user.status = user_status
        await session.commit()


def _cleanup_leftovers(access_token: str, users: list[dict]) -> None:
    for user in users:
        client.delete(f"/api/user/{user['id']}", headers=auth_headers(access_token))


@pytest.mark.asyncio
async def test_inactive_target_selects_by_last_activity(access_token):
    users = {name: create_user(access_token) for name in ("idle", "recent", "never_old", "never_new")}

    try:
        await _set_activity(users["idle"]["id"], online_at=NOW - td(days=60), created_at=NOW - td(days=90))
        await _set_activity(users["recent"]["id"], online_at=NOW - td(days=1), created_at=NOW - td(days=90))
        await _set_activity(users["never_old"]["id"], online_at=None, created_at=NOW - td(days=60))
        await _set_activity(users["never_new"]["id"], online_at=None, created_at=NOW - td(days=1))

        response = client.get(
            "/api/users/expired",
            params={"target": "inactive", "expired_before": CUTOFF},
            headers=auth_headers(access_token),
        )

        assert response.status_code == status.HTTP_200_OK
        selected = set(response.json())
        assert {users["idle"]["username"], users["never_old"]["username"]} <= selected
        assert not {users["recent"]["username"], users["never_new"]["username"]} & selected
    finally:
        _cleanup_leftovers(access_token, list(users.values()))


def test_inactive_target_requires_a_cutoff(access_token):
    response = client.get("/api/users/expired", params={"target": "inactive"}, headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.asyncio
async def test_inactive_cleanup_removes_provisioned_users_from_nodes(access_token, monkeypatch):
    removed_from_nodes: list[int] = []

    async def capture_node_removal(users) -> None:
        removed_from_nodes.extend(user.id for user in users)

    monkeypatch.setattr("app.operation.user.sync_remove_users", capture_node_removal)
    users = {name: create_user(access_token) for name in ("active", "on_hold", "disabled")}

    try:
        await _set_activity(users["active"]["id"], online_at=NOW - td(days=60), created_at=NOW - td(days=90))
        await _set_activity(
            users["on_hold"]["id"], online_at=None, created_at=NOW - td(days=60), user_status=UserStatus.on_hold
        )
        await _set_activity(
            users["disabled"]["id"],
            online_at=NOW - td(days=60),
            created_at=NOW - td(days=90),
            user_status=UserStatus.disabled,
        )
        params = {"target": "inactive", "expired_before": CUTOFF}

        response = client.delete(
            "/api/users/expired", params={**params, "dry_run": True}, headers=auth_headers(access_token)
        )
        assert response.status_code == status.HTTP_200_OK
        assert removed_from_nodes == []

        response = client.delete("/api/users/expired", params=params, headers=auth_headers(access_token))
        assert response.status_code == status.HTTP_200_OK
        assert {user["username"] for user in users.values()} <= set(response.json()["users"])

        # Disabled users are already off the nodes; active and on_hold ones are not.
        assert users["active"]["id"] in removed_from_nodes
        assert users["on_hold"]["id"] in removed_from_nodes
        assert users["disabled"]["id"] not in removed_from_nodes
        for user in users.values():
            response = client.get(f"/api/user/{user['id']}", headers=auth_headers(access_token))
            assert response.status_code == status.HTTP_404_NOT_FOUND
    finally:
        _cleanup_leftovers(access_token, list(users.values()))


async def _set_admin_id(user_id: int, admin_id: int | None) -> None:
    async with TestSession() as session:
        await session.execute(update(User).where(User.id == user_id).values(admin_id=admin_id))
        await session.commit()


async def _is_sqlite() -> bool:
    async with TestSession() as session:
        return session.bind.dialect.name == "sqlite"


@pytest.mark.asyncio
async def test_ownerless_cleanup_deletes_only_users_without_an_admin(access_token, monkeypatch):
    removed_from_nodes: list[int] = []

    async def capture_node_removal(users) -> None:
        removed_from_nodes.extend(user.id for user in users)

    monkeypatch.setattr("app.operation.user.sync_remove_users", capture_node_removal)
    admin = create_admin(access_token)
    users = {name: create_user(access_token) for name in ("owned", "ownerless", "ownerless_disabled", "dangling")}

    try:
        await _set_admin_id(users["owned"]["id"], admin["id"])
        await _set_admin_id(users["ownerless"]["id"], None)
        await _set_admin_id(users["ownerless_disabled"]["id"], None)
        await _set_activity(
            users["ownerless_disabled"]["id"], online_at=None, created_at=NOW, user_status=UserStatus.disabled
        )
        expected = {users["ownerless"]["username"], users["ownerless_disabled"]["username"]}
        # SQLite does not enforce foreign keys, so a user can point at an admin that no longer exists.
        if await _is_sqlite():
            await _set_admin_id(users["dangling"]["id"], 987654321)
            expected.add(users["dangling"]["username"])
        else:
            await _set_admin_id(users["dangling"]["id"], admin["id"])

        preview = client.get("/api/users/expired", params={"target": "ownerless"}, headers=auth_headers(access_token))
        assert preview.status_code == status.HTTP_200_OK
        assert expected <= set(preview.json())
        assert users["owned"]["username"] not in preview.json()

        response = client.delete(
            "/api/users/expired", params={"target": "ownerless"}, headers=auth_headers(access_token)
        )
        assert response.status_code == status.HTTP_200_OK
        assert expected <= set(response.json()["users"])
        assert users["owned"]["username"] not in response.json()["users"]

        # The active ownerless user was still on the nodes; the disabled one was not.
        assert users["ownerless"]["id"] in removed_from_nodes
        assert users["ownerless_disabled"]["id"] not in removed_from_nodes
        owned = client.get(f"/api/user/by-username/{users['owned']['username']}", headers=auth_headers(access_token))
        assert owned.status_code == status.HTTP_200_OK
    finally:
        _cleanup_leftovers(access_token, list(users.values()))
        delete_admin(access_token, admin["username"])


@pytest.mark.parametrize(
    "params",
    [
        {"target": "ownerless", "admin_username": "someone"},
        {"target": "ownerless", "expired_before": CUTOFF},
        {"target": "ownerless", "expired_after": CUTOFF},
    ],
)
def test_ownerless_target_takes_no_admin_or_dates(access_token, params):
    response = client.get("/api/users/expired", params=params, headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
