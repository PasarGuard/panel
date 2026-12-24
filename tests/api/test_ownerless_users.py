"""Users without an admin: listing them and moving them to an admin."""

import asyncio

import pytest
from fastapi import status

from app.db.crud import user as user_crud
from app.db.models import AdminStatus, UserStatus
from app.operation import admin_sync
from tests.api import IS_SQLITE, client
from tests.api.helpers import auth_headers, create_admin, create_user, strong_password
from tests.api.test_admin_remove_users_action import (
    _admin_row,
    _assign_users,
    _cleanup_users,
    _create_blocking_role,
    _delete,
    _set_admin,
    _set_user,
    _users,
)


@pytest.fixture
def dispatched(monkeypatch):
    """The user IDs sent to nodes."""
    sent = {"remove": [], "sync": []}

    def recorder(kind):
        async def dispatch(users, *, await_dispatch=False):
            sent[kind].extend(user.id for user in users)

        return dispatch

    monkeypatch.setattr(admin_sync, "sync_remove_users", recorder("remove"))
    monkeypatch.setattr(admin_sync, "sync_users", recorder("sync"))
    return sent


@pytest.fixture
def ownerless(access_token):
    # The test admin is a .env login, so the users it creates have no admin
    user_ids = [create_user(access_token)["id"] for _ in range(3)]
    yield user_ids
    _cleanup_users(access_token, user_ids)


@pytest.fixture
def target(access_token):
    admin = create_admin(access_token)
    yield admin
    _delete(access_token, admin["id"])


def _move(token: str, admin_id: int, **body):
    return client.post(
        "/api/users/ownerless/set_owner", headers=auth_headers(token), json={"admin_id": admin_id, **body}
    )


def _listed(token: str) -> set[int]:
    response = client.get("/api/users", headers=auth_headers(token), params={"no_admin": True})
    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json()["total"] == len(response.json()["users"])
    return {user["id"] for user in response.json()["users"]}


def _login(admin: dict, password: str) -> str:
    response = client.post(
        "/api/admin/token", data={"username": admin["username"], "password": password, "grant_type": "password"}
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()["access_token"]


def test_users_without_an_admin_can_be_listed(access_token, ownerless, target):
    _assign_users(target["id"], ownerless[:1])

    listed = _listed(access_token)

    assert set(ownerless[1:]) <= listed
    assert ownerless[0] not in listed


def test_move_gives_all_of_them_to_the_admin(access_token, ownerless, target, dispatched):
    _set_user(ownerless[0], used_traffic=100)

    response = _move(access_token, target["id"])

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json()["count"] >= len(ownerless)
    assert _users(ownerless) == {user_id: (target["id"], UserStatus.active) for user_id in ownerless}
    assert _listed(access_token) == set()
    # Like set_owner, the traffic they used without an admin does not count for the new one
    assert _admin_row(target["id"]) == (0, AdminStatus.active)
    assert dispatched == {"remove": [], "sync": []}


def test_move_can_disable_them(access_token, ownerless, target, dispatched):
    _set_user(ownerless[0], status=UserStatus.expired)

    response = _move(access_token, target["id"], disable_users=True)

    assert response.status_code == status.HTTP_200_OK, response.text
    assert _users(ownerless) == {
        ownerless[0]: (target["id"], UserStatus.expired),
        ownerless[1]: (target["id"], UserStatus.disabled),
        ownerless[2]: (target["id"], UserStatus.disabled),
    }
    assert set(ownerless[1:]) <= set(dispatched["remove"])
    assert ownerless[0] not in dispatched["remove"]


def test_move_to_an_admin_whose_users_are_cut_off_removes_them_from_nodes(access_token, ownerless, target, dispatched):
    _set_admin(target["id"], role_id=_create_blocking_role(access_token), status=AdminStatus.disabled)

    assert _move(access_token, target["id"]).status_code == status.HTTP_200_OK

    assert set(ownerless) <= set(dispatched["remove"])


def test_move_to_a_missing_admin_changes_nothing(access_token, ownerless):
    assert _move(access_token, 987654321).status_code == status.HTTP_404_NOT_FOUND
    assert _users(ownerless) == {user_id: (None, UserStatus.active) for user_id in ownerless}


@pytest.mark.parametrize(
    ("users_permissions", "body"),
    [({"read": True}, {}), ({"set_owner": {"scope": 1}}, {}), ({"set_owner": {"scope": 2}}, {"disable_users": True})],
    ids=["none", "own-users-only", "disable-without-update"],
)
def test_move_requires_permissions_on_all_users(access_token, ownerless, target, users_permissions, body):
    password = strong_password("OwnerlessMover")
    mover = create_admin(
        access_token,
        password=password,
        role_id=_create_blocking_role(access_token, permissions={"users": users_permissions}),
    )

    assert _move(_login(mover, password), target["id"], **body).status_code == status.HTTP_403_FORBIDDEN

    assert _users(ownerless) == {user_id: (None, UserStatus.active) for user_id in ownerless}
    _delete(access_token, mover["id"])


def test_admin_limited_to_own_users_sees_none_of_them(access_token, ownerless):
    password = strong_password("OwnUsersOnly")
    role_id = _create_blocking_role(access_token, permissions={"users": {"read": {"scope": 1}}})
    admin = create_admin(access_token, password=password, role_id=role_id)

    assert _listed(_login(admin, password)) == set()
    _delete(access_token, admin["id"])


@pytest.mark.skipif(IS_SQLITE, reason="SQLite allows one writer at a time")
def test_cleanup_keeps_a_user_that_was_just_given_to_an_admin(access_token, ownerless, target, monkeypatch):
    lock_all_subnets = user_crud.lock_all_subnets

    async def assigned_then_locked(db):
        await asyncio.to_thread(_assign_users, target["id"], ownerless[:1])
        await lock_all_subnets(db)

    monkeypatch.setattr(user_crud, "lock_all_subnets", assigned_then_locked)

    response = client.delete("/api/users/expired", params={"target": "ownerless"}, headers=auth_headers(access_token))

    assert response.status_code == status.HTTP_200_OK, response.text
    assert _users(ownerless) == {ownerless[0]: (target["id"], UserStatus.active)}
