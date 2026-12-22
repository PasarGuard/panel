import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import status
from sqlalchemy import update

from app.db.models import User
from app.models.user import NextPlanModel
from tests.api import TestSession, client
from tests.api.helpers import (
    auth_headers,
    create_admin,
    create_user_template,
    delete_admin,
    delete_user,
    delete_user_template,
    unique_name,
)
from tests.api.test_user import cleanup_groups, setup_groups

GB = 1024**3
DAY = 24 * 60 * 60


@pytest.fixture
def capped(access_token):
    """An admin whose role allows 1-10 GB and 1-30 days per user, with one group."""
    core, groups = setup_groups(access_token, 1)
    response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("capped_next_plan"),
            "permissions": {
                "users": {"create": True, "read": True, "update": True, "delete": True, "activate_next_plan": True}
            },
            "limits": {"data_limit_min": GB, "data_limit_max": 10 * GB, "expire_min": DAY, "expire_max": 30 * DAY},
            "features": {},
            "access": {},
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    role = response.json()
    admin = create_admin(access_token, role_id=role["id"])
    token = client.post(
        "/api/admin/token",
        data={"username": admin["username"], "password": admin["password"], "grant_type": "password"},
    ).json()["access_token"]
    usernames: list[str] = []

    def create(**overrides):
        body = {
            "username": unique_name("next_plan_user"),
            "group_ids": [groups[0]["id"]],
            "data_limit": 5 * GB,
            "expire": (datetime.now(UTC) + timedelta(days=5)).isoformat(),
            **overrides,
        }
        response = client.post("/api/user", headers=auth_headers(token), json=body)
        if response.status_code == status.HTTP_201_CREATED:
            usernames.append(body["username"])
        return response

    yield {"headers": auth_headers(token), "create": create, "group_id": groups[0]["id"]}

    for username in usernames:
        delete_user(access_token, username)
    delete_admin(access_token, admin["username"])
    client.delete(f"/api/admin-role/{role['id']}", headers=auth_headers(access_token))
    cleanup_groups(access_token, core, groups)


REJECTED_PLANS = [
    pytest.param({"data_limit": 500 * GB, "expire": DAY}, "data limit cannot exceed", id="data-above-max"),
    pytest.param({"data_limit": 0, "expire": DAY}, "data limit cannot be unlimited", id="data-zero"),
    pytest.param({"expire": DAY}, "data limit cannot be unlimited", id="data-null"),
    pytest.param(
        {"data_limit": 0, "expire": DAY, "add_remaining_traffic": True},
        "data limit cannot be unlimited",
        id="data-carry-over-only",
    ),
    pytest.param({"data_limit": 1, "expire": DAY}, "data limit must be at least", id="data-below-min"),
    pytest.param({"data_limit": 5 * GB, "expire": 3000 * DAY}, "expire cannot exceed", id="expire-above-max"),
    pytest.param({"data_limit": 5 * GB, "expire": 0}, "expire cannot be unlimited", id="expire-zero"),
    pytest.param({"data_limit": 5 * GB}, "expire cannot be unlimited", id="expire-null"),
    pytest.param({"data_limit": 5 * GB, "expire": 60}, "expire must be at least", id="expire-below-min"),
]


@pytest.mark.parametrize("plan, message", REJECTED_PLANS)
def test_next_plan_outside_role_limits_is_rejected(capped, plan, message):
    response = capped["create"](next_plan=plan)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.text
    assert message in response.json()["detail"]

    user = capped["create"]().json()
    response = client.put(f"/api/user/{user['id']}", headers=capped["headers"], json={"next_plan": plan})
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.text
    assert message in response.json()["detail"]
    assert client.get(f"/api/user/{user['id']}", headers=capped["headers"]).json()["next_plan"] is None


@pytest.mark.parametrize("actor", ["owner", "capped"])
def test_negative_next_plan_data_limit_is_rejected_for_everyone(access_token, capped, actor):
    """Activating it would store a negative data limit, which means unlimited and breaks the users list."""
    headers = auth_headers(access_token) if actor == "owner" else capped["headers"]
    plan = {"data_limit": -1, "expire": DAY, "add_remaining_traffic": True}

    response = client.post(
        "/api/user",
        headers=headers,
        json={"username": unique_name("negative_plan"), "group_ids": [capped["group_id"]], "next_plan": plan},
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, response.text

    user = capped["create"]().json()
    response = client.put(f"/api/user/{user['id']}", headers=headers, json={"next_plan": plan})
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, response.text

    # Responses reuse the model, so a row stored before this check must still load.
    assert NextPlanModel(data_limit=-1).data_limit == -1


def test_next_plan_within_role_limits_is_accepted_and_activates(capped):
    response = capped["create"](next_plan={"data_limit": 10 * GB, "expire": 30 * DAY})
    assert response.status_code == status.HTTP_201_CREATED, response.text
    response = client.post(f"/api/user/{response.json()['id']}/active_next", headers=capped["headers"])
    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json()["data_limit"] == 10 * GB


def test_template_next_plan_is_not_held_to_the_manual_limits(access_token, capped):
    template = create_user_template(
        access_token, group_ids=[capped["group_id"]], data_limit=500 * GB, expire_duration=3000 * DAY
    )
    try:
        # The dashboard sends zeros next to the template id.
        response = capped["create"](next_plan={"user_template_id": template["id"], "data_limit": 0, "expire": 0})
        assert response.status_code == status.HTTP_201_CREATED, response.text
    finally:
        delete_user_template(access_token, template["id"])


def test_owner_next_plan_is_unrestricted_and_survives_an_edit_by_a_capped_admin(access_token, capped):
    user = capped["create"]().json()
    url = f"/api/user/{user['id']}"
    owner_plan = {"data_limit": 500 * GB, "expire": 0, "add_remaining_traffic": False}
    response = client.put(url, headers=auth_headers(access_token), json={"next_plan": owner_plan})
    assert response.status_code == status.HTTP_200_OK, response.text

    # The dashboard resends the stored plan with every save.
    response = client.put(url, headers=capped["headers"], json={"note": "edited", "next_plan": owner_plan})
    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json()["note"] == "edited"
    assert response.json()["next_plan"]["data_limit"] == 500 * GB

    # Any change to it is checked again.
    response = client.put(
        url, headers=capped["headers"], json={"next_plan": {**owner_plan, "add_remaining_traffic": True}}
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.text


@pytest.mark.parametrize("used, expected", [(2 * GB, 4 * GB), (5 * GB, GB), (7 * GB, GB)], ids=["left", "none", "over"])
def test_carried_over_traffic_never_lowers_the_next_plan(capped, used, expected):
    """A user past its limit has nothing to carry over: a negative rest used to make the plan unlimited."""
    user = capped["create"](next_plan={"data_limit": GB, "expire": DAY, "add_remaining_traffic": True}).json()

    async def _use() -> None:
        async with TestSession() as session:
            await session.execute(update(User).where(User.id == user["id"]).values(used_traffic=used))
            await session.commit()

    asyncio.run(_use())

    response = client.post(f"/api/user/{user['id']}/active_next", headers=capped["headers"])
    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json()["data_limit"] == expected
