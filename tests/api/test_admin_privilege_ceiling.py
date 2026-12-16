"""A non-owner admin must not grant, or manage, more privileges than it holds itself."""

import asyncio

from fastapi import status
from sqlalchemy import update

from app.db.models import Admin
from tests.api import TestSession, client
from tests.api.helpers import OPERATOR_ROLE_ID, auth_headers, create_admin, strong_password, unique_name

ADMINISTRATOR_ROLE_ID = 2

# Can manage admins and its own users, but nothing else.
RESELLER_PERMISSIONS = {
    "admins": {
        "create": True,
        "read": True,
        "read_simple": True,
        "update": True,
        "delete": True,
        "reset_usage": True,
    },
    "users": {"create": True, "read": {"scope": 1}, "update": {"scope": 1}, "delete": {"scope": 1}},
}


def _set_data_limit(username: str, data_limit: int) -> None:
    async def _update() -> None:
        async with TestSession() as session:
            await session.execute(update(Admin).where(Admin.username == username).values(data_limit=data_limit))
            await session.commit()

    asyncio.run(_update())


def _login(username: str, password: str) -> dict[str, str]:
    response = client.post(
        "/api/admin/token",
        data={"username": username, "password": password, "grant_type": "password"},
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return auth_headers(response.json()["access_token"])


def _create_role(
    access_token: str,
    permissions: dict,
    *,
    limits: dict | None = None,
    features: dict | None = None,
    access: dict | None = None,
) -> dict:
    response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("role_ceiling"),
            "permissions": permissions,
            "limits": limits or {},
            "features": features or {},
            "access": access or {},
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    return response.json()


def _reseller(access_token: str, **role_kwargs) -> tuple[dict, dict[str, str]]:
    role = _create_role(access_token, role_kwargs.pop("permissions", RESELLER_PERMISSIONS), **role_kwargs)
    reseller = create_admin(access_token, role_id=role["id"])
    return role, _login(reseller["username"], reseller["password"])


def _post_admin(headers: dict[str, str], role_id: int, **extra) -> tuple[int, str]:
    username = unique_name("child")
    response = client.post(
        "/api/admin",
        headers=headers,
        json={"username": username, "password": strong_password("ChildAdmin"), "role_id": role_id, **extra},
    )
    return response.status_code, username


def test_reseller_cannot_create_admin_with_stronger_role(access_token):
    _, headers = _reseller(access_token)

    code, _ = _post_admin(headers, ADMINISTRATOR_ROLE_ID)
    assert code == status.HTTP_403_FORBIDDEN


def test_reseller_can_create_admin_with_equal_or_weaker_role(access_token):
    role, headers = _reseller(access_token)
    weaker = _create_role(access_token, {"users": {"create": True, "read": {"scope": 1}}})

    assert _post_admin(headers, role["id"])[0] == status.HTTP_201_CREATED
    assert _post_admin(headers, weaker["id"])[0] == status.HTTP_201_CREATED


def test_scope_all_is_stronger_than_scope_own(access_token):
    _, headers = _reseller(access_token)
    all_users = _create_role(access_token, {"users": {"read": {"scope": 2}}})

    assert _post_admin(headers, all_users["id"])[0] == status.HTTP_403_FORBIDDEN


def test_reseller_cannot_create_admin_with_unknown_role(access_token):
    _, headers = _reseller(access_token)

    assert _post_admin(headers, 999_999)[0] == status.HTTP_404_NOT_FOUND


def test_reseller_cannot_create_admin_with_looser_limits_or_access(access_token):
    _, headers = _reseller(
        access_token,
        limits={"max_users": 10, "expire_min": 3600},
        features={"can_use_next_plan": False},
        access={"allowed_group_ids": [1]},
    )
    within = _create_role(
        access_token,
        {"users": {"create": True}},
        limits={"max_users": 5, "expire_min": 7200},
        features={"can_use_next_plan": False},
        access={"allowed_group_ids": [1]},
    )
    more_users = _create_role(
        access_token,
        {"users": {"create": True}},
        limits={"max_users": 20, "expire_min": 3600},
        features={"can_use_next_plan": False},
        access={"allowed_group_ids": [1]},
    )
    lower_minimum = _create_role(
        access_token,
        {"users": {"create": True}},
        limits={"max_users": 10},
        features={"can_use_next_plan": False},
        access={"allowed_group_ids": [1]},
    )
    more_features = _create_role(
        access_token,
        {"users": {"create": True}},
        limits={"max_users": 10, "expire_min": 3600},
        features={"can_use_next_plan": True},
        access={"allowed_group_ids": [1]},
    )
    all_groups = _create_role(
        access_token,
        {"users": {"create": True}},
        limits={"max_users": 10, "expire_min": 3600},
        features={"can_use_next_plan": False},
    )

    assert _post_admin(headers, within["id"])[0] == status.HTTP_201_CREATED
    for role in (more_users, lower_minimum, more_features, all_groups):
        assert _post_admin(headers, role["id"])[0] == status.HTTP_403_FORBIDDEN, role["name"]
    # Per-admin overrides cannot lift the ceiling either.
    code, _ = _post_admin(headers, within["id"], permission_overrides={"max_users": 50})
    assert code == status.HTTP_403_FORBIDDEN


def test_reseller_with_data_limit_cannot_create_unlimited_admin(access_token):
    role = _create_role(access_token, RESELLER_PERMISSIONS)
    reseller = create_admin(access_token, role_id=role["id"])
    response = client.put(
        f"/api/admin/by-id/{reseller['id']}",
        headers=auth_headers(access_token),
        json={"data_limit": 10 * 1024**3},
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    headers = _login(reseller["username"], reseller["password"])

    assert _post_admin(headers, role["id"])[0] == status.HTTP_403_FORBIDDEN
    assert _post_admin(headers, role["id"], data_limit=20 * 1024**3)[0] == status.HTTP_403_FORBIDDEN
    assert _post_admin(headers, role["id"], data_limit=5 * 1024**3)[0] == status.HTTP_201_CREATED


def test_zero_or_negative_data_limit_counts_as_unlimited(access_token):
    # Only a positive data_limit is enforced: 0 and negative values mean unlimited and must not pass the ceiling.
    role = _create_role(access_token, RESELLER_PERMISSIONS)
    reseller = create_admin(access_token, role_id=role["id"])
    child = create_admin(access_token, role_id=role["id"])
    owner_headers = auth_headers(access_token)
    for admin_id in (reseller["id"], child["id"]):
        response = client.put(f"/api/admin/by-id/{admin_id}", headers=owner_headers, json={"data_limit": 1024**3})
        assert response.status_code == status.HTTP_200_OK, response.text
    headers = _login(reseller["username"], reseller["password"])

    for data_limit in (0, -1):
        assert _post_admin(headers, role["id"], data_limit=data_limit)[0] == status.HTTP_403_FORBIDDEN, data_limit
        response = client.put(f"/api/admin/by-id/{child['id']}", headers=headers, json={"data_limit": data_limit})
        assert response.status_code == status.HTTP_403_FORBIDDEN, data_limit


def test_negative_stored_data_limit_of_the_acting_admin_is_unlimited(access_token):
    role = _create_role(access_token, RESELLER_PERMISSIONS)
    reseller = create_admin(access_token, role_id=role["id"])
    _set_data_limit(reseller["username"], -1)
    headers = _login(reseller["username"], reseller["password"])

    # An unlimited admin may hand out an unlimited admin of an equal role.
    assert _post_admin(headers, role["id"])[0] == status.HTTP_201_CREATED


def test_reseller_cannot_promote_an_admin(access_token):
    role, headers = _reseller(access_token)
    child = create_admin(access_token, role_id=role["id"])

    response = client.put(f"/api/admin/by-id/{child['id']}", headers=headers, json={"role_id": ADMINISTRATOR_ROLE_ID})
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_reseller_cannot_touch_a_stronger_admin(access_token):
    _, headers = _reseller(access_token)
    administrator = create_admin(access_token, role_id=ADMINISTRATOR_ROLE_ID)
    target = administrator["id"]

    # Taking over by password change, and every other change, is refused.
    response = client.put(f"/api/admin/by-id/{target}", headers=headers, json={"password": strong_password("TakeOver")})
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert client.post(f"/api/admin/by-id/{target}/reset", headers=headers).status_code == 403
    assert client.post(f"/api/admin/by-id/{target}/users/disable", headers=headers).status_code == 403
    assert client.post(f"/api/admin/by-id/{target}/users/activate", headers=headers).status_code == 403
    assert client.delete(f"/api/admin/by-id/{target}/users", headers=headers).status_code == 403
    assert client.delete(f"/api/admin/by-id/{target}", headers=headers).status_code == 403
    response = client.post("/api/admins/bulk/delete", headers=headers, json={"ids": [target]})
    assert response.status_code == status.HTTP_403_FORBIDDEN

    # The administrator is still there and can still log in with its password.
    _login(administrator["username"], administrator["password"])


def test_reseller_can_manage_a_weaker_admin(access_token):
    _, headers = _reseller(access_token)
    weaker = _create_role(access_token, {"users": {"create": True, "read": {"scope": 1}}})
    child = create_admin(access_token, role_id=weaker["id"])

    response = client.put(f"/api/admin/by-id/{child['id']}", headers=headers, json={"note": "ok"})
    assert response.status_code == status.HTTP_200_OK, response.text
    assert client.delete(f"/api/admin/by-id/{child['id']}", headers=headers).status_code == 204


def test_reseller_cannot_manage_operator_with_permissions_it_lacks(access_token):
    # The built-in operator role can read system stats and hwids, which this reseller cannot.
    _, headers = _reseller(access_token)
    operator = create_admin(access_token, role_id=OPERATOR_ROLE_ID)

    response = client.put(f"/api/admin/by-id/{operator['id']}", headers=headers, json={"note": "x"})
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_administrator_keeps_managing_administrators_and_operators(access_token):
    administrator = create_admin(access_token, role_id=ADMINISTRATOR_ROLE_ID)
    headers = _login(administrator["username"], administrator["password"])

    code, _ = _post_admin(headers, ADMINISTRATOR_ROLE_ID)
    assert code == status.HTTP_201_CREATED
    code, _ = _post_admin(headers, OPERATOR_ROLE_ID)
    assert code == status.HTTP_201_CREATED


def test_owner_is_not_restricted(access_token):
    code, _ = _post_admin(auth_headers(access_token), ADMINISTRATOR_ROLE_ID)
    assert code == status.HTTP_201_CREATED
