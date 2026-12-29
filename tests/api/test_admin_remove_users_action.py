"""Deleting admins with a users_action: keep, move (and disable) or delete their users."""

import asyncio

import pytest
from fastapi import status
from sqlalchemy import select, update

from app.db.models import Admin, AdminRole, AdminStatus, User, UserStatus
from app.operation import admin as admin_operation, admin_sync
from tests.api import IS_SQLITE, TestSession, client
from tests.api.helpers import auth_headers, create_admin, create_user, strong_password, unique_name


def _assign_users(admin_id: int, user_ids: list[int], **values) -> None:
    async def run():
        async with TestSession() as session:
            await session.execute(update(User).where(User.id.in_(user_ids)).values(admin_id=admin_id, **values))
            await session.commit()

    asyncio.run(run())


def _set_admin(admin_id: int, **values) -> None:
    async def run():
        async with TestSession() as session:
            await session.execute(update(Admin).where(Admin.id == admin_id).values(**values))
            await session.commit()

    asyncio.run(run())


def _set_user(user_id: int, **values) -> None:
    async def run():
        async with TestSession() as session:
            await session.execute(update(User).where(User.id == user_id).values(**values))
            await session.commit()

    asyncio.run(run())


def _users(user_ids: list[int]) -> dict[int, tuple[int | None, UserStatus]]:
    async def run():
        async with TestSession() as session:
            rows = (
                await session.execute(select(User.id, User.admin_id, User.status).where(User.id.in_(user_ids)))
            ).all()
            return {row.id: (row.admin_id, row.status) for row in rows}

    return asyncio.run(run())


def _admin_row(admin_id: int) -> tuple[int, AdminStatus] | None:
    async def run():
        async with TestSession() as session:
            row = (await session.execute(select(Admin.used_traffic, Admin.status).where(Admin.id == admin_id))).first()
            return (row.used_traffic, row.status) if row else None

    return asyncio.run(run())


def _admin_with_users(access_token: str, count: int = 2, **user_values) -> tuple[dict, list[int]]:
    admin = create_admin(access_token)
    user_ids = [create_user(access_token)["id"] for _ in range(count)]
    _assign_users(admin["id"], user_ids, **user_values)
    return admin, user_ids


def _delete(access_token: str, admin_id: int, **params):
    return client.delete(f"/api/admin/by-id/{admin_id}", headers=auth_headers(access_token), params=params)


def _cleanup_users(access_token: str, user_ids: list[int]) -> None:
    for user_id in user_ids:
        client.delete(f"/api/user/by-id/{user_id}", headers=auth_headers(access_token))


def _record_node_dispatch(monkeypatch) -> dict[str, list[int]]:
    """Record the user IDs sent to nodes, instead of dispatching them."""
    dispatched = {"remove": [], "sync": []}

    def recorder(kind):
        async def dispatch(users, *, await_dispatch=False):
            dispatched[kind].extend(user.id for user in users)

        return dispatch

    monkeypatch.setattr(admin_operation, "sync_remove_users", recorder("remove"))
    monkeypatch.setattr(admin_sync, "sync_remove_users", recorder("remove"))
    monkeypatch.setattr(admin_sync, "sync_users", recorder("sync"))
    return dispatched


def _create_blocking_role(access_token: str, permissions: dict | None = None) -> int:
    response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("remove_role"),
            "permissions": permissions or {},
            "disconnect_users_when_limited": True,
            "disconnect_users_when_disabled": True,
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    return response.json()["id"]


def test_delete_admin_keeps_users_by_default(access_token):
    admin, user_ids = _admin_with_users(access_token)

    response = _delete(access_token, admin["id"])

    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert _admin_row(admin["id"]) is None
    assert _users(user_ids) == {user_id: (None, UserStatus.active) for user_id in user_ids}
    _cleanup_users(access_token, user_ids)


def test_delete_admin_transfers_users_and_traffic(access_token, monkeypatch):
    _record_node_dispatch(monkeypatch)
    admin, user_ids = _admin_with_users(access_token, used_traffic=100)
    target = create_admin(access_token)
    _set_admin(target["id"], used_traffic=50)

    response = _delete(access_token, admin["id"], users_action="transfer", transfer_to=target["id"])

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert _admin_row(admin["id"]) is None
    assert _users(user_ids) == {user_id: (target["id"], UserStatus.active) for user_id in user_ids}
    assert _admin_row(target["id"]) == (250, AdminStatus.active)
    _cleanup_users(access_token, user_ids)
    _delete(access_token, target["id"])


def test_transfer_limits_target_over_its_data_limit(access_token, monkeypatch):
    _record_node_dispatch(monkeypatch)
    admin, user_ids = _admin_with_users(access_token, used_traffic=600)
    target = create_admin(access_token)
    _set_admin(target["id"], data_limit=1000)

    response = _delete(access_token, admin["id"], users_action="transfer", transfer_to=target["id"])

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert _admin_row(target["id"]) == (1200, AdminStatus.limited)
    _cleanup_users(access_token, user_ids)
    _delete(access_token, target["id"])


def test_transfer_from_blocked_admin_restores_users_on_nodes(access_token, monkeypatch):
    dispatched = _record_node_dispatch(monkeypatch)
    role_id = _create_blocking_role(access_token)
    admin = create_admin(access_token, role_id=role_id)
    user_ids = [create_user(access_token)["id"] for _ in range(2)]
    _assign_users(admin["id"], user_ids)
    _set_admin(admin["id"], status=AdminStatus.disabled)
    target = create_admin(access_token)

    response = _delete(access_token, admin["id"], users_action="transfer", transfer_to=target["id"])

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert sorted(dispatched["sync"]) == sorted(user_ids)
    assert dispatched["remove"] == []
    _cleanup_users(access_token, user_ids)
    _delete(access_token, target["id"])


def test_transfer_to_blocked_admin_removes_users_from_nodes(access_token, monkeypatch):
    dispatched = _record_node_dispatch(monkeypatch)
    admin, user_ids = _admin_with_users(access_token)
    role_id = _create_blocking_role(access_token)
    target = create_admin(access_token, role_id=role_id)
    _set_admin(target["id"], status=AdminStatus.disabled)

    response = _delete(access_token, admin["id"], users_action="transfer", transfer_to=target["id"])

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert sorted(dispatched["remove"]) == sorted(user_ids)
    assert dispatched["sync"] == []
    _cleanup_users(access_token, user_ids)
    _delete(access_token, target["id"])


def test_transfer_can_disable_the_users_too(access_token, monkeypatch):
    dispatched = _record_node_dispatch(monkeypatch)
    admin, user_ids = _admin_with_users(access_token, count=3, used_traffic=100)
    limited_user_id = user_ids[2]
    _set_user(limited_user_id, status=UserStatus.limited)
    target = create_admin(access_token)

    response = _delete(access_token, admin["id"], users_action="transfer", transfer_to=target["id"], disable_users=True)

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert _users(user_ids) == {
        user_ids[0]: (target["id"], UserStatus.disabled),
        user_ids[1]: (target["id"], UserStatus.disabled),
        limited_user_id: (target["id"], UserStatus.limited),
    }
    assert _admin_row(target["id"]) == (300, AdminStatus.active)
    assert sorted(dispatched["remove"]) == sorted(user_ids[:2])
    _cleanup_users(access_token, user_ids)
    _delete(access_token, target["id"])


def test_delete_admin_deletes_users(access_token, monkeypatch):
    dispatched = _record_node_dispatch(monkeypatch)
    admin, user_ids = _admin_with_users(access_token)
    _set_user(user_ids[1], status=UserStatus.disabled)

    response = _delete(access_token, admin["id"], users_action="delete")

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert _users(user_ids) == {}
    # Only the user that nodes still served has to be removed from them.
    assert dispatched["remove"] == [user_ids[0]]


def test_bulk_delete_transfers_users_of_all_admins(access_token, monkeypatch):
    _record_node_dispatch(monkeypatch)
    admin_a, users_a = _admin_with_users(access_token, count=1)
    admin_b, users_b = _admin_with_users(access_token, count=2)
    target = create_admin(access_token)

    response = client.post(
        "/api/admins/bulk/delete",
        headers=auth_headers(access_token),
        json={"ids": [admin_a["id"], admin_b["id"]], "users_action": "transfer", "transfer_to": target["id"]},
    )

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["count"] == 2
    assert body["users_action"] == "transfer"
    assert body["users_count"] == 3
    assert {owner for owner, _ in _users(users_a + users_b).values()} == {target["id"]}
    _cleanup_users(access_token, users_a + users_b)
    _delete(access_token, target["id"])


def test_bulk_delete_rejects_transfer_to_a_deleted_admin(access_token):
    admin_a, users_a = _admin_with_users(access_token, count=1)
    admin_b = create_admin(access_token)

    response = client.post(
        "/api/admins/bulk/delete",
        headers=auth_headers(access_token),
        json={"ids": [admin_a["id"], admin_b["id"]], "users_action": "transfer", "transfer_to": admin_b["id"]},
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert _admin_row(admin_a["id"]) is not None
    assert _users(users_a)[users_a[0]][0] == admin_a["id"]
    _delete(access_token, admin_a["id"], users_action="delete")
    _delete(access_token, admin_b["id"])


def test_invalid_transfer_options_change_nothing(access_token):
    admin, user_ids = _admin_with_users(access_token, count=1)

    cases = [
        ({"users_action": "transfer"}, status.HTTP_400_BAD_REQUEST),
        ({"users_action": "delete", "transfer_to": 1}, status.HTTP_400_BAD_REQUEST),
        ({"users_action": "delete", "disable_users": True}, status.HTTP_400_BAD_REQUEST),
        ({"disable_users": True}, status.HTTP_400_BAD_REQUEST),
        ({"users_action": "transfer", "transfer_to": admin["id"]}, status.HTTP_400_BAD_REQUEST),
        ({"users_action": "transfer", "transfer_to": 987654321}, status.HTTP_404_NOT_FOUND),
    ]
    for params, expected in cases:
        response = _delete(access_token, admin["id"], **params)
        assert response.status_code == expected, (params, response.text)

    assert _admin_row(admin["id"]) is not None
    assert _users(user_ids) == {user_ids[0]: (admin["id"], UserStatus.active)}
    _delete(access_token, admin["id"], users_action="delete")


@pytest.mark.parametrize(
    ("users_permissions", "options"),
    [({}, {}), ({"set_owner": {"scope": 2}}, {"disable_users": True})],
    ids=["move", "move-and-disable"],
)
def test_transfer_requires_permissions_on_all_users(access_token, users_permissions, options):
    permissions = {"admins": {"read": True, "delete": True, "delete_users": True}, "users": users_permissions}
    role_id = _create_blocking_role(access_token, permissions=permissions)
    password = strong_password("RemoverAdmin")
    remover = create_admin(access_token, password=password, role_id=role_id)
    login = client.post(
        "/api/admin/token",
        data={"username": remover["username"], "password": password, "grant_type": "password"},
    )
    assert login.status_code == status.HTTP_200_OK
    remover_token = login.json()["access_token"]
    admin, user_ids = _admin_with_users(access_token, count=1)
    # An admin may only delete admins that hold no more privileges than itself
    _set_admin(admin["id"], role_id=role_id)
    target = create_admin(access_token)

    transfer = _delete(remover_token, admin["id"], users_action="transfer", transfer_to=target["id"], **options)

    assert transfer.status_code == status.HTTP_403_FORBIDDEN, transfer.text
    denied = "users.update" if options else "users.set_owner"
    assert transfer.json()["detail"] == f"Permission denied: {denied} (scope: all)"
    assert _users(user_ids) == {user_ids[0]: (admin["id"], UserStatus.active)}

    # Deleting the users needs admins.delete_users instead, like DELETE /api/admin/by-id/{id}/users.
    assert _delete(remover_token, admin["id"], users_action="delete").status_code == status.HTTP_204_NO_CONTENT
    assert _users(user_ids) == {}
    for leftover in (target, remover):
        _delete(access_token, leftover["id"])

    async def drop_role():
        async with TestSession() as session:
            role = await session.get(AdminRole, role_id)
            await session.delete(role)
            await session.commit()

    asyncio.run(drop_role())


def test_set_owner_restores_users_of_blocked_admin_on_nodes(access_token, monkeypatch):
    dispatched = _record_node_dispatch(monkeypatch)
    role_id = _create_blocking_role(access_token)
    old_owner = create_admin(access_token, role_id=role_id)
    user_ids = [create_user(access_token)["id"] for _ in range(2)]
    _assign_users(old_owner["id"], user_ids)
    _set_admin(old_owner["id"], status=AdminStatus.disabled)
    new_owner = create_admin(access_token)

    single = client.put(
        f"/api/user/by-id/{user_ids[0]}/set_owner",
        headers=auth_headers(access_token),
        params={"admin_username": new_owner["username"]},
    )
    bulk = client.put(
        "/api/users/bulk/set_owner",
        headers=auth_headers(access_token),
        json={"ids": [user_ids[1]], "admin_username": new_owner["username"]},
    )

    assert single.status_code == status.HTTP_200_OK, single.text
    assert bulk.status_code == status.HTTP_200_OK, bulk.text
    assert sorted(dispatched["sync"]) == sorted(user_ids)
    _cleanup_users(access_token, user_ids)
    _delete(access_token, new_owner["id"])
    _delete(access_token, old_owner["id"])


def _after_validation(monkeypatch, change) -> None:
    """Run ``change`` in another session after the admins were validated and before they are locked."""
    lock_admins = admin_operation.lock_admins

    async def changed_then_locked(db, admin_ids):
        await asyncio.to_thread(change)
        return await lock_admins(db, admin_ids)

    monkeypatch.setattr(admin_operation, "lock_admins", changed_then_locked)


@pytest.mark.skipif(IS_SQLITE, reason="SQLite allows one writer at a time")
@pytest.mark.parametrize("change", ["move", "move-and-disable", "delete"])
def test_user_that_arrives_after_validation_is_included(access_token, monkeypatch, change):
    dispatched = _record_node_dispatch(monkeypatch)
    admin, user_ids = _admin_with_users(access_token, count=1)
    target = create_admin(access_token)
    late_user_id = create_user(access_token)["id"]
    _after_validation(monkeypatch, lambda: _assign_users(admin["id"], [late_user_id]))
    params = {"users_action": "delete"}
    if change != "delete":
        params = {
            "users_action": "transfer",
            "transfer_to": target["id"],
            "disable_users": change == "move-and-disable",
        }

    response = _delete(access_token, admin["id"], **params)

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    all_ids = [*user_ids, late_user_id]
    new_status = UserStatus.disabled if change == "move-and-disable" else UserStatus.active
    moved = {user_id: (target["id"], new_status) for user_id in all_ids}
    assert _users(all_ids) == ({} if change == "delete" else moved)
    assert sorted(dispatched["remove"]) == ([] if change == "move" else sorted(all_ids))
    _cleanup_users(access_token, all_ids)
    _delete(access_token, target["id"])


@pytest.mark.skipif(IS_SQLITE, reason="SQLite allows one writer at a time")
@pytest.mark.parametrize("users_action", ["keep", "delete"])
def test_admin_that_got_more_rights_after_validation_is_kept(access_token, monkeypatch, users_action):
    password = strong_password("RemoverAdmin")
    role_id = _create_blocking_role(access_token, permissions={"admins": {"read": True, "delete": True}})
    remover = create_admin(access_token, password=password, role_id=role_id)
    login = client.post(
        "/api/admin/token",
        data={"username": remover["username"], "password": password, "grant_type": "password"},
    )
    admin, user_ids = _admin_with_users(access_token, count=1)
    full_role_id = admin["role"]["id"]
    _set_admin(admin["id"], role_id=role_id)
    _after_validation(monkeypatch, lambda: _set_admin(admin["id"], role_id=full_role_id))

    response = _delete(login.json()["access_token"], admin["id"], users_action=users_action)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.text
    assert _users(user_ids) == {user_ids[0]: (admin["id"], UserStatus.active)}
    monkeypatch.undo()
    _delete(access_token, admin["id"], users_action="delete")
    _delete(access_token, remover["id"])


@pytest.mark.skipif(IS_SQLITE, reason="SQLite allows one writer at a time")
def test_transfer_sees_an_admin_disabled_after_validation(access_token, monkeypatch):
    """The admin's users were just taken off the nodes, so they must come back under the new admin."""
    dispatched = _record_node_dispatch(monkeypatch)
    role_id = _create_blocking_role(access_token)
    admin, user_ids = _admin_with_users(access_token, count=2)
    _set_admin(admin["id"], role_id=role_id)
    target = create_admin(access_token)
    _after_validation(monkeypatch, lambda: _set_admin(admin["id"], status=AdminStatus.disabled))

    response = _delete(access_token, admin["id"], users_action="transfer", transfer_to=target["id"])

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert sorted(dispatched["sync"]) == sorted(user_ids)
    _cleanup_users(access_token, user_ids)
    _delete(access_token, target["id"])
