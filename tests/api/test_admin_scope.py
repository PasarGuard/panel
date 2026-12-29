"""Scoped `admins` permissions, the actions split from update and delete, and the limits on creating admins."""

import asyncio

import pytest
from fastapi import status
from sqlalchemy import select, update

from app.db.crud.admin import upgrade_admin_to_owner
from app.db.models import Admin, User
from tests.api import TestSession, client
from tests.api.helpers import auth_headers, create_admin, create_user, strong_password, unique_name

OWN = {"scope": 1}
ALL = {"scope": 2}
SELLER_PERMISSIONS = {"users": {"create": True, "read": OWN}}
OWN_ADMINS = {
    "create": True,
    "read": OWN,
    "read_simple": OWN,
    "update": OWN,
    "delete": OWN,
    "reset_usage": OWN,
    "set_status": OWN,
    "set_users_status": OWN,
    "delete_users": OWN,
    "passkeys": OWN,
}


def _create_role(access_token: str, permissions: dict, **extra) -> dict:
    response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={"name": unique_name("role_scope"), "permissions": permissions, **extra},
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    return response.json()


def _login(admin: dict) -> dict[str, str]:
    response = client.post(
        "/api/admin/token",
        data={"username": admin["username"], "password": admin["password"], "grant_type": "password"},
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return auth_headers(response.json()["access_token"])


def _reseller(access_token: str, admins: dict | None = None, **role_kwargs) -> tuple[dict, dict[str, str]]:
    permissions = {**SELLER_PERMISSIONS, "admins": OWN_ADMINS if admins is None else admins}
    role = _create_role(access_token, permissions, **role_kwargs)
    reseller = create_admin(access_token, role_id=role["id"])
    return reseller, _login(reseller)


def _post_admin(headers: dict[str, str], role_id: int, **extra):
    return client.post(
        "/api/admin",
        headers=headers,
        json={
            "username": unique_name("child"),
            "password": strong_password("ChildAdmin"),
            "role_id": role_id,
            **extra,
        },
    )


def _created(response) -> dict:
    assert response.status_code == status.HTTP_201_CREATED, response.text
    return response.json()


def _set_admin(admin_id: int, **values) -> None:
    async def run():
        async with TestSession() as session:
            await session.execute(update(Admin).where(Admin.id == admin_id).values(**values))
            await session.commit()

    asyncio.run(run())


def _parent_id(admin_id: int) -> int | None:
    async def run():
        async with TestSession() as session:
            return (await session.execute(select(Admin.parent_id).where(Admin.id == admin_id))).scalar_one()

    return asyncio.run(run())


def _give_users(access_token: str, admin_id: int, count: int = 1) -> list[int]:
    user_ids = [create_user(access_token)["id"] for _ in range(count)]

    async def run():
        async with TestSession() as session:
            await session.execute(update(User).where(User.id.in_(user_ids)).values(admin_id=admin_id))
            await session.commit()

    asyncio.run(run())
    return user_ids


def _user_owners(user_ids: list[int]) -> set[int | None]:
    async def run():
        async with TestSession() as session:
            return set((await session.execute(select(User.admin_id).where(User.id.in_(user_ids)))).scalars())

    return asyncio.run(run())


@pytest.fixture
def seller_role(access_token) -> dict:
    return _create_role(access_token, SELLER_PERMISSIONS)


@pytest.fixture
def family(access_token, seller_role) -> dict:
    """A reseller with scope OWN on admins, an admin it created, and an admin of someone else."""
    reseller, headers = _reseller(access_token)
    child = _created(_post_admin(headers, seller_role["id"]))
    stranger = create_admin(access_token, role_id=seller_role["id"])
    return {"reseller": reseller, "headers": headers, "child": child, "stranger": stranger}


def test_new_admin_belongs_to_its_creator(family):
    assert family["child"]["parent_id"] == family["reseller"]["id"]
    assert family["stranger"]["parent_id"] is None


def test_scope_own_lists_only_itself_and_its_admins(family):
    expected = {family["reseller"]["id"], family["child"]["id"]}

    listed = client.get("/api/admins", headers=family["headers"]).json()
    simple = client.get("/api/admins/simple", headers=family["headers"], params={"all": True}).json()

    assert {admin["id"] for admin in listed["admins"]} == expected
    assert (listed["total"], listed["active"], listed["disabled"], listed["limited"]) == (2, 2, 0, 0)
    assert {admin["id"] for admin in simple["admins"]} == expected
    assert simple["total"] == 2


def test_scope_own_filters_cannot_reach_other_admins(family):
    stranger = family["stranger"]
    for path, params in (
        ("/api/admins", {"ids": stranger["id"]}),
        ("/api/admins", {"username": stranger["username"]}),
        ("/api/admins/simple", {"ids": stranger["id"]}),
        ("/api/admins/simple", {"search": stranger["username"]}),
    ):
        response = client.get(path, headers=family["headers"], params=params)
        assert response.status_code == status.HTTP_200_OK, response.text
        assert response.json()["admins"] == []
        assert response.json()["total"] == 0


def test_scope_all_still_lists_every_admin(access_token, family):
    _, headers = _reseller(access_token, {"read": ALL, "read_simple": True})

    for path in ("/api/admins", "/api/admins/simple"):
        params = {"username": family["stranger"]["username"], "search": family["stranger"]["username"]}
        listed = client.get(path, headers=headers, params=params).json()["admins"]
        assert [admin["id"] for admin in listed] == [family["stranger"]["id"]]


# The path of every action on one admin, by ID and by username.
_TARGET_REQUESTS = [
    ("PUT", "", {"json": {"note": "scope"}}),
    ("POST", "/users/disable", {}),
    ("POST", "/users/activate", {}),
    ("DELETE", "/users", {}),
    ("POST", "/reset", {}),
    ("GET", "/usage", {}),
    ("DELETE", "", {}),
]


@pytest.mark.parametrize("method,path,kwargs", _TARGET_REQUESTS)
def test_scope_own_covers_every_action_on_an_admin(family, method, path, kwargs):
    for key in ("id", "username"):
        stranger = f"/api/admin/by-{key}/{family['stranger'][key]}{path}"
        response = client.request(method, stranger, headers=family["headers"], **kwargs)
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.text

    response = client.request(
        method, f"/api/admin/{family['stranger']['id']}{path}", headers=family["headers"], **kwargs
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.text

    child = f"/api/admin/by-id/{family['child']['id']}{path}"
    response = client.request(method, child, headers=family["headers"], **kwargs)
    assert response.is_success, response.text


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/api/admins/bulk/reset"),
        ("POST", "/api/admins/bulk/disable"),
        ("POST", "/api/admins/bulk/enable"),
        ("POST", "/api/admins/bulk/users/disable"),
        ("POST", "/api/admins/bulk/users/activate"),
        ("DELETE", "/api/admins/bulk/users"),
        ("POST", "/api/admins/bulk/delete"),
    ],
)
def test_scope_own_covers_bulk_actions(family, method, path):
    ids = [family["child"]["id"], family["stranger"]["id"]]
    response = client.request(method, path, headers=family["headers"], json={"ids": ids})
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.text

    response = client.request(method, path, headers=family["headers"], json={"ids": ids[:1]})
    assert response.status_code == status.HTTP_200_OK, response.text


def test_scope_own_covers_passkeys(family):
    child = client.get(f"/api/admin/passkey/admins/{family['child']['id']}", headers=family["headers"])
    stranger = client.get(f"/api/admin/passkey/admins/{family['stranger']['id']}", headers=family["headers"])

    assert child.status_code == status.HTTP_200_OK, child.text
    assert stranger.status_code == status.HTTP_404_NOT_FOUND, stranger.text


def test_scope_own_covers_statistics_of_other_admins(access_token, seller_role):
    role = _create_role(
        access_token,
        {**SELLER_PERMISSIONS, "admins": {"create": True, "read": OWN}, "system": {"read": True}},
    )
    headers = _login(create_admin(access_token, role_id=role["id"]))
    child = _created(_post_admin(headers, seller_role["id"]))
    stranger = create_admin(access_token, role_id=seller_role["id"])

    for admin, expected in ((child, status.HTTP_200_OK), (stranger, status.HTTP_404_NOT_FOUND)):
        for path, params in (
            ("/api/users/sub_update/chart", {"admin_id": admin["id"]}),
            ("/api/users/usage", {"admin": admin["username"]}),
            ("/api/system/users", {"admin_username": admin["username"]}),
        ):
            response = client.get(path, headers=headers, params=params)
            assert response.status_code == expected, (path, response.text)


def test_webhook_is_hidden_outside_the_update_scope(access_token, seller_role):
    webhook = "https://discord.com/api/webhooks/1/scope"
    _, headers = _reseller(access_token, {**OWN_ADMINS, "read": ALL})
    child = _created(_post_admin(headers, seller_role["id"], discord_webhook=webhook))
    stranger = create_admin(access_token, role_id=seller_role["id"])
    _set_admin(stranger["id"], discord_webhook=webhook)

    def shown(admin: dict) -> str | None:
        response = client.get("/api/admins", headers=headers, params={"username": admin["username"]})
        return response.json()["admins"][0]["discord_webhook"]

    assert shown(child) == webhook
    assert shown(stranger) is None


def test_changing_the_status_needs_set_status(access_token, seller_role):
    _, headers = _reseller(access_token, {**OWN_ADMINS, "set_status": False})
    child = _created(_post_admin(headers, seller_role["id"]))
    url = f"/api/admin/by-id/{child['id']}"

    # The status the admin already has is not a change.
    same = client.put(url, headers=headers, json={"status": "active", "note": "same status"})
    assert same.status_code == status.HTTP_200_OK, same.text

    denied = client.put(url, headers=headers, json={"status": "disabled"})
    assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.text
    bulk = client.post("/api/admins/bulk/disable", headers=headers, json={"ids": [child["id"]]})
    assert bulk.status_code == status.HTTP_403_FORBIDDEN, bulk.text


def test_set_status_does_not_need_update(access_token, seller_role):
    _, headers = _reseller(access_token, {"create": True, "set_status": OWN})
    child = _created(_post_admin(headers, seller_role["id"]))

    edited = client.put(f"/api/admin/by-id/{child['id']}", headers=headers, json={"note": "no"})
    assert edited.status_code == status.HTTP_403_FORBIDDEN
    for action in ("disable", "enable"):
        response = client.post(f"/api/admins/bulk/{action}", headers=headers, json={"ids": [child["id"]]})
        assert response.status_code == status.HTTP_200_OK, response.text
        assert response.json()["count"] == 1


def test_deleting_the_users_with_the_admin_needs_delete_users(access_token, seller_role):
    _, headers = _reseller(access_token, {**OWN_ADMINS, "delete_users": False})
    child = _created(_post_admin(headers, seller_role["id"]))
    url = f"/api/admin/by-id/{child['id']}"

    for response in (
        client.delete(url, headers=headers, params={"users_action": "delete"}),
        client.request(
            "POST", "/api/admins/bulk/delete", headers=headers, json={"ids": [child["id"]], "users_action": "delete"}
        ),
        client.delete(f"{url}/users", headers=headers),
    ):
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.text

    assert client.delete(url, headers=headers).status_code == status.HTTP_204_NO_CONTENT


@pytest.mark.parametrize("bulk", [False, True])
def test_scope_own_cannot_leave_users_without_an_owner(access_token, seller_role, family, bulk):
    child = family["child"]
    user_ids = _give_users(access_token, child["id"])

    if bulk:
        response = client.post("/api/admins/bulk/delete", headers=family["headers"], json={"ids": [child["id"]]})
    else:
        response = client.delete(f"/api/admin/by-id/{child['id']}", headers=family["headers"])

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.text
    assert _user_owners(user_ids) == {child["id"]}
    # The owner still decides.
    url = f"/api/admin/by-id/{child['id']}"
    assert client.delete(url, headers=auth_headers(access_token)).status_code == status.HTTP_204_NO_CONTENT
    assert _user_owners(user_ids) == {None}


def _user_moving_reseller(access_token: str, **role_kwargs) -> tuple[dict, dict[str, str]]:
    users = {**SELLER_PERMISSIONS["users"], "set_owner": OWN, "update": OWN}
    role = _create_role(access_token, {"users": users, "admins": OWN_ADMINS}, **role_kwargs)
    reseller = create_admin(access_token, role_id=role["id"])
    return reseller, _login(reseller)


@pytest.mark.parametrize("to_itself", [True, False])
def test_scope_own_moves_users_among_its_own_admins(access_token, seller_role, to_itself):
    reseller, headers = _user_moving_reseller(access_token)
    child, sibling = (_created(_post_admin(headers, seller_role["id"])) for _ in range(2))
    user_ids = _give_users(access_token, child["id"], count=2)
    target_id = reseller["id"] if to_itself else sibling["id"]

    response = client.delete(
        f"/api/admin/by-id/{child['id']}",
        headers=headers,
        params={"users_action": "transfer", "transfer_to": target_id, "disable_users": True},
    )

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert _user_owners(user_ids) == {target_id}


def test_scope_own_cannot_move_users_to_or_from_other_admins(access_token, seller_role):
    _, headers = _user_moving_reseller(access_token)
    child = _created(_post_admin(headers, seller_role["id"]))
    stranger = create_admin(access_token, role_id=seller_role["id"])
    user_ids = _give_users(access_token, child["id"])

    response = client.delete(
        f"/api/admin/by-id/{child['id']}",
        headers=headers,
        params={"users_action": "transfer", "transfer_to": stranger["id"]},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.text
    assert _user_owners(user_ids) == {child["id"]}

    # All admins may be deleted here, but the users of a stranger are still not its own.
    users = {**SELLER_PERMISSIONS["users"], "set_owner": OWN}
    role = _create_role(access_token, {"users": users, "admins": {"delete": ALL}})
    remover = create_admin(access_token, role_id=role["id"])
    response = client.delete(
        f"/api/admin/by-id/{child['id']}",
        headers=_login(remover),
        params={"users_action": "transfer", "transfer_to": remover["id"]},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.text
    assert _user_owners(user_ids) == {child["id"]}


def test_scope_own_moves_users_only_within_max_users(access_token):
    role = _create_role(access_token, SELLER_PERMISSIONS, limits={"max_users": 2})
    reseller, headers = _user_moving_reseller(access_token, limits={"max_users": 2})
    child = _created(_post_admin(headers, role["id"]))
    user_ids = _give_users(access_token, child["id"], count=2)
    own_user_ids = _give_users(access_token, reseller["id"])
    url = f"/api/admin/by-id/{child['id']}"
    params = {"users_action": "transfer", "transfer_to": reseller["id"]}

    response = client.delete(url, headers=headers, params=params)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.text
    assert "user limit (2)" in response.json()["detail"]
    assert _user_owners(user_ids) == {child["id"]}

    client.delete(f"/api/user/by-id/{own_user_ids[0]}", headers=auth_headers(access_token))
    assert client.delete(url, headers=headers, params=params).status_code == status.HTTP_204_NO_CONTENT
    assert _user_owners(user_ids) == {reseller["id"]}


def test_only_the_owner_sets_the_parent(access_token, family, seller_role):
    child, stranger, reseller = family["child"], family["stranger"], family["reseller"]

    for parent_id in (stranger["id"], 0):
        moved = client.put(f"/api/admin/by-id/{child['id']}", headers=family["headers"], json={"parent_id": parent_id})
        assert moved.status_code == status.HTTP_403_FORBIDDEN, moved.text
        created = _post_admin(family["headers"], seller_role["id"], parent_id=parent_id)
        assert created.status_code == status.HTTP_403_FORBIDDEN, created.text
    # Naming the parent it gets anyway is fine.
    _created(_post_admin(family["headers"], seller_role["id"], parent_id=reseller["id"]))

    owner = auth_headers(access_token)
    adopted = client.put(f"/api/admin/by-id/{stranger['id']}", headers=owner, json={"parent_id": reseller["id"]})
    assert adopted.status_code == status.HTTP_200_OK, adopted.text
    assert adopted.json()["parent_id"] == reseller["id"]
    listed = client.get("/api/admins", headers=family["headers"], params={"ids": stranger["id"]}).json()
    assert listed["total"] == 1

    released = client.put(f"/api/admin/by-id/{stranger['id']}", headers=owner, json={"parent_id": 0})
    assert released.json()["parent_id"] is None
    # Leaving it out changes nothing.
    client.put(f"/api/admin/by-id/{child['id']}", headers=owner, json={"note": "kept"})
    assert _parent_id(child["id"]) == reseller["id"]


def test_parent_must_be_another_existing_admin(access_token, seller_role):
    owner = auth_headers(access_token)
    admin = create_admin(access_token, role_id=seller_role["id"])
    url = f"/api/admin/by-id/{admin['id']}"

    itself = client.put(url, headers=owner, json={"parent_id": admin["id"]})
    missing = client.put(url, headers=owner, json={"parent_id": 999_999})
    negative = client.put(url, headers=owner, json={"parent_id": -1})

    assert itself.status_code == status.HTTP_400_BAD_REQUEST, itself.text
    assert missing.status_code == status.HTTP_404_NOT_FOUND, missing.text
    assert negative.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, negative.text


def test_an_admin_that_becomes_the_owner_leaves_its_parent(family):
    async def run():
        async with TestSession() as session:
            promoted = await upgrade_admin_to_owner(session, family["child"]["username"])
            parent_id = promoted.parent_id
            # Other tests expect no owner in the database.
            promoted.role_id = 3
            await session.commit()
            return parent_id

    assert asyncio.run(run()) is None


@pytest.mark.parametrize("users_action", ["keep", "delete"])
def test_deleting_an_admin_hands_its_admins_to_its_parent(access_token, family, users_action):
    owner = auth_headers(access_token)
    reseller, child, stranger = family["reseller"], family["child"], family["stranger"]

    # SQLite can give a freed ID to the next admin, so no admin may keep a deleted parent.
    _set_admin(reseller["id"], parent_id=stranger["id"])
    url = f"/api/admin/by-id/{reseller['id']}"
    response = client.delete(url, headers=owner, params={"users_action": users_action})
    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
    assert _parent_id(child["id"]) == stranger["id"]

    client.delete(f"/api/admin/by-id/{stranger['id']}", headers=owner)
    assert _parent_id(child["id"]) is None


def test_bulk_deletion_skips_parents_that_are_deleted_too(access_token, seller_role):
    owner = auth_headers(access_token)
    top, middle, bottom, child = (create_admin(access_token, role_id=seller_role["id"]) for _ in range(4))
    for admin, parent in ((middle, top), (bottom, middle), (child, bottom)):
        _set_admin(admin["id"], parent_id=parent["id"])

    response = client.post("/api/admins/bulk/delete", headers=owner, json={"ids": [middle["id"], bottom["id"]]})

    assert response.status_code == status.HTTP_200_OK, response.text
    assert _parent_id(child["id"]) == top["id"]


@pytest.mark.parametrize("delete_both", [False, True])
def test_deleting_admins_that_belong_to_each_other(access_token, seller_role, delete_both):
    first, second, child = (create_admin(access_token, role_id=seller_role["id"]) for _ in range(3))
    for admin, parent in ((first, second), (second, first), (child, second)):
        _set_admin(admin["id"], parent_id=parent["id"])

    ids = [second["id"], first["id"]] if delete_both else [second["id"]]
    response = client.post("/api/admins/bulk/delete", headers=auth_headers(access_token), json={"ids": ids})

    assert response.status_code == status.HTTP_200_OK, response.text
    if delete_both:
        assert _parent_id(child["id"]) is None
    else:
        assert _parent_id(child["id"]) == first["id"]
        assert _parent_id(first["id"]) is None


def test_max_admins_cannot_be_dodged_by_deleting_an_admin_in_between(access_token):
    reseller, headers = _reseller(access_token, limits={"max_admins": 1})
    role_id = reseller["role"]["id"]
    password = strong_password("MiddleAdmin")
    middle = _created(_post_admin(headers, role_id, password=password))
    middle_headers = _login({"username": middle["username"], "password": password})
    bottom = _created(_post_admin(middle_headers, role_id))

    deleted = client.delete(f"/api/admin/by-id/{middle['id']}", headers=headers)
    assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.text

    assert _parent_id(bottom["id"]) == reseller["id"]
    assert _post_admin(headers, role_id).status_code == status.HTTP_400_BAD_REQUEST


def test_max_admins_limits_the_admins_of_an_admin(access_token, seller_role):
    reseller, headers = _reseller(access_token, limits={"max_admins": 1})

    child = _created(_post_admin(headers, seller_role["id"]))
    full = _post_admin(headers, seller_role["id"])
    assert full.status_code == status.HTTP_400_BAD_REQUEST, full.text
    assert "Admin limit reached (1)" in full.text

    # A per-admin override wins over the role, and a deleted admin frees its place.
    _set_admin(reseller["id"], permission_overrides={"max_admins": 2})
    _created(_post_admin(headers, seller_role["id"]))
    assert _post_admin(headers, seller_role["id"]).status_code == status.HTTP_400_BAD_REQUEST
    assert client.delete(f"/api/admin/by-id/{child['id']}", headers=headers).status_code == status.HTTP_204_NO_CONTENT
    _created(_post_admin(headers, seller_role["id"]))


def test_max_admins_is_part_of_the_ceiling_only_for_roles_that_create_admins(access_token):
    _, headers = _reseller(access_token, limits={"max_admins": 5})
    permissions = {**SELLER_PERMISSIONS, "admins": {"create": True}}
    unlimited = _create_role(access_token, permissions)
    smaller = _create_role(access_token, permissions, limits={"max_admins": 3})

    assert _post_admin(headers, unlimited["id"]).status_code == status.HTTP_403_FORBIDDEN
    _created(_post_admin(headers, smaller["id"]))


def test_allowed_roles_limit_what_an_admin_can_assign(access_token, seller_role):
    other = _create_role(access_token, SELLER_PERMISSIONS)
    _, headers = _reseller(access_token, access={"allowed_role_ids": [seller_role["id"]]})

    child = _created(_post_admin(headers, seller_role["id"]))
    assert _post_admin(headers, other["id"]).status_code == status.HTTP_403_FORBIDDEN

    url = f"/api/admin/by-id/{child['id']}"
    promoted = client.put(url, headers=headers, json={"role_id": other["id"]})
    assert promoted.status_code == status.HTTP_403_FORBIDDEN, promoted.text

    # An admin that already has another role can still be edited, as long as the role stays.
    _set_admin(child["id"], role_id=other["id"])
    edited = client.put(url, headers=headers, json={"role_id": other["id"], "note": "edited"})
    assert edited.status_code == status.HTTP_200_OK, edited.text


def test_allowed_roles_cannot_be_widened_through_another_admin(access_token, seller_role):
    _, headers = _reseller(access_token)
    permissions = {**SELLER_PERMISSIONS, "admins": {"create": True}}
    any_role = _create_role(access_token, permissions)
    _, limited_headers = _reseller(access_token, access={"allowed_role_ids": [seller_role["id"], any_role["id"]]})

    _created(_post_admin(headers, any_role["id"]))
    assert _post_admin(limited_headers, any_role["id"]).status_code == status.HTTP_403_FORBIDDEN


def test_simple_role_list_shows_only_assignable_roles(access_token, seller_role):
    role = _create_role(
        access_token,
        {"admins": OWN_ADMINS, "admin_roles": {"read_simple": True}},
        access={"allowed_role_ids": [seller_role["id"]]},
    )
    headers = _login(create_admin(access_token, role_id=role["id"]))

    listed = client.get("/api/admin-roles/simple", headers=headers).json()
    assert [item["id"] for item in listed["roles"]] == [seller_role["id"]]
    assert listed["total"] == 1


@pytest.mark.parametrize(
    ("permissions", "expected"),
    [
        ({"admins": {"create": True}}, status.HTTP_200_OK),
        ({"admins": {"update": OWN}}, status.HTTP_200_OK),
        ({"admins": {"read": OWN}}, status.HTTP_403_FORBIDDEN),
    ],
)
def test_simple_role_list_is_open_to_admins_that_assign_roles(access_token, permissions, expected):
    role = _create_role(access_token, permissions)
    headers = _login(create_admin(access_token, role_id=role["id"]))

    assert client.get("/api/admin-roles/simple", headers=headers).status_code == expected
    assert client.get("/api/admin-roles", headers=headers).status_code == status.HTTP_403_FORBIDDEN


def test_deleting_a_role_drops_it_from_allowlists(access_token):
    removed = _create_role(access_token, SELLER_PERMISSIONS)
    role = _create_role(access_token, {"admins": OWN_ADMINS}, access={"allowed_role_ids": [removed["id"]]})

    owner = auth_headers(access_token)
    response = client.delete(f"/api/admin-role/{removed['id']}", headers=owner)
    assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

    # Left empty it allows no role; it must not become "all roles".
    access = client.get(f"/api/admin-role/{role['id']}", headers=owner).json()["access"]
    assert access["allowed_role_ids"] == []
