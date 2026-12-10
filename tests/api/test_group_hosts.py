"""Groups can be built from individual hosts, next to (or instead of) whole inbounds."""

from unittest.mock import AsyncMock
from urllib.parse import urlsplit

from fastapi import status

from tests.api import client
from tests.api.helpers import (
    auth_headers,
    create_core,
    create_group,
    create_user,
    delete_core,
    delete_group,
    delete_user,
    get_inbounds,
    unique_name,
)

VLESS_INBOUND = "VLESS TCP REALITY"


def _create_host(access_token: str, inbound: str, address: str) -> dict:
    response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": unique_name("group_host"),
            "address": [address],
            "port": 443,
            "inbound_tag": inbound,
            "priority": 1,
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    return response.json()


def _host_body(host: dict, inbound: str) -> dict:
    return {
        "remark": host["remark"],
        "address": host["address"],
        "port": 443,
        "inbound_tag": inbound,
        "priority": 1,
    }


def _delete_host(access_token: str, host_id: int) -> None:
    client.delete(f"/api/host/{host_id}", headers=auth_headers(access_token))


def _post_group(access_token: str, **body):
    body.setdefault("name", unique_name("hostgroup"))
    return client.post("/api/group", headers=auth_headers(access_token), json=body)


def _get_group(access_token: str, group_id: int) -> dict:
    response = client.get(f"/api/group/{group_id}", headers=auth_headers(access_token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


def _put_group(access_token: str, group: dict, **changes) -> dict:
    body = {"name": group["name"], "is_disabled": group["is_disabled"], **changes}
    response = client.put(f"/api/group/{group['id']}", headers=auth_headers(access_token), json=body)
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


def _set_user_groups(access_token: str, user: dict, group_ids: list[int]) -> None:
    response = client.put(
        f"/api/user/{user['username']}",
        headers=auth_headers(access_token),
        json={"group_ids": group_ids},
    )
    assert response.status_code == status.HTTP_200_OK, response.text


def _served_addresses(user: dict) -> set[str]:
    """Server addresses of the links in the user's subscription."""
    response = client.get(f"{user['subscription_url']}/links")
    assert response.status_code == status.HTTP_200_OK, response.text
    return {urlsplit(link).hostname for link in response.text.splitlines() if link}


def test_group_is_created_from_hosts(access_token):
    core = create_core(access_token)
    assert VLESS_INBOUND in get_inbounds(access_token)
    first = _create_host(access_token, VLESS_INBOUND, "one.example.com")
    second = _create_host(access_token, VLESS_INBOUND, "two.example.com")
    group_id = None
    try:
        response = _post_group(access_token, host_ids=[second["id"], first["id"], first["id"]])
        assert response.status_code == status.HTTP_201_CREATED, response.text
        group = response.json()
        group_id = group["id"]
        # duplicates are dropped; a group made of hosts lists no inbounds of its own
        assert group["host_ids"] == sorted([first["id"], second["id"]])
        assert group["inbound_tags"] == []

        assert _get_group(access_token, group_id)["host_ids"] == group["host_ids"]
        listed = client.get("/api/groups", headers=auth_headers(access_token)).json()["groups"]
        assert next(item for item in listed if item["id"] == group_id)["host_ids"] == group["host_ids"]
    finally:
        if group_id is not None:
            delete_group(access_token, group_id)
        for host in (first, second):
            _delete_host(access_token, host["id"])
        delete_core(access_token, core["id"])


def test_group_can_mix_inbounds_and_hosts(access_token):
    core = create_core(access_token)
    inbounds = get_inbounds(access_token)
    other_inbound = next(tag for tag in inbounds if tag != VLESS_INBOUND and "VLESS" in tag.upper())
    host = _create_host(access_token, VLESS_INBOUND, "mixed.example.com")
    group_id = None
    try:
        response = _post_group(access_token, inbound_tags=[other_inbound], host_ids=[host["id"]])
        assert response.status_code == status.HTTP_201_CREATED, response.text
        group = response.json()
        group_id = group["id"]
        assert group["inbound_tags"] == [other_inbound]
        assert group["host_ids"] == [host["id"]]
    finally:
        if group_id is not None:
            delete_group(access_token, group_id)
        _delete_host(access_token, host["id"])
        delete_core(access_token, core["id"])


def test_group_needs_a_host_or_an_inbound(access_token):
    for body in ({}, {"inbound_tags": [], "host_ids": []}, {"host_ids": []}):
        response = _post_group(access_token, **body)
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (body, response.text)


def test_group_rejects_unknown_hosts(access_token):
    core = create_core(access_token)
    host = _create_host(access_token, VLESS_INBOUND, "known.example.com")
    try:
        response = _post_group(access_token, host_ids=[host["id"], 987654321])
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "987654321" in response.json()["detail"]

        group = create_group(access_token, inbound_tags=[VLESS_INBOUND])
        try:
            response = client.put(
                f"/api/group/{group['id']}",
                headers=auth_headers(access_token),
                json={"name": group["name"], "inbound_tags": [VLESS_INBOUND], "host_ids": [987654321]},
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST
        finally:
            delete_group(access_token, group["id"])
    finally:
        _delete_host(access_token, host["id"])
        delete_core(access_token, core["id"])


def test_group_update_replaces_hosts_only_when_given(access_token):
    core = create_core(access_token)
    first = _create_host(access_token, VLESS_INBOUND, "first.example.com")
    second = _create_host(access_token, VLESS_INBOUND, "second.example.com")
    group_id = None
    try:
        group = _post_group(access_token, host_ids=[first["id"]]).json()
        group_id = group["id"]

        # renaming without host_ids keeps the hosts
        renamed = _put_group(access_token, group, name=unique_name("renamed"))
        assert renamed["host_ids"] == [first["id"]]

        replaced = _put_group(access_token, renamed, host_ids=[second["id"]])
        assert replaced["host_ids"] == [second["id"]]

        both = _put_group(access_token, replaced, host_ids=[first["id"], second["id"]])
        assert both["host_ids"] == sorted([first["id"], second["id"]])

        # an explicit empty list clears them
        assert _put_group(access_token, both, inbound_tags=[VLESS_INBOUND], host_ids=[])["host_ids"] == []
    finally:
        if group_id is not None:
            delete_group(access_token, group_id)
        for host in (first, second):
            _delete_host(access_token, host["id"])
        delete_core(access_token, core["id"])


def test_group_of_hosts_is_edited_and_toggled_like_the_dashboard_does(access_token):
    core = create_core(access_token)
    host = _create_host(access_token, VLESS_INBOUND, "edited.example.com")
    group_id = None
    try:
        group = _post_group(access_token, host_ids=[host["id"]]).json()
        group_id = group["id"]

        # The dashboard always sends both lists; the inbound list is empty for a group built from hosts.
        edited = _put_group(access_token, group, name=unique_name("edited"), inbound_tags=[], host_ids=[host["id"]])
        assert edited["inbound_tags"] == []
        assert edited["host_ids"] == [host["id"]]

        toggled = _put_group(access_token, edited, inbound_tags=[], host_ids=[host["id"]], is_disabled=True)
        assert toggled["is_disabled"] is True
        assert toggled["host_ids"] == [host["id"]]
    finally:
        if group_id is not None:
            delete_group(access_token, group_id)
        _delete_host(access_token, host["id"])
        delete_core(access_token, core["id"])


def test_group_cannot_be_left_without_hosts_and_inbounds(access_token):
    core = create_core(access_token)
    host = _create_host(access_token, VLESS_INBOUND, "kept-safe.example.com")
    group_id = None
    try:
        group = _post_group(access_token, host_ids=[host["id"]]).json()
        group_id = group["id"]
        url = f"/api/group/{group_id}"

        # Both lists cleared in one request: rejected by validation.
        response = client.put(
            url, headers=auth_headers(access_token), json={"name": group["name"], "inbound_tags": [], "host_ids": []}
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, response.text

        # Clearing the hosts of a group that has no inbound would empty it too.
        response = client.put(url, headers=auth_headers(access_token), json={"name": group["name"], "host_ids": []})
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.text
        assert _get_group(access_token, group_id)["host_ids"] == [host["id"]]

        # A list left out keeps its current value.
        renamed = _put_group(access_token, group, name=unique_name("kept"))
        assert renamed["host_ids"] == [host["id"]]

        # Swapping hosts for a whole inbound in one request is fine.
        swapped = _put_group(access_token, renamed, inbound_tags=[VLESS_INBOUND], host_ids=[])
        assert swapped["inbound_tags"] == [VLESS_INBOUND]
        assert swapped["host_ids"] == []

        # Renaming a group of inbounds without sending its inbounds keeps them.
        assert _put_group(access_token, swapped, name=unique_name("again"))["inbound_tags"] == [VLESS_INBOUND]
    finally:
        if group_id is not None:
            delete_group(access_token, group_id)
        _delete_host(access_token, host["id"])
        delete_core(access_token, core["id"])


def test_deleting_a_host_removes_it_from_its_groups(access_token):
    core = create_core(access_token)
    kept = _create_host(access_token, VLESS_INBOUND, "kept.example.com")
    removed = _create_host(access_token, VLESS_INBOUND, "removed.example.com")
    bulk_removed = _create_host(access_token, VLESS_INBOUND, "bulk-removed.example.com")
    group_id = None
    try:
        group_id = _post_group(access_token, host_ids=[kept["id"], removed["id"], bulk_removed["id"]]).json()["id"]

        response = client.delete(f"/api/host/{removed['id']}", headers=auth_headers(access_token))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _get_group(access_token, group_id)["host_ids"] == sorted([kept["id"], bulk_removed["id"]])

        response = client.post(
            "/api/hosts/bulk/delete", headers=auth_headers(access_token), json={"ids": [bulk_removed["id"]]}
        )
        assert response.status_code == status.HTTP_200_OK, response.text
        assert _get_group(access_token, group_id)["host_ids"] == [kept["id"]]
    finally:
        if group_id is not None:
            delete_group(access_token, group_id)
        for host in (kept, removed, bulk_removed):
            _delete_host(access_token, host["id"])
        delete_core(access_token, core["id"])


def test_subscription_serves_only_the_hosts_of_the_users_groups(access_token):
    core = create_core(access_token)
    first = _create_host(access_token, VLESS_INBOUND, "first-host.example.com")
    second = _create_host(access_token, VLESS_INBOUND, "second-host.example.com")
    first_only = _post_group(access_token, host_ids=[first["id"]]).json()
    second_only = _post_group(access_token, host_ids=[second["id"]]).json()
    whole_inbound = create_group(access_token, name=unique_name("wholeinbound"), inbound_tags=[VLESS_INBOUND])
    user = create_user(access_token, group_ids=[first_only["id"]], payload={"username": unique_name("hostuser")})
    try:
        served = _served_addresses(user)
        assert served >= {"first-host.example.com"}
        assert served.isdisjoint({"second-host.example.com"})

        # a second group adds its hosts
        _set_user_groups(access_token, user, [first_only["id"], second_only["id"]])
        served = _served_addresses(user)
        assert served >= {"first-host.example.com"}
        assert served >= {"second-host.example.com"}

        # a group naming the whole inbound still serves every host of it, including ones added later
        _set_user_groups(access_token, user, [whole_inbound["id"]])
        late = _create_host(access_token, VLESS_INBOUND, "late-host.example.com")
        try:
            served = _served_addresses(user)
            assert served >= {"first-host.example.com"}
            assert served >= {"second-host.example.com"}
            assert served >= {"late-host.example.com"}
        finally:
            _delete_host(access_token, late["id"])

        # disabling a group takes its hosts away
        _set_user_groups(access_token, user, [first_only["id"], second_only["id"]])
        _put_group(access_token, first_only, host_ids=[first["id"]], is_disabled=True)
        served = _served_addresses(user)
        assert served.isdisjoint({"first-host.example.com"})
        assert served >= {"second-host.example.com"}
    finally:
        delete_user(access_token, user["username"])
        for group_id in (first_only["id"], second_only["id"], whole_inbound["id"]):
            delete_group(access_token, group_id)
        for host in (first, second):
            _delete_host(access_token, host["id"])
        delete_core(access_token, core["id"])


def test_moving_a_host_to_another_inbound_resyncs_its_groups_users(access_token, monkeypatch):
    core = create_core(access_token)
    inbounds = get_inbounds(access_token)
    other_inbound = next(tag for tag in inbounds if tag != VLESS_INBOUND and "VLESS" in tag.upper())
    host = _create_host(access_token, VLESS_INBOUND, "moving.example.com")
    group = _post_group(access_token, host_ids=[host["id"]]).json()
    user = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("moveuser")})
    synced = AsyncMock()
    monkeypatch.setattr("app.operation.group.sync_users", synced)
    try:
        # saving the host without moving it leaves the nodes alone
        unchanged = client.put(
            f"/api/host/{host['id']}", headers=auth_headers(access_token), json=_host_body(host, VLESS_INBOUND)
        )
        assert unchanged.status_code == status.HTTP_200_OK, unchanged.text
        synced.assert_not_awaited()

        moved = client.put(
            f"/api/host/{host['id']}", headers=auth_headers(access_token), json=_host_body(host, other_inbound)
        )
        assert moved.status_code == status.HTTP_200_OK, moved.text
        synced.assert_awaited_once()
        (users,) = synced.await_args.args
        assert [db_user.username for db_user in users] == [user["username"]]

        # deleting a host takes its inbound away from the group's users, so they are re-synced as well
        synced.reset_mock()
        response = client.delete(f"/api/host/{host['id']}", headers=auth_headers(access_token))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        synced.assert_awaited_once()
    finally:
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        _delete_host(access_token, host["id"])
        delete_core(access_token, core["id"])
