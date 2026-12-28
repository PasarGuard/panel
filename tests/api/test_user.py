import asyncio
import io
import json
import time
import zipfile
from base64 import b64decode, b64encode
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from math import ceil
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from fastapi import status
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.crud.hwid import register_user_hwid
from app.db.crud.user import get_user as get_db_user, get_users as get_db_users, update_users_status
from app.db.models import NodeUserUsage, User, UserStatus, UserUsageResetLogs
from app.models.proxy import ProxyTable
from app.models.settings import ConfigFormat, General, HeaderPlacement, SubRule, Subscription, UsageSettings
from app.models.stats import Period, UserCountMetric, UserCountMetricStat, UserCountMetricStatsList
from app.models.user import UserListQuery
from app.models.validators import MAX_ON_HOLD_EXPIRE_DURATION_SECONDS
from app.operation import user as user_operation_module
from app.operation.subscription import SubscriptionOperation
from app.subscription.share import inject_body_placement
from app.utils import jwt as jwt_utils
from app.utils.crypto import generate_wireguard_keypair, get_wireguard_public_key
from app.utils.jwt import create_admin_token, create_subscription_token, get_secret_key, get_subscription_payload
from tests.api import DATABASE_URL, IS_SQLITE, TestSession, app, client, engine
from tests.api.helpers import (
    auth_headers,
    create_admin,
    create_client_template,
    create_core,
    create_group,
    create_hosts_for_inbounds,
    create_user,
    create_user_template,
    delete_admin,
    delete_client_template,
    delete_core,
    delete_group,
    delete_user,
    delete_user_template,
    get_inbounds,
    set_user_hwids,
    unique_name,
)
from tests.api.sample_data import XRAY_CONFIG


def setup_groups(access_token: str, count: int = 1):
    core = create_core(access_token)
    groups = [create_group(access_token, name=unique_name(f"user_group_{idx}")) for idx in range(count)]
    return core, groups


def cleanup_groups(access_token: str, core: dict, groups: list[dict]):
    for group in groups:
        delete_group(access_token, group["id"])
    delete_core(access_token, core["id"])


def test_create_user_rejects_too_large_on_hold_expire_duration(access_token):
    core, groups = setup_groups(access_token, 1)
    try:
        response = client.post(
            "/api/user",
            headers=auth_headers(access_token),
            json={
                "username": unique_name("too_large_on_hold"),
                "status": "on_hold",
                "group_ids": [groups[0]["id"]],
                "on_hold_expire_duration": MAX_ON_HOLD_EXPIRE_DURATION_SECONDS + 1,
            },
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    finally:
        cleanup_groups(access_token, core, groups)


def test_user_endpoints_reject_out_of_range_durations_and_timestamps(access_token):
    core, groups = setup_groups(access_token, 1)
    user = create_user(access_token, group_ids=[groups[0]["id"]], payload={"username": unique_name("out_of_range")})
    try:
        too_far = MAX_ON_HOLD_EXPIRE_DURATION_SECONDS + 1
        cases = [
            ("put", f"/api/user/by-id/{user['id']}", {"expire": 10**20}),
            ("put", f"/api/user/by-id/{user['id']}", {"on_hold_timeout": 10**12}),
            ("put", f"/api/user/by-id/{user['id']}", {"on_hold_timeout": -1}),
            ("put", f"/api/user/by-id/{user['id']}", {"on_hold_timeout": too_far}),
            ("put", f"/api/user/by-id/{user['id']}", {"next_plan": {"data_limit": 1, "expire": 10**13}}),
            ("put", f"/api/user/by-id/{user['id']}", {"next_plan": {"data_limit": 1, "expire": too_far}}),
            ("put", f"/api/user/by-id/{user['id']}", {"next_plan": {"data_limit": 1, "expire": -1}}),
            (
                "post",
                "/api/user",
                {
                    "username": unique_name("out_of_range_hold"),
                    "group_ids": [groups[0]["id"]],
                    "status": "on_hold",
                    "on_hold_expire_duration": 3600,
                    "on_hold_timeout": 10**12,
                },
            ),
            *(
                (
                    "post",
                    "/api/user",
                    {
                        "username": unique_name("out_of_range_hold"),
                        "group_ids": [groups[0]["id"]],
                        "status": "on_hold",
                        "on_hold_expire_duration": 3600,
                        "on_hold_timeout": timeout,
                    },
                )
                for timeout in (-1, too_far)
            ),
            (
                "post",
                "/api/user",
                {
                    "username": unique_name("out_of_range_plan"),
                    "group_ids": [groups[0]["id"]],
                    "next_plan": {"data_limit": 1, "expire": 10**13},
                },
            ),
        ]
        for method, url, body in cases:
            response = getattr(client, method)(url, headers=auth_headers(access_token), json=body)
            assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (body, response.status_code)

        response = client.put(
            f"/api/user/by-id/{user['id']}",
            headers=auth_headers(access_token),
            json={"next_plan": {"data_limit": 1, "expire": MAX_ON_HOLD_EXPIRE_DURATION_SECONDS}},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["next_plan"]["expire"] == MAX_ON_HOLD_EXPIRE_DURATION_SECONDS
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def set_user_online_at(username: str, online_at: datetime) -> None:
    async def _set_online_at():
        async with TestSession() as session:
            await session.execute(update(User).where(User.username == username).values(online_at=online_at))
            await session.commit()

    asyncio.run(_set_online_at())


def count_user_chart_rows(user_id: int) -> int:
    async def _count_rows():
        async with TestSession() as session:
            result = await session.execute(
                select(func.count()).select_from(NodeUserUsage).where(NodeUserUsage.user_id == user_id)
            )
            return result.scalar_one()

    return asyncio.run(_count_rows())


def test_update_users_status_does_not_refresh_users_individually():
    usernames = [unique_name("bulk_status") for _ in range(3)]

    async def _update_status():
        async with TestSession() as session:
            session.add_all([User(username=username) for username in usernames])
            await session.commit()

            statements: list[str] = []
            listener_registered = False

            def record_statement(_, __, statement, *args):
                statements.append(statement)

            try:
                users = await get_db_users(session, UserListQuery(usernames=usernames))
                event.listen(session.bind.sync_engine, "before_cursor_execute", record_statement)
                listener_registered = True

                assert await update_users_status(session, [], UserStatus.expired) == []
                assert statements == []

                updated_users = await update_users_status(session, users, UserStatus.expired)

                assert all(user.status == UserStatus.expired for user in updated_users)
                changed_at_values = {user.last_status_change for user in updated_users}
                assert None not in changed_at_values
                assert len(changed_at_values) == 1
                assert all("groups" in user.__dict__ for user in updated_users)
                assert all("usage_logs" in user.__dict__ for user in updated_users)

                event.remove(session.bind.sync_engine, "before_cursor_execute", record_statement)
                listener_registered = False

                async with TestSession() as verification_session:
                    persisted_result = await verification_session.execute(
                        select(User.status, User.last_status_change).where(User.username.in_(usernames))
                    )
                    persisted_rows = persisted_result.all()

                assert len(persisted_rows) == len(usernames)
                assert all(row.status == UserStatus.expired for row in persisted_rows)
                persisted_changed_at_values = {row.last_status_change for row in persisted_rows}
                assert None not in persisted_changed_at_values
                assert len(persisted_changed_at_values) == 1

                return statements
            finally:
                if listener_registered:
                    event.remove(session.bind.sync_engine, "before_cursor_execute", record_statement)
                await session.rollback()
                await session.execute(delete(User).where(User.username.in_(usernames)))
                await session.commit()

    statements = asyncio.run(_update_status())

    assert len(statements) == 1
    assert statements[0].lstrip().upper().startswith("UPDATE")


def test_get_user_uses_two_selects_and_preserves_lifetime_traffic():
    """The optimized endpoint keeps its two-query budget and response semantics."""
    access_token = asyncio.run(create_admin_token(None, "testadmin"))
    user = create_user(access_token, username=unique_name("single_read"))

    async def _add_reset_log():
        async with TestSession() as session:
            session.add(UserUsageResetLogs(user_id=user["id"], used_traffic_at_reset=12345))
            await session.commit()

    asyncio.run(_add_reset_log())

    select_count = 0

    def _count_selects(*args):
        nonlocal select_count
        statement = args[2]
        if statement.lstrip().upper().startswith("SELECT"):
            select_count += 1

    event.listen(engine.sync_engine, "before_cursor_execute", _count_selects)
    try:
        response = client.get(f"/api/user/{user['id']}", headers=auth_headers(access_token))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["lifetime_used_traffic"] == 12345
        assert select_count == 2
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _count_selects)
        delete_user(access_token, user["username"])


def test_optimized_lifetime_traffic_is_refreshed_in_same_session():
    """A query-scoped aggregate must not outlive a subsequent ORM refresh."""
    access_token = asyncio.run(create_admin_token(None, "testadmin"))
    user = create_user(access_token, username=unique_name("fresh_lifetime"))

    async def _check_refresh():
        async with TestSession() as session:
            db_user = await get_db_user(
                session,
                user["username"],
                load_admin=False,
                load_next_plan=False,
                load_usage_logs=False,
                load_groups=False,
                load_lifetime_used_traffic=True,
            )
            assert db_user is not None
            initial_lifetime_used_traffic = db_user.lifetime_used_traffic

            session.add(UserUsageResetLogs(user_id=user["id"], used_traffic_at_reset=23456))
            await session.commit()
            await session.refresh(db_user)
            await db_user.awaitable_attrs.usage_logs

            assert db_user.lifetime_used_traffic == initial_lifetime_used_traffic + 23456

    try:
        asyncio.run(_check_refresh())
    finally:
        delete_user(access_token, user["username"])


def extract_wireguard_config_bodies(response) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(response.content)) as zip_file:
        config_files = [name for name in zip_file.namelist() if name.endswith(".conf")]
        return [zip_file.read(name).decode("utf-8") for name in config_files]


def _build_legacy_subscription_token(username: str) -> str:
    created_at = str(ceil(time.time()))
    data = f"{username},{created_at}"
    data_b64 = b64encode(data.encode("utf-8"), altchars=b"-_").decode("utf-8").rstrip("=")
    secret = asyncio.run(get_secret_key())
    sign = b64encode(sha256((data_b64 + secret).encode("utf-8")).digest(), altchars=b"-_").decode("utf-8")[:10]
    return data_b64 + sign


def _build_v2_subscription_token(user_id: int, secret: str) -> str:
    created_at = str(ceil(time.time()))
    data = f"v2,{user_id},{created_at}"
    data_b64 = b64encode(data.encode("utf-8"), altchars=b"-_").decode("utf-8").rstrip("=")
    sign = b64encode(sha256((data_b64 + secret).encode("utf-8")).digest(), altchars=b"-_").decode("utf-8")[:10]
    return data_b64 + sign


def _create_limited_user_creator_role(access_token: str) -> dict:
    response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("bounded_user_creator"),
            "permissions": {"users": {"create": True, "read": True, "update": True, "delete": True}},
            "limits": {
                "max_users": None,
                "data_limit_min": None,
                "data_limit_max": 10 * 1024 * 1024,
                "expire_min": None,
                "expire_max": 24 * 60 * 60,
                "min_hwid_per_user": None,
                "max_hwid_per_user": 3,
            },
            "features": {"can_use_reset_strategy": True, "can_use_next_plan": True},
            "access": {"require_template": False, "allowed_template_ids": None, "allowed_group_ids": None},
        },
    )
    assert response.status_code == status.HTTP_201_CREATED
    return response.json()


def _create_template_required_user_role(access_token: str, *, template_ids: list[int] | None = None) -> dict:
    response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("template_required_user_role"),
            "permissions": {"users": {"create": True, "read": True, "update": True, "delete": True}},
            "access": {
                "require_template": True,
                "allowed_template_ids": template_ids,
                "allowed_group_ids": None,
            },
        },
    )
    assert response.status_code == status.HTTP_201_CREATED
    return response.json()


def _delete_role(access_token: str, role_id: int) -> None:
    client.delete(f"/api/admin-role/{role_id}", headers=auth_headers(access_token))


def test_subscription_token_generation_avoids_trailing_dash_or_underscore_and_keeps_v2_compatibility(monkeypatch):
    secret = "test-secret"

    async def fake_get_secret_key():
        return secret

    monkeypatch.setattr(jwt_utils, "get_secret_key", fake_get_secret_key)

    token = asyncio.run(create_subscription_token(123, user_created_at=datetime(2024, 1, 1, tzinfo=UTC)))
    assert token[-1].isalnum()
    assert not token.endswith(("-", "_"))

    payload = asyncio.run(get_subscription_payload(token))
    assert payload["user_id"] == 123

    old_v2_token = _build_v2_subscription_token(456, secret)
    old_v2_payload = asyncio.run(get_subscription_payload(old_v2_token))
    assert old_v2_payload["user_id"] == 456


def test_subscription_token_uses_precise_non_future_issuance_time(monkeypatch):
    secret = "test-secret"
    issued_at_ns = 1_723_000_000_123_456_789

    async def fake_get_secret_key():
        return secret

    monkeypatch.setattr(jwt_utils, "get_secret_key", fake_get_secret_key)
    monkeypatch.setattr(jwt_utils.time, "time_ns", lambda: issued_at_ns)

    subject_created_at = datetime(2024, 8, 7, 3, 6, 40, 123456, tzinfo=UTC)
    token = asyncio.run(create_subscription_token(123, user_created_at=subject_created_at))
    payload = asyncio.run(get_subscription_payload(token))

    assert payload["user_id"] == 123
    assert payload["token_version"] == "v5"
    assert payload["created_at"] == datetime(2024, 8, 7, 3, 6, 40, 123456, tzinfo=UTC)
    assert payload["subject_created_at"] == subject_created_at


def test_user_create_active(access_token):
    """Test that the user create active route is accessible."""
    core, groups = setup_groups(access_token, 2)
    group_ids = [group["id"] for group in groups]
    expire = datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)
    user = create_user(
        access_token,
        group_ids=group_ids,
        payload={
            "username": unique_name("test_user_active"),
            "proxy_settings": {},
            "expire": expire.isoformat(),
            "data_limit": (1024 * 1024 * 1024 * 10),
            "data_limit_reset_strategy": "no_reset",
            "status": "active",
        },
    )
    try:
        assert user["data_limit"] == (1024 * 1024 * 1024 * 10)
        assert user["data_limit_reset_strategy"] == "no_reset"
        assert user["status"] == "active"
        assert user["proxy_settings"]["wireguard"]["private_key"] is None
        assert user["proxy_settings"]["wireguard"]["public_key"] is None
        assert set(user["group_ids"]) == set(group_ids)
        response_datetime = datetime.fromisoformat(user["expire"])
        expected_formatted = expire.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")
        response_formatted = response_datetime.strftime("%Y-%m-%dT%H:%M:%S")
        assert response_formatted == expected_formatted
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_user_hwid_limit_stays_null_on_create_and_null_modify_clears(access_token):
    core, groups = setup_groups(access_token, 1)
    group_ids = [group["id"] for group in groups]
    expire = datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)
    usernames: list[str] = []

    try:
        user = create_user(
            access_token,
            group_ids=group_ids,
            payload={
                "username": unique_name("test_user_empty_hwid"),
                "proxy_settings": {},
                "expire": expire.isoformat(),
                "data_limit": 1024 * 1024 * 1024,
                "data_limit_reset_strategy": "no_reset",
                "status": "active",
            },
        )
        usernames.append(user["username"])
        assert user["hwid_limit"] is None

        explicit_null = create_user(
            access_token,
            group_ids=group_ids,
            payload={
                "username": unique_name("test_user_null_hwid"),
                "proxy_settings": {},
                "expire": expire.isoformat(),
                "data_limit": 1024 * 1024 * 1024,
                "data_limit_reset_strategy": "no_reset",
                "hwid_limit": None,
                "status": "active",
            },
        )
        usernames.append(explicit_null["username"])
        assert explicit_null["hwid_limit"] is None

        response = client.put(
            f"/api/user/{user['id']}",
            headers=auth_headers(access_token),
            json={"hwid_limit": 2},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["hwid_limit"] == 2

        response = client.put(
            f"/api/user/{user['id']}",
            headers=auth_headers(access_token),
            json={"hwid_limit": None},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["hwid_limit"] is None
    finally:
        for username in usernames:
            delete_user(access_token, username)
        cleanup_groups(access_token, core, groups)


def test_limited_admin_cannot_create_or_modify_user_to_unlimited_data_or_expire(access_token):
    role = _create_limited_user_creator_role(access_token)
    admin = create_admin(access_token, role_id=role["id"])
    admin_token = _login(admin["username"], admin["password"])
    username = unique_name("bounded_limit_user")
    finite_expire = (datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)).isoformat()

    try:
        response = client.post(
            "/api/user",
            headers=auth_headers(admin_token),
            json={
                "username": unique_name("bounded_no_data"),
                "proxy_settings": {},
                "expire": finite_expire,
                "data_limit": 0,
                "data_limit_reset_strategy": "no_reset",
                "status": "active",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Data limit cannot be unlimited" in response.json()["detail"]

        response = client.post(
            "/api/user",
            headers=auth_headers(admin_token),
            json={
                "username": unique_name("bounded_no_expire"),
                "proxy_settings": {},
                "expire": 0,
                "data_limit": 1024 * 1024,
                "data_limit_reset_strategy": "no_reset",
                "status": "active",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Expire cannot be unlimited" in response.json()["detail"]

        response = client.post(
            "/api/user",
            headers=auth_headers(admin_token),
            json={
                "username": unique_name("bounded_no_hwid"),
                "proxy_settings": {},
                "expire": finite_expire,
                "data_limit": 1024 * 1024,
                "data_limit_reset_strategy": "no_reset",
                "hwid_limit": 0,
                "status": "active",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "HWID limit cannot be unlimited" in response.json()["detail"]

        response = client.post(
            "/api/user",
            headers=auth_headers(admin_token),
            json={
                "username": username,
                "proxy_settings": {},
                "expire": finite_expire,
                "data_limit": 1024 * 1024,
                "data_limit_reset_strategy": "no_reset",
                "hwid_limit": 1,
                "status": "active",
            },
        )
        assert response.status_code == status.HTTP_201_CREATED
        user_id = response.json()["id"]

        response = client.put(f"/api/user/{user_id}", headers=auth_headers(admin_token), json={"note": "allowed"})
        assert response.status_code == status.HTTP_200_OK

        response = client.put(f"/api/user/{user_id}", headers=auth_headers(admin_token), json={"data_limit": 0})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Data limit cannot be unlimited" in response.json()["detail"]

        response = client.put(f"/api/user/{user_id}", headers=auth_headers(admin_token), json={"expire": 0})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Expire cannot be unlimited" in response.json()["detail"]

        response = client.put(f"/api/user/{user_id}", headers=auth_headers(admin_token), json={"hwid_limit": 0})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "HWID limit cannot be unlimited" in response.json()["detail"]
    finally:
        user_lookup = client.get(
            "/api/users",
            headers=auth_headers(access_token),
            params={"username": username},
        )
        assert user_lookup.status_code == status.HTTP_200_OK
        users = user_lookup.json()["users"]
        db_user = next((item for item in users if item["username"] == username), None)
        if db_user is not None:
            client.delete(f"/api/user/{db_user['id']}", headers=auth_headers(access_token))
        delete_admin(access_token, admin["username"])
        _delete_role(access_token, role["id"])


def test_user_create_expire_timezone_offset_normalized_to_utc(access_token):
    """Expire with non-UTC offset should be persisted as the same UTC instant."""
    core, groups = setup_groups(access_token, 1)
    tehran_tz = timezone(timedelta(hours=3, minutes=30))
    expire_utc = datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)
    expire_tehran = expire_utc.astimezone(tehran_tz)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_tz_expire"),
            "proxy_settings": {},
            "expire": expire_tehran.isoformat(),
            "status": "active",
        },
    )
    try:
        response_expire = datetime.fromisoformat(user["expire"])
        assert response_expire.astimezone(UTC).replace(microsecond=0) == expire_utc
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_user_create_on_hold(access_token):
    """Test that the user create on hold route is accessible."""
    core, groups = setup_groups(access_token, 2)
    group_ids = [group["id"] for group in groups]
    expire = datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)
    user = create_user(
        access_token,
        group_ids=group_ids,
        payload={
            "username": unique_name("test_user_on_hold"),
            "proxy_settings": {},
            "data_limit": (1024 * 1024 * 1024 * 10),
            "data_limit_reset_strategy": "no_reset",
            "status": "on_hold",
            "on_hold_timeout": expire.isoformat(),
            "on_hold_expire_duration": (86400 * 30),
        },
    )
    try:
        assert user["status"] == "on_hold"
        assert user["on_hold_expire_duration"] == (86400 * 30)
        assert set(user["group_ids"]) == set(group_ids)
        response_datetime = datetime.fromisoformat(user["on_hold_timeout"])
        expected_formatted = expire.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")
        response_formatted = response_datetime.strftime("%Y-%m-%dT%H:%M:%S")
        assert response_formatted == expected_formatted
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_users_get(access_token):
    """Test that the users get route is accessible."""
    core, groups = setup_groups(access_token, 1)
    usernames = []
    try:
        for _ in range(2):
            user = create_user(
                access_token,
                group_ids=[groups[0]["id"]],
                payload={"username": unique_name("test_user_list")},
            )
            usernames.append(user["username"])

        response = client.get(
            "/api/users?load_sub=true",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK
        listed_usernames = {user["username"] for user in response.json()["users"]}
        for username in usernames:
            assert username in listed_usernames
    finally:
        for username in usernames:
            delete_user(access_token, username)
        cleanup_groups(access_token, core, groups)


def test_users_get_filters_by_data_limit_range(access_token):
    core, groups = setup_groups(access_token, 1)
    small_limit_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_limit_small"),
            "data_limit": 1024 * 1024 * 1024,
        },
    )
    large_limit_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_limit_large"),
            "data_limit": 20 * 1024 * 1024 * 1024,
        },
    )

    try:
        response = client.get(
            "/api/users",
            headers=auth_headers(access_token),
            params={
                "data_limit_min": 5 * 1024 * 1024 * 1024,
                "data_limit_max": 25 * 1024 * 1024 * 1024,
            },
        )

        assert response.status_code == status.HTTP_200_OK
        listed_usernames = {user["username"] for user in response.json()["users"]}
        assert large_limit_user["username"] in listed_usernames
        assert small_limit_user["username"] not in listed_usernames
    finally:
        delete_user(access_token, small_limit_user["username"])
        delete_user(access_token, large_limit_user["username"])
        cleanup_groups(access_token, core, groups)


def test_users_get_filters_by_data_limit_max_excludes_no_limit(access_token):
    core, groups = setup_groups(access_token, 1)
    small_limit_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_limit_max_small"),
            "data_limit": 1024 * 1024 * 1024,
        },
    )
    large_limit_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_limit_max_large"),
            "data_limit": 20 * 1024 * 1024 * 1024,
        },
    )
    unlimited_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_limit_max_unlimited"),
            "data_limit": 0,
        },
    )

    try:
        response = client.get(
            "/api/users",
            headers=auth_headers(access_token),
            params={"data_limit_max": 5 * 1024 * 1024 * 1024},
        )

        assert response.status_code == status.HTTP_200_OK
        listed_usernames = {user["username"] for user in response.json()["users"]}
        assert small_limit_user["username"] in listed_usernames
        assert large_limit_user["username"] not in listed_usernames
        assert unlimited_user["username"] not in listed_usernames
    finally:
        delete_user(access_token, small_limit_user["username"])
        delete_user(access_token, large_limit_user["username"])
        delete_user(access_token, unlimited_user["username"])
        cleanup_groups(access_token, core, groups)


def test_users_get_filters_by_no_data_limit(access_token):
    core, groups = setup_groups(access_token, 1)
    unlimited_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_no_limit"),
            "data_limit": 0,
        },
    )
    limited_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_with_limit"),
            "data_limit": 5 * 1024 * 1024 * 1024,
        },
    )

    try:
        response = client.get(
            "/api/users",
            headers=auth_headers(access_token),
            params={"no_data_limit": True},
        )

        assert response.status_code == status.HTTP_200_OK
        listed_usernames = {user["username"] for user in response.json()["users"]}
        assert unlimited_user["username"] in listed_usernames
        assert limited_user["username"] not in listed_usernames
    finally:
        delete_user(access_token, unlimited_user["username"])
        delete_user(access_token, limited_user["username"])
        cleanup_groups(access_token, core, groups)


def test_users_get_filters_by_expire_date_range(access_token):
    core, groups = setup_groups(access_token, 1)
    now = datetime.now(UTC).replace(microsecond=0)
    early_expire = now + timedelta(days=5)
    late_expire = now + timedelta(days=45)
    early_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_expire_early"),
            "expire": early_expire.isoformat(),
        },
    )
    late_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_expire_late"),
            "expire": late_expire.isoformat(),
        },
    )

    try:
        response = client.get(
            "/api/users",
            headers=auth_headers(access_token),
            params={
                "expire_after": (now + timedelta(days=2)).isoformat(),
                "expire_before": (now + timedelta(days=10)).isoformat(),
            },
        )

        assert response.status_code == status.HTTP_200_OK
        listed_usernames = {user["username"] for user in response.json()["users"]}
        assert early_user["username"] in listed_usernames
        assert late_user["username"] not in listed_usernames
    finally:
        delete_user(access_token, early_user["username"])
        delete_user(access_token, late_user["username"])
        cleanup_groups(access_token, core, groups)


def test_users_get_filters_by_online_date_range(access_token):
    core, groups = setup_groups(access_token, 1)
    now = datetime.now(UTC).replace(microsecond=0)
    recent_online_at = now - timedelta(days=2)
    old_online_at = now - timedelta(days=20)
    recent_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_online_recent")},
    )
    old_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_online_old")},
    )
    never_online_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_online_never")},
    )

    try:
        set_user_online_at(recent_user["username"], recent_online_at)
        set_user_online_at(old_user["username"], old_online_at)

        response = client.get(
            "/api/users",
            headers=auth_headers(access_token),
            params={
                "online_after": (now - timedelta(days=7)).isoformat(),
                "online_before": now.isoformat(),
            },
        )

        assert response.status_code == status.HTTP_200_OK
        listed_usernames = {user["username"] for user in response.json()["users"]}
        assert recent_user["username"] in listed_usernames
        assert old_user["username"] not in listed_usernames
        assert never_online_user["username"] not in listed_usernames
    finally:
        delete_user(access_token, recent_user["username"])
        delete_user(access_token, old_user["username"])
        delete_user(access_token, never_online_user["username"])
        cleanup_groups(access_token, core, groups)


def test_users_get_filters_by_online_users(access_token):
    core, groups = setup_groups(access_token, 1)
    now = datetime.now(UTC).replace(microsecond=0)
    online_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_online_current")},
    )
    offline_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_online_offline")},
    )
    never_online_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_online_missing")},
    )

    try:
        set_user_online_at(online_user["username"], now - timedelta(seconds=30))
        set_user_online_at(offline_user["username"], now - timedelta(minutes=5))

        response = client.get(
            "/api/users",
            headers=auth_headers(access_token),
            params={"online": True},
        )

        assert response.status_code == status.HTTP_200_OK
        listed_usernames = {user["username"] for user in response.json()["users"]}
        assert online_user["username"] in listed_usernames
        assert offline_user["username"] not in listed_usernames
        assert never_online_user["username"] not in listed_usernames
    finally:
        delete_user(access_token, online_user["username"])
        delete_user(access_token, offline_user["username"])
        delete_user(access_token, never_online_user["username"])
        cleanup_groups(access_token, core, groups)


def test_users_get_filters_by_no_expire(access_token):
    core, groups = setup_groups(access_token, 1)
    no_expire_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_no_expire"),
        },
    )
    expiring_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_with_expire"),
            "expire": (datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)).isoformat(),
        },
    )

    try:
        response = client.get(
            "/api/users",
            headers=auth_headers(access_token),
            params={"no_expire": True},
        )

        assert response.status_code == status.HTTP_200_OK
        listed_usernames = {user["username"] for user in response.json()["users"]}
        assert no_expire_user["username"] in listed_usernames
        assert expiring_user["username"] not in listed_usernames
    finally:
        delete_user(access_token, no_expire_user["username"])
        delete_user(access_token, expiring_user["username"])
        cleanup_groups(access_token, core, groups)


def test_users_get_filters_by_admin_ids(access_token):
    core, groups = setup_groups(access_token, 1)
    admin_a = create_admin(access_token)
    admin_b = create_admin(access_token)
    user_a = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_admin_id_a")},
    )
    user_b = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_admin_id_b")},
    )

    try:
        set_owner_a = client.put(
            f"/api/user/{user_a['id']}/set_owner",
            headers=auth_headers(access_token),
            params={"admin_username": admin_a["username"]},
        )
        assert set_owner_a.status_code == status.HTTP_200_OK

        set_owner_b = client.put(
            f"/api/user/{user_b['id']}/set_owner",
            headers=auth_headers(access_token),
            params={"admin_username": admin_b["username"]},
        )
        assert set_owner_b.status_code == status.HTTP_200_OK

        response = client.get(
            "/api/users",
            headers=auth_headers(access_token),
            params={"admin_ids": admin_a["id"]},
        )

        assert response.status_code == status.HTTP_200_OK
        listed_usernames = {user["username"] for user in response.json()["users"]}
        assert user_a["username"] in listed_usernames
        assert user_b["username"] not in listed_usernames
    finally:
        delete_user(access_token, user_a["username"])
        delete_user(access_token, user_b["username"])
        delete_admin(access_token, admin_a["username"])
        delete_admin(access_token, admin_b["username"])
        cleanup_groups(access_token, core, groups)


def test_users_get_filters_by_data_limit_reset_strategy(access_token):
    core, groups = setup_groups(access_token, 1)
    daily_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_reset_daily"),
            "data_limit": 1024,
            "data_limit_reset_strategy": "day",
        },
    )
    no_reset_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_user_reset_no_reset"),
            "data_limit": 1024,
            "data_limit_reset_strategy": "no_reset",
        },
    )

    try:
        response = client.get(
            "/api/users",
            headers=auth_headers(access_token),
            params={"data_limit_reset_strategy": "day"},
        )

        assert response.status_code == status.HTTP_200_OK
        listed_usernames = {user["username"] for user in response.json()["users"]}
        assert daily_user["username"] in listed_usernames
        assert no_reset_user["username"] not in listed_usernames
    finally:
        delete_user(access_token, daily_user["username"])
        delete_user(access_token, no_reset_user["username"])
        cleanup_groups(access_token, core, groups)


def test_user_subscriptions(access_token):
    """Test that the user subscriptions route is accessible."""
    user_subscription_formats = [
        "",
        "info",
        "usage",
        "apps",
        "sing_box",
        "clash_meta",
        "clash",
        "outline",
        "links",
        "links_base64",
        "wireguard",
        "xray",
    ]

    core, groups = setup_groups(access_token, 1)
    hosts = create_hosts_for_inbounds(access_token)
    user = create_user(
        access_token,
        group_ids=[group["id"] for group in groups],
        payload={"username": unique_name("test_user_subscriptions")},
    )
    try:
        for usf in user_subscription_formats:
            url = f"{user['subscription_url']}/{usf}"
            response = client.get(url, headers={"Accept": "text/html"} if usf == "" else None)
            assert response.status_code == status.HTTP_200_OK
    finally:
        delete_user(access_token, user["username"])
        for host in hosts:
            client.delete(f"/api/host/{host['id']}", headers={"Authorization": f"Bearer {access_token}"})
        cleanup_groups(access_token, core, groups)


def test_user_subscription_head_route(access_token):
    """Test that HEAD /{token} returns headers without a body."""
    core, groups = setup_groups(access_token, 1)
    hosts = create_hosts_for_inbounds(access_token)
    user = create_user(
        access_token,
        group_ids=[group["id"] for group in groups],
        payload={"username": unique_name("test_head_sub")},
    )
    try:
        url = user["subscription_url"]
        for test_url in (url, f"{url}/"):
            head_response = client.head(test_url)
            assert head_response.status_code == status.HTTP_200_OK
            assert head_response.content == b""
            get_response = client.get(test_url)
            assert get_response.status_code == status.HTTP_200_OK
            for header in ("subscription-userinfo", "profile-title", "profile-update-interval"):
                if header in get_response.headers:
                    assert head_response.headers.get(header) == get_response.headers.get(header)
    finally:
        delete_user(access_token, user["username"])
        for host in hosts:
            client.delete(f"/api/host/{host['id']}", headers={"Authorization": f"Bearer {access_token}"})
        cleanup_groups(access_token, core, groups)


def test_user_routes_by_id_and_default_id(access_token):
    core, groups = setup_groups(access_token, 1)
    user = create_user(access_token, group_ids=[groups[0]["id"]], payload={"username": unique_name("id_routes_user")})
    try:
        by_id_get = client.get(f"/api/user/by-id/{user['id']}", headers=auth_headers(access_token))
        assert by_id_get.status_code == status.HTTP_200_OK
        assert by_id_get.json()["username"] == user["username"]

        default_get = client.get(f"/api/user/{user['id']}", headers=auth_headers(access_token))
        assert default_get.status_code == status.HTTP_200_OK
        assert default_get.json()["id"] == user["id"]

        patch_payload = {"note": "updated via by-id"}
        by_id_modify = client.put(
            f"/api/user/by-id/{user['id']}",
            headers=auth_headers(access_token),
            json=patch_payload,
        )
        assert by_id_modify.status_code == status.HTTP_200_OK
        assert by_id_modify.json()["note"] == patch_payload["note"]

        default_usage = client.get(
            f"/api/user/{user['id']}/usage",
            headers=auth_headers(access_token),
            params={"period": "hour"},
        )
        assert default_usage.status_code == status.HTTP_200_OK
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_modify_user_routes_distinguish_ids_and_usernames(access_token):
    core, groups = setup_groups(access_token, 1)
    id_user = create_user(access_token, group_ids=[groups[0]["id"]])
    username_user = None
    try:
        # This username parses to the other user's ID on the default route.
        numeric_username = str(id_user["id"]).zfill(20)
        username_user = create_user(access_token, username=numeric_username, group_ids=[groups[0]["id"]])
        headers = auth_headers(access_token)

        response = client.put(f"/api/user/{id_user['username']}", headers=headers, json={"note": "wrong route"})
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

        response = client.put(f"/api/user/{numeric_username}", headers=headers, json={"note": "by ID"})
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["id"] == id_user["id"]

        response = client.put(
            f"/api/user/by-username/{numeric_username}", headers=headers, json={"note": "by username"}
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["id"] == username_user["id"]
        assert response.json()["note"] == "by username"
        assert client.get(f"/api/user/{id_user['id']}", headers=headers).json()["note"] == "by ID"
    finally:
        if username_user:
            delete_user(access_token, username_user["username"])
        delete_user(access_token, id_user["username"])
        cleanup_groups(access_token, core, groups)


def test_get_users_count_metric_passes_filters(access_token, monkeypatch):
    start = datetime(2024, 2, 1, tzinfo=UTC)
    end = start + timedelta(days=7)
    counts = UserCountMetricStatsList(
        metric=UserCountMetric.online,
        start=start,
        end=end,
        period=Period.day,
        stats={5: [UserCountMetricStat(count=2, period_start=start)]},
    )
    operator = MagicMock()
    operator.get_users_count_metric = AsyncMock(return_value=counts)
    monkeypatch.setattr("app.routers.user.user_operator", operator)

    response = client.get(
        "/api/users/counts/online",
        headers=auth_headers(access_token),
        params=[
            ("start", start.isoformat()),
            ("end", end.isoformat()),
            ("period", "day"),
            ("node_id", "5"),
            ("group_by_node", "true"),
            ("admin", "admin-a"),
            ("admin", "admin-b"),
        ],
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == counts.model_dump(mode="json")

    awaited_kwargs = operator.get_users_count_metric.await_args.kwargs
    assert awaited_kwargs["metric"] == UserCountMetric.online
    query = awaited_kwargs["query"]
    assert query.owner == ["admin-a", "admin-b"]
    assert query.node_id == 5
    assert query.group_by_node is True
    assert query.period == Period.day
    assert query.start == start
    assert query.end == end


def test_get_users_count_metric_rejects_status_metric_node_scope(access_token):
    """validate_user_count_metric_scope is now enforced in the operation layer — test against real operation."""
    response = client.get(
        "/api/users/counts/expired",
        headers=auth_headers(access_token),
        params={"period": "day", "node_id": "5"},
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Only online user counts" in response.json()["detail"]


def test_subscription_url_new_token_and_legacy_compatibility(access_token):
    core, groups = setup_groups(access_token, 1)
    hosts = create_hosts_for_inbounds(access_token)
    user = create_user(
        access_token,
        group_ids=[group["id"] for group in groups],
        payload={"username": unique_name("legacy_sub_user")},
    )
    try:
        current_token_url = user["subscription_url"]
        current_links = client.get(f"{current_token_url}/links")
        assert current_links.status_code == status.HTTP_200_OK

        legacy_token = _build_legacy_subscription_token(user["username"])
        legacy_token_url = f"{current_token_url.rsplit('/', 1)[0]}/{legacy_token}"
        legacy_links = client.get(f"{legacy_token_url}/links")
        assert legacy_links.status_code == status.HTTP_200_OK
    finally:
        delete_user(access_token, user["username"])
        for host in hosts:
            client.delete(f"/api/host/{host['id']}", headers=auth_headers(access_token))
        cleanup_groups(access_token, core, groups)


def test_subscription_uses_inbound_flow_for_vless_udp443(access_token):
    """Inbound flow should be used even when user proxy settings do not define one."""
    config = deepcopy(XRAY_CONFIG)
    inbound = next(item for item in config["inbounds"] if item["tag"] == "VLESS TCP REALITY")
    inbound["tag"] = unique_name("vless_flow_udp443")
    inbound["settings"]["flow"] = "xtls-rprx-vision-udp443"

    core = create_core(access_token, name=unique_name("flow_core"), config=config)
    group = create_group(access_token, name=unique_name("flow_group"), inbound_tags=[inbound["tag"]])
    host_response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": unique_name("flow_host"),
            "address": ["127.0.0.1"],
            "port": 443,
            "inbound_tag": inbound["tag"],
            "priority": 1,
            "sni": ["example.com"],
        },
    )
    assert host_response.status_code == status.HTTP_201_CREATED
    host = host_response.json()
    user = create_user(
        access_token,
        group_ids=[group["id"]],
        payload={"username": unique_name("test_flow_subscription")},
    )

    try:
        assert "flow" not in user["proxy_settings"]["vless"]

        response = client.get(f"{user['subscription_url']}/links")
        assert response.status_code == status.HTTP_200_OK
        assert "flow=xtls-rprx-vision-udp443" in response.text
    finally:
        delete_user(access_token, user["username"])
        client.delete(f"/api/host/{host['id']}", headers=auth_headers(access_token))
        delete_group(access_token, group["id"])
        delete_core(access_token, core["id"])


def test_user_sub_update_user_agent(access_token):
    """Test that the user sub_update user_agent is accessible."""
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_agent")},
    )
    try:
        url = user["subscription_url"]
        user_agent = "v2rayNG/1.9.46 This is PasarGuard Test"
        ip = "203.0.113.10"
        client.get(url, headers={"User-Agent": user_agent, "X-Forwarded-For": ip})
        response = client.get(
            f"/api/user/{user['id']}/sub_update",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["updates"][0]["user_agent"] == user_agent
        assert response.json()["updates"][0]["ip"] == ip
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_user_subscription_info_returns_request_ip(access_token):
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_subscription_info_ip")},
    )
    try:
        ip = "198.51.100.7"
        response = client.get(f"{user['subscription_url']}/info", headers={"X-Forwarded-For": ip})
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["ip"] == ip
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_user_sub_update_user_agent_truncates_long_values(access_token):
    """Ensure overly long User-Agent strings are stored without failing."""
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_agent_truncate")},
    )
    try:
        url = user["subscription_url"]
        long_user_agent = "A" * 1000
        client.get(url, headers={"User-Agent": long_user_agent})
        response = client.get(
            f"/api/user/{user['id']}/sub_update",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["updates"][0]["user_agent"] == long_user_agent[:512]
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_user_subscription_applies_rule_response_headers(access_token):
    """Custom rule response headers should persist and keep subscription requests healthy."""
    settings_response = client.get("/api/settings", headers=auth_headers(access_token))
    assert settings_response.status_code == status.HTTP_200_OK
    original_subscription = settings_response.json()["subscription"]

    updated_subscription = {
        **original_subscription,
        "rules": [
            {
                "pattern": r"^PasarGuardRuleHeaderClient$",
                "target": "links",
                "response_headers": {
                    "x-subheader": "Hello {USERNAME}",
                    "profile-title": "Rule Profile {USERNAME}",
                },
            },
            *original_subscription["rules"],
        ],
    }

    update_response = client.put(
        "/api/settings",
        headers=auth_headers(access_token),
        json={"subscription": updated_subscription},
    )
    assert update_response.status_code == status.HTTP_200_OK
    assert update_response.json()["subscription"]["rules"][0]["response_headers"]["x-subheader"] == "Hello {USERNAME}"

    core, groups = setup_groups(access_token, 1)
    hosts = create_hosts_for_inbounds(access_token)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_rule_response_headers")},
    )

    try:
        response = client.get(
            user["subscription_url"],
            headers={"User-Agent": "PasarGuardRuleHeaderClient"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.text
    finally:
        restore_response = client.put(
            "/api/settings",
            headers=auth_headers(access_token),
            json={"subscription": original_subscription},
        )
        assert restore_response.status_code == status.HTTP_200_OK
        delete_user(access_token, user["username"])
        for host in hosts:
            client.delete(f"/api/host/{host['id']}", headers=auth_headers(access_token))
        cleanup_groups(access_token, core, groups)


def test_user_subscription_body_start_placement_moves_headers_into_body(access_token, mock_settings):
    """When header_placement is body_start, subscription metadata moves into #comment lines."""
    settings_response = client.get("/api/settings", headers=auth_headers(access_token))
    assert settings_response.status_code == status.HTTP_200_OK
    original_subscription = settings_response.json()["subscription"]

    updated_subscription = {
        **original_subscription,
        "header_placement": "body_start",
    }

    # tests/api mocks app.settings.get_settings to a static snapshot (see conftest.mock_settings).
    # The PUT reloads the settings caches from it, so mirror the change before saving, as the DB would.
    original_header_placement = mock_settings["subscription"].get("header_placement", "header")
    mock_settings["subscription"]["header_placement"] = "body_start"

    update_response = client.put(
        "/api/settings",
        headers=auth_headers(access_token),
        json={"subscription": updated_subscription},
    )
    assert update_response.status_code == status.HTTP_200_OK
    assert update_response.json()["subscription"]["header_placement"] == "body_start"

    core, groups = setup_groups(access_token, 1)
    hosts = create_hosts_for_inbounds(access_token)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_body_start_placement")},
    )

    try:
        response = client.get(user["subscription_url"], headers={"User-Agent": "GenericClient"})
        assert response.status_code == status.HTTP_200_OK
        assert "profile-update-interval" not in response.headers

        decoded = b64decode(response.text).decode()
        lines = [line for line in decoded.splitlines() if line]
        assert lines
        assert any(line.startswith("#profile-update-interval:") for line in lines)
        config_line_index = next(i for i, line in enumerate(lines) if not line.startswith("#"))
        comment_indexes = [i for i, line in enumerate(lines) if line.startswith("#")]
        assert all(i < config_line_index for i in comment_indexes)
    finally:
        mock_settings["subscription"]["header_placement"] = original_header_placement
        restore_response = client.put(
            "/api/settings",
            headers=auth_headers(access_token),
            json={"subscription": original_subscription},
        )
        assert restore_response.status_code == status.HTTP_200_OK
        delete_user(access_token, user["username"])
        for host in hosts:
            client.delete(f"/api/host/{host['id']}", headers=auth_headers(access_token))
        cleanup_groups(access_token, core, groups)


def test_wireguard_subscription_outputs_are_consistent(access_token):
    interface_private_key, _ = generate_wireguard_keypair()
    interface_public_key = get_wireguard_public_key(interface_private_key)
    interface_name = unique_name("wg_subscription")
    host_remark = "WG {USERNAME}"
    endpoint = "198.51.100.10"

    core = create_core(
        access_token,
        name=unique_name("wireguard_subscription_core"),
        config={
            "interface_name": interface_name,
            "private_key": interface_private_key,
            "listen_port": 51820,
            "address": ["10.30.0.1/24"],
        },
        type="wg",
        fallbacks=[],
    )

    host_response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": host_remark,
            "address": [endpoint],
            "port": 51820,
            "inbound_tag": interface_name,
            "priority": 1,
            "wireguard_overrides": {
                "dns": ["1.1.1.1", "8.8.8.8"],
            },
        },
    )
    assert host_response.status_code == status.HTTP_201_CREATED
    host_id = host_response.json()["id"]

    group = create_group(access_token, name=unique_name("wg_subscription_group"), inbound_tags=[interface_name])
    user = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_user")})
    expected_remark = f"WG {user['username']}"

    try:
        links_response = client.get(f"{user['subscription_url']}/links")
        wireguard_response = client.get(f"{user['subscription_url']}/wireguard")

        assert links_response.status_code == status.HTTP_200_OK
        assert wireguard_response.status_code == status.HTTP_200_OK

        link = links_response.text.strip()
        assert link.startswith("wireguard://")

        parsed = urlsplit(link)
        query = parse_qs(parsed.query)
        assert unquote(parsed.username or "") == user["proxy_settings"]["wireguard"]["private_key"]
        assert parsed.hostname == endpoint
        assert parsed.port == 51820
        assert query["publickey"] == [interface_public_key]
        assert "address" in query
        dynamic_address = query["address"][0]
        assert dynamic_address == user["proxy_settings"]["wireguard"]["peer_ips"][0]
        assert dynamic_address.endswith("/32")
        assert query["allowedips"] == ["0.0.0.0/0,::/0"]
        assert query["dns"] == ["1.1.1.1,8.8.8.8"]
        assert unquote(parsed.fragment) == expected_remark

        config_bodies = extract_wireguard_config_bodies(wireguard_response)
        assert len(config_bodies) == 1

        body = config_bodies[0]
        assert f"PrivateKey = {user['proxy_settings']['wireguard']['private_key']}" in body
        assert f"Address = {dynamic_address}" in body
        assert f"PublicKey = {interface_public_key}" in body
        assert "AllowedIPs = 0.0.0.0/0, ::/0" in body
        assert "DNS = 1.1.1.1, 8.8.8.8" in body
        assert f"Endpoint = {endpoint}:51820" in body
    finally:
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        client.delete(f"/api/host/{host_id}", headers=auth_headers(access_token))
        delete_core(access_token, core["id"])


def test_xray_subscription_includes_wireguard_outbound(access_token):
    interface_private_key, _ = generate_wireguard_keypair()
    interface_public_key = get_wireguard_public_key(interface_private_key)
    interface_name = unique_name("wg_xray_subscription")
    endpoint = "198.51.100.11"

    core = create_core(
        access_token,
        name=unique_name("wireguard_xray_core"),
        config={
            "interface_name": interface_name,
            "private_key": interface_private_key,
            "listen_port": 51820,
            "address": ["10.30.0.1/24"],
        },
        type="wg",
        fallbacks=[],
    )

    host_response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": "WG Xray {USERNAME}",
            "address": [endpoint],
            "port": 51820,
            "inbound_tag": interface_name,
            "priority": 1,
            "wireguard_overrides": {
                "keepalive_seconds": 25,
            },
        },
    )
    assert host_response.status_code == status.HTTP_201_CREATED
    host_id = host_response.json()["id"]

    group = create_group(access_token, name=unique_name("wg_xray_group"), inbound_tags=[interface_name])
    user = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_xray_user")})

    try:
        response = client.get(f"{user['subscription_url']}/xray")
        assert response.status_code == status.HTTP_200_OK

        configs = response.json()
        assert isinstance(configs, list)
        assert configs

        wireguard_outbounds = []
        for config in configs:
            for outbound in config.get("outbounds", []):
                if outbound.get("protocol") == "wireguard":
                    wireguard_outbounds.append(outbound)

        assert len(wireguard_outbounds) == 1

        outbound = wireguard_outbounds[0]
        assert outbound["tag"] == "proxy"
        settings = outbound["settings"]
        assert settings["secretKey"] == user["proxy_settings"]["wireguard"]["private_key"]
        assert settings["address"]
        assert settings["address"][0] == user["proxy_settings"]["wireguard"]["peer_ips"][0]
        assert settings["address"][0].startswith("10.")
        assert settings["address"][0].endswith("/32")
        assert settings["domainStrategy"] == "ForceIP"
        assert "mtu" not in settings
        peers = settings["peers"]
        assert len(peers) == 1
        peer = peers[0]
        assert peer["endpoint"] == f"{endpoint}:51820"
        assert peer["publicKey"] == interface_public_key
        assert peer["allowedIPs"] == ["0.0.0.0/0", "::/0"]
        assert peer["keepAlive"] == 25
    finally:
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        client.delete(f"/api/host/{host_id}", headers=auth_headers(access_token))
        delete_core(access_token, core["id"])


def test_xray_subscription_uses_host_specific_template_override(access_token):
    # Use a unique inbound tag so other tests' hosts can't affect config count.
    unique_inbound = unique_name("xray_override_inbound")
    core = create_core(
        access_token,
        config={
            "log": {"loglevel": "info"},
            "inbounds": [
                {
                    "tag": unique_inbound,
                    "listen": "0.0.0.0",
                    "port": 2087,
                    "protocol": "vmess",
                    "settings": {"clients": []},
                    "streamSettings": {"network": "ws", "wsSettings": {"path": "/yourpath"}, "security": "none"},
                }
            ],
            "outbounds": [{"protocol": "freedom", "tag": "DIRECT"}, {"protocol": "blackhole", "tag": "BLOCK"}],
        },
        fallbacks=[],
    )
    inbound = unique_inbound
    override_template = create_client_template(
        access_token,
        name=unique_name("xray_host_override_template"),
        template_type="xray_subscription",
        content=json.dumps({
            "log": {"loglevel": "warning"},
            "inbounds": [{"tag": "placeholder", "protocol": "vmess", "settings": {"clients": []}}],
            "outbounds": [{"tag": "template-marker", "protocol": "freedom", "settings": {}}],
        }),
    )

    host_response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": "Override Host {USERNAME}",
            "address": ["198.51.100.50"],
            "port": 443,
            "sni": ["override-template.example.com"],
            "inbound_tag": inbound,
            "priority": 1,
            "subscription_templates": {"xray": override_template["id"]},
        },
    )
    assert host_response.status_code == status.HTTP_201_CREATED
    host_id = host_response.json()["id"]

    group = create_group(access_token, name=unique_name("xray_override_group"), inbound_tags=[inbound])
    user = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("xray_override_user")})

    try:
        response = client.get(f"{user['subscription_url']}/xray")
        assert response.status_code == status.HTTP_200_OK

        configs = response.json()
        assert isinstance(configs, list)
        assert len(configs) == 1

        outbounds = configs[0]["outbounds"]
        assert any(outbound["tag"] == "template-marker" for outbound in outbounds)
    finally:
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        client.delete(f"/api/host/{host_id}", headers=auth_headers(access_token))
        delete_client_template(access_token, override_template["id"])
        delete_core(access_token, core["id"])


def test_xray_subscription_template_override_isolated_per_host(access_token):
    # Use a unique inbound tag so other tests' hosts can't affect config count.
    unique_inbound = unique_name("xray_isolated_inbound")
    core = create_core(
        access_token,
        config={
            "log": {"loglevel": "info"},
            "inbounds": [
                {
                    "tag": unique_inbound,
                    "listen": "0.0.0.0",
                    "port": 2087,
                    "protocol": "vmess",
                    "settings": {"clients": []},
                    "streamSettings": {"network": "ws", "wsSettings": {"path": "/yourpath"}, "security": "none"},
                }
            ],
            "outbounds": [{"protocol": "freedom", "tag": "DIRECT"}, {"protocol": "blackhole", "tag": "BLOCK"}],
        },
        fallbacks=[],
    )
    inbound = unique_inbound
    override_template = create_client_template(
        access_token,
        name=unique_name("xray_host_isolated_template"),
        template_type="xray_subscription",
        content=json.dumps({
            "log": {"loglevel": "warning"},
            "inbounds": [{"tag": "placeholder", "protocol": "vmess", "settings": {"clients": []}}],
            "outbounds": [{"tag": "template-marker", "protocol": "freedom", "settings": {}}],
        }),
    )

    first_host_response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": "Host With Template {USERNAME}",
            "address": ["198.51.100.60"],
            "port": 443,
            "sni": ["host-template.example.com"],
            "inbound_tag": inbound,
            "priority": 1,
            "subscription_templates": {"xray": override_template["id"]},
        },
    )
    assert first_host_response.status_code == status.HTTP_201_CREATED
    first_host_id = first_host_response.json()["id"]

    second_host_response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": "Host Without Template {USERNAME}",
            "address": ["198.51.100.61"],
            "port": 443,
            "sni": ["host-default.example.com"],
            "inbound_tag": inbound,
            "priority": 2,
        },
    )
    assert second_host_response.status_code == status.HTTP_201_CREATED
    second_host_id = second_host_response.json()["id"]

    group = create_group(access_token, name=unique_name("xray_isolated_group"), inbound_tags=[inbound])
    user = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("xray_isolated_user")})

    try:
        response = client.get(f"{user['subscription_url']}/xray")
        assert response.status_code == status.HTTP_200_OK

        configs = response.json()
        assert isinstance(configs, list)
        assert len(configs) == 2

        marker_count = 0
        for config in configs:
            outbounds = config.get("outbounds", [])
            if any(outbound.get("tag") == "template-marker" for outbound in outbounds):
                marker_count += 1

        assert marker_count == 1
    finally:
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        client.delete(f"/api/host/{first_host_id}", headers=auth_headers(access_token))
        client.delete(f"/api/host/{second_host_id}", headers=auth_headers(access_token))
        delete_client_template(access_token, override_template["id"])
        delete_core(access_token, core["id"])


def test_singbox_subscription_includes_wireguard_endpoint(access_token):
    interface_private_key, interface_public_key = generate_wireguard_keypair()
    pre_shared_key, _ = generate_wireguard_keypair()
    interface_name = unique_name("wg_singbox_subscription")
    endpoint = "198.51.100.12"

    core = create_core(
        access_token,
        name=unique_name("wireguard_singbox_core"),
        config={
            "interface_name": interface_name,
            "private_key": interface_private_key,
            "pre_shared_key": pre_shared_key,
            "listen_port": 51820,
            "address": ["10.30.0.1/24"],
        },
        type="wg",
        fallbacks=[],
    )

    host_response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": "WG Singbox {USERNAME}",
            "address": [endpoint],
            "port": 10001,
            "inbound_tag": interface_name,
            "priority": 1,
            "wireguard_overrides": {
                "mtu": 1408,
                "reserved": "0,0,0",
                "keepalive_seconds": 30,
            },
        },
    )
    assert host_response.status_code == status.HTTP_201_CREATED
    host_id = host_response.json()["id"]

    group = create_group(access_token, name=unique_name("wg_singbox_group"), inbound_tags=[interface_name])
    user = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_singbox_user")})
    expected_tag = f"WG Singbox {user['username']}"

    try:
        response = client.get(f"{user['subscription_url']}/sing_box")
        assert response.status_code == status.HTTP_200_OK

        config = response.json()
        wireguard_ep = next(
            (ep for ep in config.get("endpoints", []) if ep.get("type") == "wireguard"),
            None,
        )
        assert wireguard_ep is not None
        assert wireguard_ep["tag"] == expected_tag
        assert wireguard_ep["system"] is True
        assert wireguard_ep["name"] == "wg0"
        assert wireguard_ep["mtu"] == 1408
        assert wireguard_ep["address"]
        assert wireguard_ep["address"][0] == user["proxy_settings"]["wireguard"]["peer_ips"][0]
        assert wireguard_ep["address"][0].startswith("10.")
        assert wireguard_ep["address"][0].endswith("/32")
        assert wireguard_ep["private_key"] == user["proxy_settings"]["wireguard"]["private_key"]

        peers = wireguard_ep["peers"]
        assert len(peers) == 1
        peer = peers[0]
        assert peer["address"] == endpoint
        assert peer["port"] == 10001
        assert peer["public_key"] == interface_public_key
        assert peer["pre_shared_key"] == pre_shared_key
        assert peer["allowed_ips"] == ["0.0.0.0/0", "::/0"]
        assert peer["persistent_keepalive_interval"] == 30
        assert peer["reserved"] == [0, 0, 0]

        selector = next((outbound for outbound in config.get("outbounds", []) if outbound.get("tag") == "proxy"), None)
        if selector is not None:
            assert expected_tag in selector.get("outbounds", [])

        urltest = next(
            (outbound for outbound in config.get("outbounds", []) if outbound.get("type") == "urltest"), None
        )
        if urltest is not None:
            assert expected_tag in urltest.get("outbounds", [])
    finally:
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        client.delete(f"/api/host/{host_id}", headers=auth_headers(access_token))
        delete_core(access_token, core["id"])


def test_user_can_be_assigned_to_multiple_wireguard_interfaces(access_token):
    first_private_key, _ = generate_wireguard_keypair()
    second_private_key, _ = generate_wireguard_keypair()
    first_interface = unique_name("wg_multi_a")
    second_interface = unique_name("wg_multi_b")
    first_endpoint = "198.51.100.21"
    second_endpoint = "198.51.100.22"

    first_core = create_core(
        access_token,
        name=unique_name("wireguard_multi_core_a"),
        config={
            "interface_name": first_interface,
            "private_key": first_private_key,
            "listen_port": 51820,
            "address": ["10.30.10.1/24"],
        },
        type="wg",
        fallbacks=[],
    )
    second_core = create_core(
        access_token,
        name=unique_name("wireguard_multi_core_b"),
        config={
            "interface_name": second_interface,
            "private_key": second_private_key,
            "listen_port": 51821,
            "address": ["10.40.10.1/24"],
        },
        type="wg",
        fallbacks=[],
    )

    first_host_response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": "WG Multi A {USERNAME}",
            "address": [first_endpoint],
            "port": 51820,
            "inbound_tag": first_interface,
            "priority": 1,
        },
    )
    assert first_host_response.status_code == status.HTTP_201_CREATED
    first_host_id = first_host_response.json()["id"]

    second_host_response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": "WG Multi B {USERNAME}",
            "address": [second_endpoint],
            "port": 51821,
            "inbound_tag": second_interface,
            "priority": 2,
        },
    )
    assert second_host_response.status_code == status.HTTP_201_CREATED
    second_host_id = second_host_response.json()["id"]

    group = create_group(
        access_token,
        name=unique_name("wg_multi_group"),
        inbound_tags=[first_interface, second_interface],
    )
    user = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_multi_user")})

    try:
        # One allocation per subnet: a distinct peer address on each WG interface
        peer_ips = user["proxy_settings"]["wireguard"]["peer_ips"]

        assert isinstance(peer_ips, list)
        # .1 is the server on both interfaces, so the first user gets .2 in each subnet
        assert sorted(peer_ips) == ["10.30.10.2/32", "10.40.10.2/32"]

        links_response = client.get(f"{user['subscription_url']}/links")
        assert links_response.status_code == status.HTTP_200_OK

        links_by_endpoint: dict[str, dict[str, list[str]]] = {}
        for line in links_response.text.splitlines():
            if not line.startswith("wireguard://"):
                continue
            parsed = urlsplit(line.strip())
            links_by_endpoint[f"{parsed.hostname}:{parsed.port}"] = parse_qs(parsed.query)

        # each interface's config only carries the peer IP from its own subnet
        assert links_by_endpoint[f"{first_endpoint}:51820"]["address"] == ["10.30.10.2/32"]
        assert links_by_endpoint[f"{second_endpoint}:51821"]["address"] == ["10.40.10.2/32"]

        wireguard_response = client.get(f"{user['subscription_url']}/wireguard")
        assert wireguard_response.status_code == status.HTTP_200_OK
        config_bodies = extract_wireguard_config_bodies(wireguard_response)
        assert len(config_bodies) == 2

        expected_endpoints = {f"Endpoint = {first_endpoint}:51820", f"Endpoint = {second_endpoint}:51821"}
        actual_endpoints = set()
        for body in config_bodies:
            if f"Endpoint = {first_endpoint}:51820" in body:
                assert "Address = 10.30.10.2/32" in body
            else:
                assert "Address = 10.40.10.2/32" in body
            for endpoint in expected_endpoints:
                if endpoint in body:
                    actual_endpoints.add(endpoint)
        assert actual_endpoints == expected_endpoints

        # Test no-op update preserves allocated peer_ips
        update_response = client.put(
            f"/api/user/{user['id']}",
            headers=auth_headers(access_token),
            json={"note": "keep existing wireguard allocations"},
        )
        assert update_response.status_code == status.HTTP_200_OK
        assert update_response.json()["proxy_settings"]["wireguard"]["peer_ips"] == peer_ips
    finally:
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        client.delete(f"/api/host/{first_host_id}", headers=auth_headers(access_token))
        client.delete(f"/api/host/{second_host_id}", headers=auth_headers(access_token))
        delete_core(access_token, first_core["id"])
        delete_core(access_token, second_core["id"])



def test_format_rule_response_headers_supports_strings_and_json():
    rule = SubRule(
        pattern=r"^TestClient$",
        target=ConfigFormat.links,
        response_headers={
            "x-subheader": "Hello {USERNAME}",
            "x-json": {"enabled": True, "count": 2},
        },
    )

    headers = SubscriptionOperation._format_rule_response_headers(rule, {"USERNAME": "alice"})

    assert headers["x-subheader"] == "Hello alice"
    assert headers["x-json"] == '{"enabled":true,"count":2}'


def test_format_announce_supports_dynamic_variables():
    sub_settings = Subscription(rules=[], announce="Hello {USERNAME}, {DATA_LEFT} left")

    announce = SubscriptionOperation._format_announce(
        sub_settings,
        {"USERNAME": "alice", "DATA_LEFT": "1 GB"},
    )

    assert announce == "Hello alice, 1 GB left"


def test_format_announce_url_supports_dynamic_variables():
    sub_settings = Subscription(rules=[], announce_url="https://status.example.com/{USERNAME}")

    announce_url = SubscriptionOperation._format_announce_url(
        sub_settings,
        {"USERNAME": "alice"},
    )

    assert announce_url == "https://status.example.com/alice"


def test_detect_client_rule_matches_user_agent():
    rule = SubRule(
        pattern=r"^PasarGuardRuleHeaderClient$",
        target=ConfigFormat.links,
        response_headers={"x-subheader": "Hello {USERNAME}"},
    )

    matched_rule = SubscriptionOperation.detect_client_rule("PasarGuardRuleHeaderClient", [rule])

    assert matched_rule is not None
    assert matched_rule.target == ConfigFormat.links
    assert matched_rule.response_headers["x-subheader"] == "Hello {USERNAME}"


def test_split_headers_for_placement_keeps_headers_unchanged_by_default():
    headers = {"profile-update-interval": "1", "content-disposition": 'attachment; filename="x"'}

    result_headers, body_lines = SubscriptionOperation._split_headers_for_placement(
        headers, HeaderPlacement.header, ConfigFormat.links
    )

    assert result_headers == headers
    assert body_lines == []


def test_split_headers_for_placement_moves_headers_to_body_for_safe_format():
    headers = {
        "profile-update-interval": "1",
        "content-disposition": 'attachment; filename="x"',
        "cache-control": "no-store",
    }

    result_headers, body_lines = SubscriptionOperation._split_headers_for_placement(
        headers, HeaderPlacement.body_start, ConfigFormat.links
    )

    assert result_headers == {
        "content-disposition": 'attachment; filename="x"',
        "cache-control": "no-store",
    }
    assert body_lines == ["#profile-update-interval: 1"]


def test_split_headers_for_placement_falls_back_to_header_for_json_formats():
    headers = {"profile-update-interval": "1"}

    result_headers, body_lines = SubscriptionOperation._split_headers_for_placement(
        headers, HeaderPlacement.body_start, ConfigFormat.xray
    )

    assert result_headers == headers
    assert body_lines == []


def test_inject_body_placement_prepends_lines_for_plain_text():
    result = inject_body_placement("vless://example", ["#profile-update-interval: 1"], "body_start", False)

    assert result == "#profile-update-interval: 1\nvless://example"


def test_inject_body_placement_appends_lines_for_plain_text():
    result = inject_body_placement("vless://example", ["#profile-update-interval: 1"], "body_end", False)

    assert result == "vless://example\n#profile-update-interval: 1"


def test_inject_body_placement_prepends_lines_for_base64():
    encoded = b64encode(b"vless://example").decode()

    result = inject_body_placement(encoded, ["#profile-update-interval: 1"], "body_start", True)

    decoded = b64decode(result).decode()
    assert decoded == "#profile-update-interval: 1\nvless://example"


def test_inject_body_placement_appends_lines_for_base64():
    encoded = b64encode(b"vless://example").decode()

    result = inject_body_placement(encoded, ["#profile-update-interval: 1"], "body_end", True)

    decoded = b64decode(result).decode()
    assert decoded == "vless://example\n#profile-update-interval: 1"


def test_inject_body_placement_leaves_bytes_untouched():
    original = b"raw-binary-config"

    result = inject_body_placement(original, ["#profile-update-interval: 1"], "body_start", False)

    assert result is original


def test_user_get(access_token):
    """Test that the user get by id route is accessible."""
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_get")},
    )
    try:
        response = client.get(
            f"/api/users?username={user['username']}",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["users"]) == 1
        assert response.json()["users"][0]["username"] == user["username"]
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_reset_user_usage(access_token):
    """Test that the user usage can be reset."""
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_reset")},
    )
    try:
        response = client.post(
            f"/api/user/{user['id']}/reset",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def _put_user_back_on_hold(access_token: str, user: dict, how: str) -> dict:
    if how == "toggle":
        response = client.put(
            f"/api/user/{user['id']}/disabled", headers=auth_headers(access_token), json={"disabled": False}
        )
    elif how == "bulk_enable":
        response = client.post("/api/users/bulk/enable", headers=auth_headers(access_token), json={"ids": [user["id"]]})
        assert response.status_code == status.HTTP_200_OK
        response = client.get(f"/api/user/{user['id']}", headers=auth_headers(access_token))
    else:
        response = client.put(
            f"/api/user/{user['id']}",
            headers=auth_headers(access_token),
            json={"status": "on_hold", "on_hold_expire_duration": 3600},
        )
    assert response.status_code == status.HTTP_200_OK
    return response.json()


def test_user_put_back_on_hold_ignores_earlier_traffic(access_token):
    core, groups = setup_groups(access_token, 1)
    try:
        for how in ("toggle", "bulk_enable", "modify"):
            user = create_user(
                access_token,
                group_ids=[groups[0]["id"]],
                payload={
                    "username": unique_name(f"test_re_hold_{how}"),
                    "status": "on_hold",
                    "on_hold_expire_duration": 3600,
                },
            )
            try:
                # It connected while on hold and was disabled before the review activated it. Whole seconds, a few
                # seconds back: MySQL DATETIME drops fractions, and the later edit must still land after it.
                seen_at = (datetime.now(UTC) - timedelta(seconds=3)).replace(microsecond=0)
                set_user_online_at(user["username"], seen_at)
                response = client.put(
                    f"/api/user/{user['id']}/disabled",
                    headers=auth_headers(access_token),
                    json={"disabled": True},
                )
                assert response.status_code == status.HTTP_200_OK

                data = _put_user_back_on_hold(access_token, user, how)
                assert data["status"] == "on_hold", how
                # The last-online time is kept, but going back on hold counts as an edit, so only traffic
                # after it may start the user's period or stop the on-hold timeout.
                assert datetime.fromisoformat(data["online_at"]) == seen_at, how
                assert data["edit_at"] is not None and datetime.fromisoformat(data["edit_at"]) > seen_at, how
            finally:
                delete_user(access_token, user["username"])
    finally:
        cleanup_groups(access_token, core, groups)


def test_reset_on_hold_user_usage_preserves_hold_state(access_token):
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_on_hold_reset"),
            "status": "on_hold",
            "on_hold_expire_duration": 3600,
        },
    )

    async def _seed_usage():
        async with TestSession() as session:
            await session.execute(update(User).where(User.id == user["id"]).values(used_traffic=100))
            await session.commit()

    try:
        asyncio.run(_seed_usage())

        response = client.post(
            f"/api/user/by-id/{user['id']}/reset",
            headers=auth_headers(access_token),
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] == "on_hold"
        assert data["on_hold_expire_duration"] == 3600
        assert data["expire"] is None
        assert data["used_traffic"] == 0
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_reset_user_usage_only_cleans_chart_data_when_enabled(access_token, monkeypatch):
    """Test that user reset preserves chart data unless the chart cleanup setting is on."""
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_reset_chart_data")},
    )

    async def _add_chart_row():
        async with TestSession() as session:
            session.add(
                NodeUserUsage(
                    user_id=user["id"],
                    node_id=None,
                    created_at=datetime.now(UTC) - timedelta(minutes=10),
                    used_traffic=123,
                )
            )
            await session.commit()

    # API tests serve the cached settings getters from a fixed row, so the setting is served from memory here
    def set_clean_chart_data(value: bool) -> None:
        general = General(usage=UsageSettings(reset_usage_clean_chart_data=value))

        async def get_general_settings():
            return general

        monkeypatch.setattr(user_operation_module, "general_settings", get_general_settings)

    try:
        set_clean_chart_data(False)
        asyncio.run(_add_chart_row())
        assert count_user_chart_rows(user["id"]) == 1

        response = client.post(
            f"/api/user/by-id/{user['id']}/reset",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert count_user_chart_rows(user["id"]) == 1

        set_clean_chart_data(True)
        response = client.post(
            f"/api/user/by-id/{user['id']}/reset",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert count_user_chart_rows(user["id"]) == 0
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_user_update(access_token):
    """Test that the user update route is accessible."""
    core, groups = setup_groups(access_token, 2)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_update")},
    )
    try:
        response = client.put(
            f"/api/user/{user['id']}",
            headers={"Authorization": f"Bearer {access_token}"},
            json={
                "group_ids": [groups[1]["id"]],
                "data_limit": (1024 * 1024 * 1024 * 10),
                "next_plan": {"data_limit": 10000, "expire": 10000, "add_remaining_traffic": False},
            },
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["group_ids"] == [groups[1]["id"]]
        assert response.json()["data_limit"] == (1024 * 1024 * 1024 * 10)
        assert response.json()["next_plan"]["data_limit"] == 10000
        assert response.json()["next_plan"]["expire"] == 10000
        assert response.json()["next_plan"]["add_remaining_traffic"] is False
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_reset_by_next_user_usage(access_token):
    """Test that the user next plan is available."""
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_next_plan")},
    )
    try:
        update = client.put(
            f"/api/user/{user['id']}",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"next_plan": {"data_limit": 100, "expire": 100, "add_remaining_traffic": True}},
        )
        assert update.status_code == status.HTTP_200_OK
        response = client.post(
            f"/api/user/{user['id']}/active_next",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def _activate_next_plan_template(access_token: str, user_id: int, template_id: int) -> dict:
    """Give the user a template next plan and activate it now."""
    update = client.put(
        f"/api/user/{user_id}",
        headers=auth_headers(access_token),
        json={"next_plan": {"user_template_id": template_id}},
    )
    assert update.status_code == status.HTTP_200_OK, update.text
    response = client.post(f"/api/user/{user_id}/active_next", headers=auth_headers(access_token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


def test_next_plan_with_on_hold_template_keeps_user_on_hold(access_token):
    """An on-hold template renewal stays on hold, with the template's timeout turned into a deadline."""
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(
        access_token,
        group_ids=[groups[0]["id"]],
        expire_duration=86400 * 30,
        status_value="on_hold",
        on_hold_timeout=86400 * 7,
    )
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_next_plan_on_hold")},
    )
    try:
        before = datetime.now(UTC)
        body = _activate_next_plan_template(access_token, user["id"], template["id"])

        assert body["status"] == "on_hold"
        assert not body["expire"]
        assert body["on_hold_expire_duration"] == 86400 * 30
        on_hold_timeout = datetime.fromisoformat(body["on_hold_timeout"])
        if on_hold_timeout.tzinfo is None:
            on_hold_timeout = on_hold_timeout.replace(tzinfo=UTC)
        assert timedelta(days=7, minutes=-2) < on_hold_timeout - before < timedelta(days=7, minutes=2)
    finally:
        delete_user(access_token, user["username"])
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_next_plan_with_active_template_clears_on_hold_fields(access_token):
    """Moving an on-hold user to an immediate plan drops the old hold, so it cannot start later."""
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]], expire_duration=86400 * 30)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("test_next_plan_active"),
            "status": "on_hold",
            "on_hold_expire_duration": 3600,
        },
    )
    try:
        body = _activate_next_plan_template(access_token, user["id"], template["id"])

        assert body["status"] == "active"
        assert body["expire"]
        assert not body["on_hold_expire_duration"]
        assert not body["on_hold_timeout"]
    finally:
        delete_user(access_token, user["username"])
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_revoke_user_subscription(access_token):
    """Test revoke user subscription info."""
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_revoke")},
    )
    try:
        old_subscription_url = user["subscription_url"]
        response = client.post(
            f"/api/user/{user['id']}/revoke_sub",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK
        # This request intentionally follows immediately: MySQL/MariaDB used
        # to truncate sub_revoked_at to whole seconds, leaving a v5 token
        # issued earlier in the same second valid.
        assert client.get(old_subscription_url).status_code == status.HTTP_404_NOT_FOUND
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_revoke_user_subscription_regenerates_wireguard_keys(access_token):
    interface_private_key, _ = generate_wireguard_keypair()
    interface_name = unique_name("wg_revoke")
    core = create_core(
        access_token,
        name=unique_name("wireguard_revoke_core"),
        config={
            "interface_name": interface_name,
            "private_key": interface_private_key,
            "listen_port": 51820,
            "address": ["10.45.0.1/24"],
        },
        type="wg",
        fallbacks=[],
    )
    group = create_group(access_token, name=unique_name("wg_revoke_group"), inbound_tags=[interface_name])
    user = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_revoke_user")})
    old_wireguard = user["proxy_settings"]["wireguard"]

    try:
        assert old_wireguard["private_key"]
        assert old_wireguard["public_key"] == get_wireguard_public_key(old_wireguard["private_key"])
        assert old_wireguard["peer_ips"]

        response = client.post(
            f"/api/user/{user['id']}/revoke_sub",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK

        wireguard = response.json()["proxy_settings"]["wireguard"]
        assert wireguard["private_key"]
        assert wireguard["public_key"] == get_wireguard_public_key(wireguard["private_key"])
        assert wireguard["private_key"] != old_wireguard["private_key"]
        assert wireguard["public_key"] != old_wireguard["public_key"]
        assert wireguard["peer_ips"] == old_wireguard["peer_ips"]
    finally:
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        delete_core(access_token, core["id"])


def test_user_delete(access_token):
    """Test that the user delete route is accessible."""
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_delete")},
    )
    try:
        response = client.delete(
            f"/api/user/{user['id']}",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT
    finally:
        cleanup_groups(access_token, core, groups)


def test_create_user_with_template(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]])
    username = unique_name("test_user_template")
    try:
        response = client.post(
            "/api/user/from_template",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"username": username, "user_template_id": template["id"]},
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["username"] == username
        assert response.json()["data_limit"] == template["data_limit"]
        assert response.json()["status"] == template["status"]
    finally:
        delete_user(access_token, username)
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_role_requiring_template_cannot_manually_create_user(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]])
    role = _create_template_required_user_role(access_token, template_ids=[template["id"]])
    admin = create_admin(access_token, role_id=role["id"])
    admin_token = _login(admin["username"], admin["password"])
    manual_username = unique_name("manual_template_required")
    template_username = unique_name("template_required")
    template_user_created = False

    try:
        manual_response = client.post(
            "/api/user",
            headers=auth_headers(admin_token),
            json={
                "username": manual_username,
                "proxy_settings": {},
                "data_limit": 1024 * 1024,
                "data_limit_reset_strategy": "no_reset",
                "status": "active",
                "group_ids": [groups[0]["id"]],
            },
        )
        assert manual_response.status_code == status.HTTP_403_FORBIDDEN
        assert manual_response.json()["detail"] == "Manual user create/modify is not allowed for your role"

        template_response = client.post(
            "/api/user/from_template",
            headers=auth_headers(admin_token),
            json={"username": template_username, "user_template_id": template["id"]},
        )
        assert template_response.status_code == status.HTTP_201_CREATED
        assert template_response.json()["username"] == template_username
        template_user_created = True
    finally:
        if template_user_created:
            delete_user(access_token, template_username)
        delete_admin(access_token, admin["username"])
        _delete_role(access_token, role["id"])
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_template_users_respect_role_hwid_limits(access_token):
    core, groups = setup_groups(access_token, 1)
    above_template = create_user_template(access_token, group_ids=[groups[0]["id"]], hwid_limit=5)
    unlimited_template = create_user_template(access_token, group_ids=[groups[0]["id"]], hwid_limit=0)
    allowed_template = create_user_template(access_token, group_ids=[groups[0]["id"]], hwid_limit=2)
    role = _create_limited_user_creator_role(access_token)
    admin = create_admin(access_token, role_id=role["id"])
    admin_token = _login(admin["username"], admin["password"])
    owner_user_id = None

    try:
        response = client.post(
            "/api/user/from_template",
            headers=auth_headers(admin_token),
            json={"username": unique_name("tmpl_hwid_above"), "user_template_id": above_template["id"]},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "HWID limit cannot exceed 3"

        response = client.post(
            "/api/user/from_template",
            headers=auth_headers(admin_token),
            json={"username": unique_name("tmpl_hwid_unlimited"), "user_template_id": unlimited_template["id"]},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "HWID limit cannot be unlimited; maximum is 3"

        response = client.post(
            "/api/users/bulk/from_template",
            headers=auth_headers(admin_token),
            json={"count": 2, "strategy": "random", "user_template_id": above_template["id"]},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "HWID limit cannot exceed 3"
        listed = client.get("/api/users", params={"admin": [admin["username"]]}, headers=auth_headers(access_token))
        assert listed.json()["total"] == 0

        user_ids = []
        for _ in range(2):
            response = client.post(
                "/api/user/from_template",
                headers=auth_headers(admin_token),
                json={"username": unique_name("tmpl_hwid_allowed"), "user_template_id": allowed_template["id"]},
            )
            assert response.status_code == status.HTTP_201_CREATED
            user = response.json()
            assert user["hwid_limit"] == 2
            user_ids.append(user["id"])

        response = client.put(
            f"/api/user/from_template/{user_ids[0]}",
            headers=auth_headers(admin_token),
            json={"user_template_id": above_template["id"]},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "HWID limit cannot exceed 3"

        response = client.post(
            "/api/users/bulk/apply_template",
            headers=auth_headers(admin_token),
            json={"ids": user_ids, "user_template_id": above_template["id"]},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "HWID limit cannot exceed 3"

        for user_id in user_ids:
            response = client.get(f"/api/user/{user_id}", headers=auth_headers(access_token))
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["hwid_limit"] == 2

        response = client.post(
            "/api/user/from_template",
            headers=auth_headers(access_token),
            json={"username": unique_name("owner_unlimited_hwid"), "user_template_id": unlimited_template["id"]},
        )
        assert response.status_code == status.HTTP_201_CREATED
        owner_user_id = response.json()["id"]
    finally:
        if owner_user_id is not None:
            client.delete(f"/api/user/{owner_user_id}", headers=auth_headers(access_token))
        client.delete(f"/api/admin/by-id/{admin['id']}/users", headers=auth_headers(access_token))
        delete_admin(access_token, admin["username"])
        _delete_role(access_token, role["id"])
        for template in (above_template, unlimited_template, allowed_template):
            delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


@pytest.mark.parametrize("mode", ["manual", "from_template", "bulk_from_template"])
def test_parallel_creates_respect_role_max_users(access_token, mode):
    if ":memory:" in DATABASE_URL:
        pytest.skip("needs a database that separate connections share")

    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]]) if mode != "manual" else None
    response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("max_users_race"),
            "permissions": {"users": {"create": True, "read": True}},
            "limits": {"max_users": 1},
        },
    )
    assert response.status_code == status.HTTP_201_CREATED
    role = response.json()
    admin = create_admin(access_token, role_id=role["id"])
    admin_token = _login(admin["username"], admin["password"])
    if mode == "manual":
        url, limit_error = "/api/user", "User limit reached (1)"
        payloads = [
            {"username": unique_name("race"), "proxy_settings": {}, "group_ids": [groups[0]["id"]], "status": "active"}
            for _ in range(8)
        ]
    elif mode == "from_template":
        url, limit_error = "/api/user/from_template", "User limit reached (1)"
        payloads = [{"username": unique_name("race"), "user_template_id": template["id"]} for _ in range(8)]
    else:
        url, limit_error = "/api/users/bulk/from_template", "Bulk create would exceed user limit (1)"
        payloads = [{"count": 1, "strategy": "random", "user_template_id": template["id"]} for _ in range(8)]

    # Independent connections, so the requests really race on the quota check.
    racing_engine = create_async_engine(
        DATABASE_URL, poolclass=NullPool, connect_args={"timeout": 30} if IS_SQLITE else {}
    )
    racing_session = async_sessionmaker(racing_engine, autoflush=False, expire_on_commit=False)

    async def racing_db():
        async with racing_session() as db:
            yield db

    async def burst():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as racing_client:
            return await asyncio.gather(
                *(racing_client.post(url, headers=auth_headers(admin_token), json=payload) for payload in payloads)
            )

    previous_get_db = app.dependency_overrides[base.get_db]
    app.dependency_overrides[base.get_db] = racing_db
    try:
        responses = asyncio.run(burst())
    finally:
        app.dependency_overrides[base.get_db] = previous_get_db
        asyncio.run(racing_engine.dispose())

    try:
        codes = sorted(r.status_code for r in responses)
        assert codes == [status.HTTP_201_CREATED] + [status.HTTP_400_BAD_REQUEST] * 7
        assert all(r.json()["detail"] == limit_error for r in responses if r.status_code == 400)
        listed = client.get("/api/users", params={"admin": [admin["username"]]}, headers=auth_headers(access_token))
        assert listed.json()["total"] == 1
    finally:
        client.delete(f"/api/admin/by-id/{admin['id']}/users", headers=auth_headers(access_token))
        delete_admin(access_token, admin["username"])
        _delete_role(access_token, role["id"])
        if template is not None:
            delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def _create_group_restricted_user_role(access_token: str, *, allowed_group_ids: list[int]) -> dict:
    response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("group_restricted_user_role"),
            "permissions": {
                "users": {"create": True, "read": True, "update": True, "delete": True},
                "groups": {"read": True, "read_simple": True},
                "templates": {"create": True, "read": True, "update": True},
            },
            "access": {
                "require_template": False,
                "allowed_template_ids": None,
                "allowed_group_ids": allowed_group_ids,
            },
        },
    )
    assert response.status_code == status.HTTP_201_CREATED
    return response.json()


def test_role_allowed_group_ids_blocks_assigning_unknown_group_by_id(access_token):
    """Knowing a group ID must not bypass allowed_group_ids on user assignment."""
    core, groups = setup_groups(access_token, 2)
    allowed_group, forbidden_group = groups
    role = _create_group_restricted_user_role(access_token, allowed_group_ids=[allowed_group["id"]])
    admin = create_admin(access_token, role_id=role["id"])
    admin_token = _login(admin["username"], admin["password"])
    created_username = None
    mixed_user = None

    try:
        list_response = client.get("/api/groups", headers=auth_headers(admin_token))
        assert list_response.status_code == status.HTTP_200_OK
        listed_ids = {group["id"] for group in list_response.json()["groups"]}
        assert allowed_group["id"] in listed_ids
        assert forbidden_group["id"] not in listed_ids

        forbidden_get = client.get(f"/api/group/{forbidden_group['id']}", headers=auth_headers(admin_token))
        assert forbidden_get.status_code == status.HTTP_404_NOT_FOUND

        create_forbidden = client.post(
            "/api/user",
            headers=auth_headers(admin_token),
            json={
                "username": unique_name("group_acl_denied"),
                "proxy_settings": {},
                "data_limit": 1024 * 1024,
                "data_limit_reset_strategy": "no_reset",
                "status": "active",
                "group_ids": [forbidden_group["id"]],
            },
        )
        assert create_forbidden.status_code == status.HTTP_404_NOT_FOUND
        assert create_forbidden.json()["detail"] == "Group not found"

        create_allowed = client.post(
            "/api/user",
            headers=auth_headers(admin_token),
            json={
                "username": unique_name("group_acl_allowed"),
                "proxy_settings": {},
                "data_limit": 1024 * 1024,
                "data_limit_reset_strategy": "no_reset",
                "status": "active",
                "group_ids": [allowed_group["id"]],
            },
        )
        assert create_allowed.status_code == status.HTTP_201_CREATED
        created_username = create_allowed.json()["username"]
        created_id = create_allowed.json()["id"]
        assert create_allowed.json()["group_ids"] == [allowed_group["id"]]

        modify_forbidden = client.put(
            f"/api/user/{created_id}",
            headers=auth_headers(admin_token),
            json={"group_ids": [allowed_group["id"], forbidden_group["id"]]},
        )
        assert modify_forbidden.status_code == status.HTTP_404_NOT_FOUND
        assert modify_forbidden.json()["detail"] == "Group not found"

        # Owner-created user may already have a forbidden group; admin can keep it, but not add another.
        mixed_user = create_user(
            access_token,
            group_ids=[allowed_group["id"], forbidden_group["id"]],
            payload={"username": unique_name("group_acl_mixed")},
        )
        keep_existing = client.put(
            f"/api/user/{mixed_user['id']}",
            headers=auth_headers(admin_token),
            json={"group_ids": [allowed_group["id"], forbidden_group["id"]], "note": "keep"},
        )
        assert keep_existing.status_code == status.HTTP_200_OK
        assert set(keep_existing.json()["group_ids"]) == {allowed_group["id"], forbidden_group["id"]}
    finally:
        if created_username:
            delete_user(access_token, created_username)
        if mixed_user is not None:
            delete_user(access_token, mixed_user["username"])
        delete_admin(access_token, admin["username"])
        _delete_role(access_token, role["id"])
        cleanup_groups(access_token, core, groups)


def test_role_allowed_group_ids_blocks_template_group_assignment(access_token):
    core, groups = setup_groups(access_token, 2)
    allowed_group, forbidden_group = groups
    role = _create_group_restricted_user_role(access_token, allowed_group_ids=[allowed_group["id"]])
    admin = create_admin(access_token, role_id=role["id"])
    admin_token = _login(admin["username"], admin["password"])

    try:
        response = client.post(
            "/api/user_template",
            headers=auth_headers(admin_token),
            json={
                "name": unique_name("group_acl_template"),
                "data_limit": 1024 * 1024,
                "expire_duration": 3600,
                "status": "active",
                "group_ids": [forbidden_group["id"]],
            },
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["detail"] == "Group not found"
    finally:
        delete_admin(access_token, admin["username"])
        _delete_role(access_token, role["id"])
        cleanup_groups(access_token, core, groups)


def test_modify_user_with_template(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]])
    username = unique_name("test_user_template_modify")
    client.post(
        "/api/user/from_template",
        headers={"Authorization": f"Bearer {access_token}"},
        json={"username": username, "user_template_id": template["id"]},
    )
    user_lookup = client.get(
        "/api/users",
        headers={"Authorization": f"Bearer {access_token}"},
        params={"username": username},
    )
    assert user_lookup.status_code == status.HTTP_200_OK
    created_user = next((item for item in user_lookup.json()["users"] if item["username"] == username), None)
    assert created_user is not None
    try:
        response = client.put(
            f"/api/user/from_template/{created_user['id']}",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"user_template_id": template["id"]},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["data_limit"] == template["data_limit"]
        assert response.json()["status"] == template["status"]
    finally:
        delete_user(access_token, username)
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_role_requiring_template_cannot_manually_modify_user(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]])
    role = _create_template_required_user_role(access_token, template_ids=[template["id"]])
    admin = create_admin(access_token, role_id=role["id"])
    admin_token = _login(admin["username"], admin["password"])
    user = create_user(access_token, group_ids=[groups[0]["id"]], payload={"username": unique_name("tmpl_req_mod")})

    try:
        manual_response = client.put(
            f"/api/user/{user['id']}",
            headers=auth_headers(admin_token),
            json={"data_limit": 2 * 1024 * 1024},
        )
        assert manual_response.status_code == status.HTTP_403_FORBIDDEN
        assert manual_response.json()["detail"] == "Manual user create/modify is not allowed for your role"

        template_response = client.put(
            f"/api/user/from_template/{user['id']}",
            headers=auth_headers(admin_token),
            json={"user_template_id": template["id"]},
        )
        assert template_response.status_code == status.HTTP_200_OK
        assert template_response.json()["data_limit"] == template["data_limit"]
        assert template_response.json()["status"] == template["status"]
    finally:
        delete_user(access_token, user["username"])
        delete_admin(access_token, admin["username"])
        _delete_role(access_token, role["id"])
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_template_required_admin_can_toggle_user_disabled_status(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]])
    role = _create_template_required_user_role(access_token, template_ids=[template["id"]])
    admin = create_admin(access_token, role_id=role["id"])
    admin_token = _login(admin["username"], admin["password"])
    username = unique_name("tmpl_req_toggle")
    user_created = False

    try:
        create_response = client.post(
            "/api/user/from_template",
            headers=auth_headers(admin_token),
            json={"username": username, "user_template_id": template["id"]},
        )
        assert create_response.status_code == status.HTTP_201_CREATED
        user_created = True

        manual_response = client.put(
            f"/api/user/{create_response.json()['id']}",
            headers=auth_headers(admin_token),
            json={"data_limit": 2 * 1024 * 1024},
        )
        assert manual_response.status_code == status.HTTP_403_FORBIDDEN

        disable_response = client.put(
            f"/api/user/by-id/{create_response.json()['id']}/disabled",
            headers=auth_headers(admin_token),
            json={"disabled": True},
        )
        assert disable_response.status_code == status.HTTP_200_OK
        assert disable_response.json()["status"] == "disabled"

        enable_response = client.put(
            f"/api/user/by-id/{create_response.json()['id']}/disabled",
            headers=auth_headers(admin_token),
            json={"disabled": False},
        )
        assert enable_response.status_code == status.HTTP_200_OK
        assert enable_response.json()["status"] == "active"
    finally:
        if user_created:
            delete_user(access_token, username)
        delete_admin(access_token, admin["username"])
        _delete_role(access_token, role["id"])
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_enable_disabled_user_resolves_expired_limited_on_hold_and_active_status(access_token):
    core, groups = setup_groups(access_token, 1)
    expired_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("toggle_expired"),
            "expire": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
        },
    )
    limited_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("toggle_limited"), "data_limit": 100},
    )
    on_hold_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("toggle_on_hold"), "status": "on_hold", "on_hold_expire_duration": 3600},
    )
    active_user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("toggle_active")},
    )
    users = [expired_user, limited_user, on_hold_user, active_user]

    async def _seed_limited_usage():
        async with TestSession() as session:
            await session.execute(update(User).where(User.id == limited_user["id"]).values(used_traffic=100))
            await session.commit()

    try:
        asyncio.run(_seed_limited_usage())

        expected_statuses = {
            expired_user["id"]: "expired",
            limited_user["id"]: "limited",
            on_hold_user["id"]: "on_hold",
            active_user["id"]: "active",
        }

        for user in users:
            disable_response = client.put(
                f"/api/user/by-id/{user['id']}/disabled",
                headers=auth_headers(access_token),
                json={"disabled": True},
            )
            assert disable_response.status_code == status.HTTP_200_OK
            assert disable_response.json()["status"] == "disabled"

            enable_response = client.put(
                f"/api/user/by-id/{user['id']}/disabled",
                headers=auth_headers(access_token),
                json={"disabled": False},
            )
            assert enable_response.status_code == status.HTTP_200_OK
            assert enable_response.json()["status"] == expected_statuses[user["id"]]
    finally:
        for user in users:
            delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_generic_disable_enable_on_hold_user_preserves_hold_state(access_token):
    core, groups = setup_groups(access_token, 1)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={
            "username": unique_name("modify_toggle_on_hold"),
            "status": "on_hold",
            "on_hold_expire_duration": 3600,
        },
    )

    try:
        disable_response = client.put(
            f"/api/user/by-id/{user['id']}",
            headers=auth_headers(access_token),
            json={"status": "disabled"},
        )
        assert disable_response.status_code == status.HTTP_200_OK
        assert disable_response.json()["status"] == "disabled"

        enable_response = client.put(
            f"/api/user/by-id/{user['id']}",
            headers=auth_headers(access_token),
            json={"status": "active"},
        )
        assert enable_response.status_code == status.HTTP_200_OK
        assert enable_response.json()["status"] == "on_hold"
        assert enable_response.json()["on_hold_expire_duration"] == 3600

        async def _get_db_status():
            async with TestSession() as session:
                db_user = (await session.execute(select(User).where(User.id == user["id"]))).scalar_one()
                return db_user.status, db_user.on_hold_expire_duration, db_user.expire

        db_status, on_hold_expire_duration, expire = asyncio.run(_get_db_status())
        assert db_status == UserStatus.on_hold
        assert on_hold_expire_duration == 3600
        assert expire is None
    finally:
        delete_user(access_token, user["username"])
        cleanup_groups(access_token, core, groups)


def test_modify_user_with_template_does_not_reset_usage_when_hwid_limit_is_invalid(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]], hwid_limit=2, reset_usages=True)
    user = create_user(
        access_token,
        group_ids=[groups[0]["id"]],
        payload={"username": unique_name("test_user_template_hwid_limit"), "hwid_limit": 3},
    )

    async def _seed_user_state():
        async with TestSession() as session:
            db_user = (await session.execute(select(User).where(User.id == user["id"]))).scalar_one()
            db_user.used_traffic = 1234
            await register_user_hwid(session, user["id"], "device-1")
            await register_user_hwid(session, user["id"], "device-2")
            await register_user_hwid(session, user["id"], "device-3")
            await session.refresh(db_user)
            return db_user.used_traffic

    try:
        assert asyncio.run(_seed_user_state()) == 1234

        response = client.put(
            f"/api/user/from_template/{user['id']}",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"user_template_id": template["id"]},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Cannot lower HWID limit below current device count" in response.json()["detail"]

        async def _get_user_state():
            async with TestSession() as session:
                db_user = (await session.execute(select(User).where(User.id == user["id"]))).scalar_one()
                return db_user.used_traffic, db_user.hwid_limit

        used_traffic, hwid_limit = asyncio.run(_get_user_state())
        assert used_traffic == 1234
        assert hwid_limit == 3
    finally:
        delete_user(access_token, user["username"])
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_bulk_create_users_from_template_sequence(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]])
    base_username = unique_name("bulk_template_seq")
    count = 2
    start_number = 3
    expected_usernames: list[str] = []

    try:
        response = client.post(
            "/api/users/bulk/from_template",
            headers={"Authorization": f"Bearer {access_token}"},
            json={
                "user_template_id": template["id"],
                "strategy": "sequence",
                "username": base_username,
                "count": count,
                "start_number": start_number,
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["created"] == count
        assert len(response.json()["subscription_urls"]) == count
        for subscription_url in response.json()["subscription_urls"]:
            assert client.get(subscription_url).status_code == status.HTTP_200_OK

        expected_usernames = [f"{base_username}{start_number + idx}" for idx in range(count)]

        for username in expected_usernames:
            list_response = client.get(
                "/api/users",
                headers={"Authorization": f"Bearer {access_token}"},
                params={"username": username},
            )
            assert list_response.status_code == status.HTTP_200_OK
            created_user = next((item for item in list_response.json()["users"] if item["username"] == username), None)
            assert created_user is not None
            user_response = client.get(
                f"/api/user/{created_user['id']}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            assert user_response.status_code == status.HTTP_200_OK
            assert user_response.json()["data_limit"] == template["data_limit"]
            assert user_response.json()["status"] == template["status"]
    finally:
        for username in expected_usernames:
            delete_user(access_token, username)
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def _create_wireguard_core_and_group(access_token: str, address: str) -> tuple[dict, dict]:
    interface_private_key, _ = generate_wireguard_keypair()
    interface_name = unique_name("wg_bulk_template")
    core = create_core(
        access_token,
        name=unique_name("wg_bulk_template_core"),
        config={
            "interface_name": interface_name,
            "private_key": interface_private_key,
            "listen_port": 51820,
            "address": [address],
        },
        type="wg",
        fallbacks=[],
    )
    group = create_group(access_token, name=unique_name("wg_bulk_template_group"), inbound_tags=[interface_name])
    return core, group


def test_bulk_create_wireguard_users_checks_keys_and_access_once_per_batch(access_token):
    core, group = _create_wireguard_core_and_group(access_token, "10.187.0.1/24")
    template = create_user_template(access_token, group_ids=[group["id"]])
    base_username = unique_name("bulk_wg_queries")
    count = 8
    statements: list[tuple[str, str]] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, str(parameters)))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        response = client.post(
            "/api/users/bulk/from_template",
            headers=auth_headers(access_token),
            json={
                "user_template_id": template["id"],
                "strategy": "sequence",
                "username": base_username,
                "count": count,
                "start_number": 1,
            },
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    usernames = [f"{base_username}{idx}" for idx in range(1, count + 1)]
    try:
        assert response.status_code == status.HTTP_201_CREATED
        key_lookups = [s for s, params in statements if "FROM users" in s and "public_key" in s + params]
        core_reads = [s for s, _ in statements if "FROM core_configs" in s]
        # one batched lookup before the insert and one in the allocator, not one per user
        assert 1 <= len(key_lookups) <= 2
        assert 1 <= len(core_reads) < count

        peer_ips, public_keys = [], []
        for username in usernames:
            wireguard = client.get(f"/api/user/by-username/{username}", headers=auth_headers(access_token)).json()[
                "proxy_settings"
            ]["wireguard"]
            assert wireguard["public_key"] == get_wireguard_public_key(wireguard["private_key"])
            peer_ips.extend(wireguard["peer_ips"])
            public_keys.append(wireguard["public_key"])
        assert sorted(peer_ips) == sorted(f"10.187.0.{host}/32" for host in range(2, count + 2))
        assert len(set(public_keys)) == count
    finally:
        for username in usernames:
            delete_user(access_token, username)
        delete_user_template(access_token, template["id"])
        delete_group(access_token, group["id"])
        delete_core(access_token, core["id"])


def test_batch_wireguard_key_check_rejects_only_keys_already_stored(access_token):
    from app.utils.wireguard import ensure_unique_wireguard_public_keys

    core, group = _create_wireguard_core_and_group(access_token, "10.188.0.1/24")
    user = create_user(access_token, payload={"username": unique_name("wg_key_owner"), "group_ids": [group["id"]]})
    try:
        stored_key = client.get(f"/api/user/by-username/{user['username']}", headers=auth_headers(access_token)).json()[
            "proxy_settings"
        ]["wireguard"]["public_key"]
        assert stored_key
        _, fresh_key = generate_wireguard_keypair()

        def settings(public_key):
            return ProxyTable(wireguard={"public_key": public_key})

        async def check(*keys):
            async with TestSession() as db:
                await ensure_unique_wireguard_public_keys(db, [settings(key) for key in keys])

        asyncio.run(check(fresh_key, None))
        asyncio.run(check())
        with pytest.raises(ValueError, match="wireguard public_key is already assigned to another user"):
            asyncio.run(check(fresh_key, stored_key))
    finally:
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        delete_core(access_token, core["id"])


def test_bulk_create_users_from_template_sequence_with_template_affixes(access_token):
    core, groups = setup_groups(access_token, 1)
    prefix = "pre_"
    suffix = "_suf"
    template = create_user_template(
        access_token,
        group_ids=[groups[0]["id"]],
        username_prefix=prefix,
        username_suffix=suffix,
    )
    base_username = unique_name("bulk_template_affix_seq")
    count = 2
    start_number = 7
    expected_usernames: list[str] = []

    try:
        response = client.post(
            "/api/users/bulk/from_template",
            headers={"Authorization": f"Bearer {access_token}"},
            json={
                "user_template_id": template["id"],
                "strategy": "sequence",
                "username": base_username,
                "count": count,
                "start_number": start_number,
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["created"] == count
        assert len(response.json()["subscription_urls"]) == count
        for subscription_url in response.json()["subscription_urls"]:
            assert client.get(subscription_url).status_code == status.HTTP_200_OK

        expected_usernames = [f"{prefix}{base_username}{suffix}{start_number + idx}" for idx in range(count)]

        for username in expected_usernames:
            list_response = client.get(
                "/api/users",
                headers={"Authorization": f"Bearer {access_token}"},
                params={"username": username},
            )
            assert list_response.status_code == status.HTTP_200_OK
            created_user = next((item for item in list_response.json()["users"] if item["username"] == username), None)
            assert created_user is not None
            user_response = client.get(
                f"/api/user/{created_user['id']}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            assert user_response.status_code == status.HTTP_200_OK
            assert user_response.json()["data_limit"] == template["data_limit"]
            assert user_response.json()["status"] == template["status"]
    finally:
        for username in expected_usernames:
            delete_user(access_token, username)
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_bulk_create_users_from_template_random(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]])
    count = 2
    created_usernames: list[str] = []

    try:
        response = client.post(
            "/api/users/bulk/from_template",
            headers={"Authorization": f"Bearer {access_token}"},
            json={
                "user_template_id": template["id"],
                "count": count,
                "strategy": "random",
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["created"] == count
        assert len(response.json()["subscription_urls"]) == count
        for subscription_url in response.json()["subscription_urls"]:
            assert client.get(subscription_url).status_code == status.HTTP_200_OK

        users_response = client.get(
            "/api/users",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"group": groups[0]["id"]},
        )
        assert users_response.status_code == status.HTTP_200_OK
        users = users_response.json()["users"]
        created_usernames = [user["username"] for user in users]
        assert len(created_usernames) == count
        for user in users:
            assert user["data_limit"] == template["data_limit"]
            assert user["status"] == template["status"]
    finally:
        for username in created_usernames:
            delete_user(access_token, username)
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_bulk_create_users_from_template_random_with_username_rejected(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]])

    try:
        response = client.post(
            "/api/users/bulk/from_template",
            headers={"Authorization": f"Bearer {access_token}"},
            json={
                "user_template_id": template["id"],
                "count": 1,
                "strategy": "random",
                "username": "should_fail",
            },
        )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert "username must be null when strategy is 'random'" in response.text
    finally:
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_bulk_apply_template_to_users(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]])

    user1 = create_user(access_token, username=unique_name("bulk_apply_tmpl_u1"))
    user2 = create_user(access_token, username=unique_name("bulk_apply_tmpl_u2"))

    try:
        response = client.post(
            "/api/users/bulk/apply_template",
            headers={"Authorization": f"Bearer {access_token}"},
            json={
                "ids": [user1["id"], user2["id"]],
                "user_template_id": template["id"],
            },
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 2

        for user_id in (user1["id"], user2["id"]):
            user_response = client.get(
                f"/api/user/{user_id}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            assert user_response.status_code == status.HTTP_200_OK
            assert user_response.json()["data_limit"] == template["data_limit"]
            assert user_response.json()["status"] == template["status"]
    finally:
        delete_user(access_token, user1["username"])
        delete_user(access_token, user2["username"])
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


def test_bulk_apply_template_resets_usage_of_every_user(access_token):
    core, groups = setup_groups(access_token, 1)
    template = create_user_template(access_token, group_ids=[groups[0]["id"]], reset_usages=True)
    users = [create_user(access_token, username=unique_name(f"bulk_apply_reset_u{index}")) for index in range(2)]
    user_ids = [user["id"] for user in users]

    async def _seed_usage():
        async with TestSession() as session:
            await session.execute(
                update(User)
                .where(User.id.in_(user_ids))
                .values(used_traffic=2 * 1024 * 1024, status=UserStatus.limited)
            )
            await session.commit()

    async def _last_log_id():
        async with TestSession() as session:
            return (await session.execute(select(func.coalesce(func.max(UserUsageResetLogs.id), 0)))).scalar_one()

    async def _reset_logs(after_id: int):
        # SQLite reuses user ids and keeps reset logs of deleted users, so only look at logs this request wrote
        async with TestSession() as session:
            rows = await session.execute(
                select(UserUsageResetLogs.user_id, UserUsageResetLogs.used_traffic_at_reset).where(
                    UserUsageResetLogs.user_id.in_(user_ids), UserUsageResetLogs.id > after_id
                )
            )
            return sorted(rows.all())

    try:
        asyncio.run(_seed_usage())
        last_log_id = asyncio.run(_last_log_id())
        response = client.post(
            "/api/users/bulk/apply_template",
            headers=auth_headers(access_token),
            json={"ids": user_ids, "user_template_id": template["id"]},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 2

        assert asyncio.run(_reset_logs(last_log_id)) == [(user_id, 2 * 1024 * 1024) for user_id in sorted(user_ids)]
        for user in users:
            user_response = client.get(f"/api/user/by-id/{user['id']}", headers=auth_headers(access_token))
            assert user_response.status_code == status.HTTP_200_OK
            body = user_response.json()
            assert (body["used_traffic"], body["status"]) == (0, "active")
    finally:
        for user in users:
            delete_user(access_token, user["username"])
        delete_user_template(access_token, template["id"])
        cleanup_groups(access_token, core, groups)


# Tests for /api/users/simple endpoint


def test_get_users_simple_basic(access_token):
    """Test that users/simple returns correct minimal data structure."""
    core, groups = setup_groups(access_token, 1)
    created_usernames = []
    try:
        # Create 3 users
        for i in range(3):
            user = create_user(access_token, username=unique_name(f"user_{i}"))
            created_usernames.append(user["username"])

        # Execute
        response = client.get(
            "/api/users/simple",
            headers={"Authorization": f"Bearer {access_token}"},
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "users" in data
        assert "total" in data

        # Check that each user has only id and username
        for user in data["users"]:
            assert set(user.keys()) == {"id", "username"}

        # Check all created usernames are present
        response_usernames = [u["username"] for u in data["users"]]
        for username in created_usernames:
            assert username in response_usernames
    finally:
        for username in created_usernames:
            delete_user(access_token, username)
        cleanup_groups(access_token, core, groups)


def test_get_users_simple_search(access_token):
    """Test case-insensitive search by username."""
    core, groups = setup_groups(access_token, 1)
    created_usernames = []
    try:
        # Create 3 users with specific names
        user1 = create_user(access_token, username="test_search_alice")
        user2 = create_user(access_token, username="test_search_bob")
        user3 = create_user(access_token, username="test_search_CHARLIE")
        created_usernames = [user1["username"], user2["username"], user3["username"]]

        # Execute search for "alice"
        response = client.get(
            "/api/users/simple",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"search": "alice"},
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["users"]) >= 1
        assert any(u["username"] == "test_search_alice" for u in data["users"])
    finally:
        for username in created_usernames:
            delete_user(access_token, username)
        cleanup_groups(access_token, core, groups)


def test_get_users_simple_sort_ascending(access_token):
    """Test ascending sort by username."""
    core, groups = setup_groups(access_token, 1)
    created_usernames = []
    try:
        # Create 3 users with specific names for ordering
        user1 = create_user(access_token, username="user_c_sort")
        user2 = create_user(access_token, username="user_a_sort")
        user3 = create_user(access_token, username="user_b_sort")
        created_usernames = [user1["username"], user2["username"], user3["username"]]

        # Execute with ascending sort
        response = client.get(
            "/api/users/simple",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"sort": "username"},
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        # Find our created users in the response
        our_users = [u for u in data["users"] if u["username"] in created_usernames]
        our_usernames = [u["username"] for u in our_users]
        assert our_usernames == sorted(created_usernames)
    finally:
        for username in created_usernames:
            delete_user(access_token, username)
        cleanup_groups(access_token, core, groups)


def test_get_users_simple_sort_descending(access_token):
    """Test descending sort by username."""
    core, groups = setup_groups(access_token, 1)
    created_usernames = []
    try:
        # Create 3 users with specific names for ordering
        user1 = create_user(access_token, username="user_a_desc")
        user2 = create_user(access_token, username="user_b_desc")
        user3 = create_user(access_token, username="user_c_desc")
        created_usernames = [user1["username"], user2["username"], user3["username"]]

        # Execute with descending sort
        response = client.get(
            "/api/users/simple",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"sort": "-username"},
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        # Find our created users in the response
        our_users = [u for u in data["users"] if u["username"] in created_usernames]
        our_usernames = [u["username"] for u in our_users]
        assert our_usernames == sorted(created_usernames, reverse=True)
    finally:
        for username in created_usernames:
            delete_user(access_token, username)
        cleanup_groups(access_token, core, groups)


def test_get_users_simple_pagination(access_token):
    """Test pagination with offset and limit."""
    core, groups = setup_groups(access_token, 1)
    created_usernames = []
    try:
        # Create 5 users
        for i in range(5):
            user = create_user(access_token, username=unique_name(f"user_pag_{i}"))
            created_usernames.append(user["username"])

        # Execute first request
        response1 = client.get(
            "/api/users/simple",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"offset": 0, "limit": 2},
        )

        # Execute second request
        response2 = client.get(
            "/api/users/simple",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"offset": 2, "limit": 2},
        )

        # Assert
        assert response1.status_code == status.HTTP_200_OK
        assert response2.status_code == status.HTTP_200_OK
        data1 = response1.json()
        data2 = response2.json()

        assert len(data1["users"]) == 2
        assert len(data2["users"]) == 2

        # Check no overlap
        usernames1 = {u["username"] for u in data1["users"]}
        usernames2 = {u["username"] for u in data2["users"]}
        assert len(usernames1 & usernames2) == 0
    finally:
        for username in created_usernames:
            delete_user(access_token, username)
        cleanup_groups(access_token, core, groups)


def test_get_users_simple_skip_pagination(access_token):
    """Test all=true parameter returns all records."""
    core, groups = setup_groups(access_token, 1)
    created_usernames = []
    try:
        # Create 10 users
        for i in range(10):
            user = create_user(access_token, username=unique_name(f"user_all_{i}"))
            created_usernames.append(user["username"])

        # Execute with all=true
        response = client.get(
            "/api/users/simple",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"all": "true"},
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "users" in data
        assert "total" in data
        assert data["total"] >= 10
    finally:
        for username in created_usernames:
            delete_user(access_token, username)
        cleanup_groups(access_token, core, groups)


def test_get_users_simple_empty_search(access_token):
    """Test search with no matching results."""
    core, groups = setup_groups(access_token, 1)
    created_usernames = []
    try:
        # Create 2 users
        user1 = create_user(access_token, username="known_user_1")
        user2 = create_user(access_token, username="known_user_2")
        created_usernames = [user1["username"], user2["username"]]

        # Execute search for non-existent user
        response = client.get(
            "/api/users/simple",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"search": "nonexistent_xyz_12345"},
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["total"] == 0
        assert len(data["users"]) == 0
    finally:
        for username in created_usernames:
            delete_user(access_token, username)
        cleanup_groups(access_token, core, groups)


def test_get_users_simple_invalid_sort(access_token):
    """Test error handling for invalid sort parameter."""
    # Execute with invalid sort
    response = client.get(
        "/api/users/simple",
        headers={"Authorization": f"Bearer {access_token}"},
        params={"sort": "invalid_field_xyz"},
    )

    # Assert
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_get_users_simple_search_and_sort(access_token):
    """Test combining search and sort parameters."""
    _core, _groups = setup_groups(access_token, 1)
    created_usernames = []
    try:
        # Create 4 users
        user1 = create_user(access_token, username="apple_user_combo")
        user2 = create_user(access_token, username="banana_user_combo")
        user3 = create_user(access_token, username="cherry_user_combo")
        user4 = create_user(access_token, username="other_name_combo")
        created_usernames = [
            user1["username"],
            user2["username"],
            user3["username"],
            user4["username"],
        ]

        # Execute with search and sort
        response = client.get(
            "/api/users/simple",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"search": "_user_combo", "sort": "-username"},
        )

        # Assert
        assert response.status_code == status.HTTP_200_OK
        data = response.json()

        # Should return 3 users (those with _user_combo)
        matching_users = [u for u in data["users"] if "_user_combo" in u["username"]]
        assert len(matching_users) >= 3

        # Check they're sorted descending
        matching_usernames = [u["username"] for u in matching_users]
        assert matching_usernames == sorted(matching_usernames, reverse=True)
    finally:
        for username in created_usernames:
            delete_user(access_token, username)


def _wg_config(interface_name: str, address: list[str], *, listen_port: int = 51820) -> dict:
    private_key, _ = generate_wireguard_keypair()
    return {
        "interface_name": interface_name,
        "private_key": private_key,
        "listen_port": listen_port,
        "address": address,
    }


def _wg_core_payload(interface_name: str, address: list[str], *, listen_port: int = 51820) -> dict:
    """Raw API payload shape, for client.post/put calls that assert failures."""
    return {
        "name": unique_name("wg_core"),
        "type": "wg",
        "exclude_inbound_tags": [],
        "fallbacks_inbound_tags": [],
        "config": _wg_config(interface_name, address, listen_port=listen_port),
    }


def _create_wg_core(access_token, interface_name: str, address: list[str], *, listen_port: int = 51820) -> dict:
    return create_core(
        access_token,
        name=unique_name("wg_core"),
        config=_wg_config(interface_name, address, listen_port=listen_port),
        type="wg",
        fallbacks=[],
    )


def _wg_host(access_token, interface_name: str, endpoint: str, port: int = 51820) -> int:
    response = client.post(
        "/api/host",
        headers=auth_headers(access_token),
        json={
            "remark": "WG {USERNAME}",
            "address": [endpoint],
            "port": port,
            "inbound_tag": interface_name,
            "priority": 1,
        },
    )
    assert response.status_code == status.HTTP_201_CREATED
    return response.json()["id"]


def _subnet_usage(access_token, subnet: str) -> dict:
    response = client.get("/api/wireguard/subnets", headers=auth_headers(access_token))
    assert response.status_code == status.HTTP_200_OK
    return next(row for row in response.json() if row["subnet"] == subnet)


def test_wireguard_pool_allocation_ignores_manual_input(access_token):
    """Peer IPs come from the per-subnet pool: manual input is ignored, the server IP
    is reserved, users get distinct sequential IPs, and freed IPs are visible and reused."""
    interface_name = unique_name("wg_pool")
    core = _create_wg_core(access_token, interface_name, ["10.88.0.1/24"])
    host_id = _wg_host(access_token, interface_name, "198.51.100.30")
    group = create_group(access_token, name=unique_name("wg_pool_group"), inbound_tags=[interface_name])

    user1 = user2 = user3 = None
    try:
        # manual peer_ips (even outside the pool) are ignored; .1 is the server, so .2 is first
        user1 = create_user(
            access_token,
            group_ids=[group["id"]],
            payload={
                "username": unique_name("wg_manual_user"),
                "proxy_settings": {"wireguard": {"peer_ips": ["172.16.0.50/32"]}},
            },
        )
        assert user1["proxy_settings"]["wireguard"]["peer_ips"] == ["10.88.0.2/32"]

        links_response = client.get(f"{user1['subscription_url']}/links")
        assert links_response.status_code == status.HTTP_200_OK
        link = links_response.text.strip()
        assert link.startswith("wireguard://")
        assert parse_qs(urlsplit(link).query)["address"] == ["10.88.0.2/32"]

        user2 = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_pool_user2")})
        assert user2["proxy_settings"]["wireguard"]["peer_ips"] == ["10.88.0.3/32"]

        usage = _subnet_usage(access_token, "10.88.0.0/24")
        assert usage["interface_tags"] == [interface_name]
        assert usage["capacity"] == 253  # 254 hosts minus the server IP
        assert usage["used"] == 2
        assert usage["free"] == 251
        assert "10.88.0.2" not in usage["free_ips"]

        # deleting a user frees its IP immediately...
        delete_user(access_token, user1["username"])
        user1 = None
        usage = _subnet_usage(access_token, "10.88.0.0/24")
        assert usage["used"] == 1
        assert "10.88.0.2" in usage["free_ips"]

        # ...and the freed IP is handed out again
        user3 = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_pool_user3")})
        assert user3["proxy_settings"]["wireguard"]["peer_ips"] == ["10.88.0.2/32"]
    finally:
        for user in (user1, user2, user3):
            if user:
                delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        client.delete(f"/api/host/{host_id}", headers=auth_headers(access_token))
        delete_core(access_token, core["id"])


def test_wireguard_core_subnet_validation(access_token):
    """WG cores need at least one client subnet; overlapping CIDRs are rejected,
    while identical CIDRs may be shared across cores."""
    no_addr = _wg_core_payload(unique_name("wg_no_addr"), [])
    response = client.post("/api/core", headers=auth_headers(access_token), json=no_addr)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "IPv4 or IPv6" in response.json()["detail"]

    # outside the old global pool is fine now
    outside = _create_wg_core(access_token, unique_name("wg_outside"), ["192.168.5.1/24"])

    core = _create_wg_core(access_token, unique_name("wg_base"), ["10.77.0.1/24"])
    try:
        nested = _wg_core_payload(unique_name("wg_nested"), ["10.77.0.129/25"])
        response = client.post("/api/core", headers=auth_headers(access_token), json=nested)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "overlaps" in response.json()["detail"]

        # same base with another prefix also overlaps and is rejected
        sibling = _wg_core_payload(unique_name("wg_sibling"), ["10.77.0.5/23"])
        response = client.post("/api/core", headers=auth_headers(access_token), json=sibling)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "overlaps" in response.json()["detail"]

        # identical CIDR is allowed (shared namespace)
        twin = _create_wg_core(access_token, unique_name("wg_twin"), ["10.77.0.5/24"], listen_port=51822)
        delete_core(access_token, twin["id"])
    finally:
        delete_core(access_token, core["id"])
        delete_core(access_token, outside["id"])


def test_wireguard_shared_subnet_cores_share_allocation(access_token):
    """Cores with the identical subnet CIDR share one allocation: same IP on both interfaces."""
    first_interface = unique_name("wg_share_a")
    second_interface = unique_name("wg_share_b")
    first_core = _create_wg_core(access_token, first_interface, ["10.55.0.1/24"])
    second_core = _create_wg_core(access_token, second_interface, ["10.55.0.5/24"], listen_port=51821)
    first_host = _wg_host(access_token, first_interface, "198.51.100.31")
    second_host = _wg_host(access_token, second_interface, "198.51.100.32", port=51821)
    group = create_group(
        access_token, name=unique_name("wg_share_group"), inbound_tags=[first_interface, second_interface]
    )
    user = None
    try:
        user = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_share_user")})
        # one namespace, one IP; .1 and .5 are both servers and reserved
        assert user["proxy_settings"]["wireguard"]["peer_ips"] == ["10.55.0.2/32"]

        links_response = client.get(f"{user['subscription_url']}/links")
        assert links_response.status_code == status.HTTP_200_OK
        addresses = [
            parse_qs(urlsplit(line).query)["address"]
            for line in links_response.text.splitlines()
            if line.startswith("wireguard://")
        ]
        assert addresses == [["10.55.0.2/32"], ["10.55.0.2/32"]]
    finally:
        if user:
            delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        client.delete(f"/api/host/{first_host}", headers=auth_headers(access_token))
        client.delete(f"/api/host/{second_host}", headers=auth_headers(access_token))
        delete_core(access_token, first_core["id"])
        delete_core(access_token, second_core["id"])


def test_wireguard_subnet_resize_and_release(access_token):
    """Growing a subnet keeps every IP; shrinking reallocates only what no longer fits;
    losing group access releases the IP back to the pool."""
    interface_name = unique_name("wg_resize")
    core = _create_wg_core(access_token, interface_name, ["10.99.0.1/25"])
    host_id = _wg_host(access_token, interface_name, "198.51.100.33")
    group = create_group(access_token, name=unique_name("wg_resize_group"), inbound_tags=[interface_name])

    def modify_core_address(address: str):
        core_payload = _wg_core_payload(interface_name, [address])
        core_payload["name"] = core["name"]
        core_payload["config"]["private_key"] = core["config"]["private_key"]
        response = client.put(
            f"/api/core/{core['id']}?restart_nodes=false", headers=auth_headers(access_token), json=core_payload
        )
        assert response.status_code == status.HTTP_200_OK, response.text

    def get_peer_ips(user_id: int) -> list[str]:
        response = client.get(f"/api/user/{user_id}", headers=auth_headers(access_token))
        assert response.status_code == status.HTTP_200_OK
        return response.json()["proxy_settings"]["wireguard"]["peer_ips"]

    user1 = user2 = None
    try:
        user1 = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_rs_user1")})
        user2 = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_rs_user2")})
        assert get_peer_ips(user1["id"]) == ["10.99.0.2/32"]
        assert get_peer_ips(user2["id"]) == ["10.99.0.3/32"]

        # grow /25 -> /24: nothing moves
        modify_core_address("10.99.0.1/24")
        assert get_peer_ips(user1["id"]) == ["10.99.0.2/32"]
        assert get_peer_ips(user2["id"]) == ["10.99.0.3/32"]

        # shrink to /30: only offset 2 remains usable; user2 no longer fits
        modify_core_address("10.99.0.1/30")
        assert get_peer_ips(user1["id"]) == ["10.99.0.2/32"]
        assert get_peer_ips(user2["id"]) == []  # subnet exhausted for user2

        # grow back: user2 gets an address again
        modify_core_address("10.99.0.1/24")
        assert get_peer_ips(user1["id"]) == ["10.99.0.2/32"]
        assert get_peer_ips(user2["id"]) == ["10.99.0.3/32"]

        # losing WG access releases the IP...
        other_core = create_core(access_token)
        other_groups = [
            create_group(access_token, name=unique_name("wg_rs_other"), inbound_tags=["VLESS WebSocket TEST"])
        ]
        try:
            response = client.put(
                f"/api/user/{user2['id']}",
                headers=auth_headers(access_token),
                json={"group_ids": [other_groups[0]["id"]]},
            )
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["proxy_settings"]["wireguard"]["peer_ips"] == []
            usage = _subnet_usage(access_token, "10.99.0.0/24")
            assert "10.99.0.3" in usage["free_ips"]

            # ...and coming back reuses the freed address
            response = client.put(
                f"/api/user/{user2['id']}",
                headers=auth_headers(access_token),
                json={"group_ids": [group["id"]]},
            )
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["proxy_settings"]["wireguard"]["peer_ips"] == ["10.99.0.3/32"]
        finally:
            for other_group in other_groups:
                delete_group(access_token, other_group["id"])
            delete_core(access_token, other_core["id"])
    finally:
        for user in (user1, user2):
            if user:
                delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        client.delete(f"/api/host/{host_id}", headers=auth_headers(access_token))
        delete_core(access_token, core["id"])


def test_wireguard_subnet_exhaustion_returns_400(access_token):
    """A full subnet turns user creation into a 400, not a silent duplicate."""
    interface_name = unique_name("wg_tiny")
    core = _create_wg_core(access_token, interface_name, ["10.44.0.1/30"])
    group = create_group(access_token, name=unique_name("wg_tiny_group"), inbound_tags=[interface_name])
    user1 = None
    try:
        # /30: .0 network, .1 server, .3 broadcast -> only .2 is usable
        user1 = create_user(access_token, group_ids=[group["id"]], payload={"username": unique_name("wg_tiny_u1")})
        assert user1["proxy_settings"]["wireguard"]["peer_ips"] == ["10.44.0.2/32"]

        response = client.post(
            "/api/user",
            headers=auth_headers(access_token),
            json={"username": unique_name("wg_tiny_u2"), "group_ids": [group["id"]]},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "no free addresses" in response.json()["detail"]
    finally:
        if user1:
            delete_user(access_token, user1["username"])
        delete_group(access_token, group["id"])
        delete_core(access_token, core["id"])


@pytest.mark.parametrize("users_count", [3, 1], ids=["exhausted", "fits"])
@pytest.mark.parametrize("action", ["modify", "bulk_add", "bulk_enable"])
def test_group_edit_that_exhausts_wireguard_subnet_changes_nothing(access_token, monkeypatch, action, users_count):
    """A group edit that runs out of WireGuard addresses is rolled back; a fitting one is saved and synced."""
    xray_core = create_core(access_token)
    interface_name = unique_name("wg_tiny")
    wg_core = _create_wg_core(access_token, interface_name, ["10.46.0.1/30"])  # one usable peer address
    xray_tag = next(tag for tag in get_inbounds(access_token) if tag != interface_name)
    plain = create_group(access_token, name=unique_name("plain"), inbound_tags=[xray_tag])
    wg_group = create_group(access_token, name=unique_name("wg"), inbound_tags=[interface_name])
    if action == "bulk_enable":
        response = client.post(
            "/api/groups/bulk/disable", headers=auth_headers(access_token), json={"ids": [wg_group["id"]]}
        )
        assert response.status_code == status.HTTP_200_OK
    member_group_ids = [plain["id"], wg_group["id"]] if action == "bulk_enable" else [plain["id"]]
    users = [
        create_user(access_token, group_ids=member_group_ids, payload={"username": unique_name("gu")})
        for _ in range(users_count)
    ]
    sync_mock = AsyncMock()
    monkeypatch.setattr("app.operation.group.sync_users", sync_mock)
    try:
        if action == "modify":
            response = client.put(
                f"/api/group/{plain['id']}",
                headers=auth_headers(access_token),
                json={"name": plain["name"], "inbound_tags": [xray_tag, interface_name]},
            )
        elif action == "bulk_add":
            response = client.post(
                "/api/groups/bulk/add",
                headers=auth_headers(access_token),
                json={"group_ids": [wg_group["id"]], "users": [user["id"] for user in users]},
            )
        else:
            response = client.post(
                "/api/groups/bulk/enable", headers=auth_headers(access_token), json={"ids": [wg_group["id"]]}
            )

        stored_plain = client.get(f"/api/group/{plain['id']}", headers=auth_headers(access_token)).json()
        stored_wg = client.get(f"/api/group/{wg_group['id']}", headers=auth_headers(access_token)).json()
        stored_users = [
            client.get(f"/api/user/{user['id']}", headers=auth_headers(access_token)).json() for user in users
        ]
        if users_count > 1:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert "no free addresses" in response.json()["detail"]
            assert stored_plain["inbound_tags"] == [xray_tag]
            assert stored_wg["is_disabled"] is (action == "bulk_enable")
            assert all(sorted(user["group_ids"]) == sorted(member_group_ids) for user in stored_users)
            assert all(user["proxy_settings"]["wireguard"]["peer_ips"] == [] for user in stored_users)
            sync_mock.assert_not_awaited()
        else:
            assert response.status_code == status.HTTP_200_OK
            if action == "modify":
                assert sorted(stored_plain["inbound_tags"]) == sorted([xray_tag, interface_name])
            elif action == "bulk_add":
                assert wg_group["id"] in stored_users[0]["group_ids"]
            else:
                assert stored_wg["is_disabled"] is False
            assert stored_users[0]["proxy_settings"]["wireguard"]["peer_ips"] == ["10.46.0.2/32"]
            sync_mock.assert_awaited_once()
            assert [user.id for user in sync_mock.await_args.args[0]] == [users[0]["id"]]
    finally:
        for user in users:
            delete_user(access_token, user["username"])
        delete_group(access_token, wg_group["id"])
        delete_group(access_token, plain["id"])
        delete_core(access_token, wg_core["id"])
        delete_core(access_token, xray_core["id"])


# ---------------------------------------------------------------------------
# RBAC scope tests for user operation functions
# ---------------------------------------------------------------------------


def _login(username: str, password: str) -> str:
    """Log in and return the access token."""
    response = client.post(
        "/api/admin/token",
        data={"username": username, "password": password, "grant_type": "password"},
    )
    assert response.status_code == status.HTTP_200_OK
    return response.json()["access_token"]


def test_get_users_scope_own_filters_to_own_users(access_token):
    """Operator (scope=own) only sees their own users in GET /api/users."""
    operator = create_admin(access_token, role_id=3)
    try:
        op_token = _login(operator["username"], operator["password"])
        # Create a user owned by the operator
        own_user = create_user(op_token, payload={"username": unique_name("scope_own_user")})
        # Create a user owned by the owner (testadmin)
        other_user = create_user(access_token, payload={"username": unique_name("scope_other_user")})
        try:
            response = client.get("/api/users", headers=auth_headers(op_token))
            assert response.status_code == status.HTTP_200_OK
            usernames = [u["username"] for u in response.json()["users"]]
            assert own_user["username"] in usernames
            assert other_user["username"] not in usernames
        finally:
            delete_user(op_token, own_user["username"])
            delete_user(access_token, other_user["username"])
    finally:
        delete_admin(access_token, operator["username"])


def test_get_users_simple_scope_own_filters_to_own_users(access_token):
    """Operator (scope=own) only sees their own users in GET /api/users/simple."""
    operator = create_admin(access_token, role_id=3)
    try:
        op_token = _login(operator["username"], operator["password"])
        own_user = create_user(op_token, payload={"username": unique_name("simple_own_user")})
        other_user = create_user(access_token, payload={"username": unique_name("simple_other_user")})
        try:
            response = client.get("/api/users/simple", headers=auth_headers(op_token))
            assert response.status_code == status.HTTP_200_OK
            usernames = [u["username"] for u in response.json()["users"]]
            assert own_user["username"] in usernames
            assert other_user["username"] not in usernames
        finally:
            delete_user(op_token, own_user["username"])
            delete_user(access_token, other_user["username"])
    finally:
        delete_admin(access_token, operator["username"])


def test_get_users_count_metric_node_scope_stripped_for_operator(access_token):
    """Operator without nodes.stats cannot use node_id filter — it is silently stripped."""
    operator = create_admin(access_token, role_id=3)
    try:
        op_token = _login(operator["username"], operator["password"])
        # node_id=999 would fail validate_user_count_metric_scope if passed through,
        # but operator lacks nodes.stats so node_id is stripped → valid request
        response = client.get(
            "/api/users/counts/expired",
            headers=auth_headers(op_token),
            params={"period": "day", "node_id": "999"},
        )
        # Should succeed (node_id stripped) rather than 400
        assert response.status_code == status.HTTP_200_OK
    finally:
        delete_admin(access_token, operator["username"])


def test_get_users_sub_update_chart_other_admin_requires_admins_read(access_token):
    """An operator cannot view another admin's subscription chart — requires admins.read."""
    operator = create_admin(access_token, role_id=3)
    other_admin = create_admin(access_token, role_id=3)
    try:
        op_token = _login(operator["username"], operator["password"])
        response = client.get(
            "/api/users/sub_update/chart",
            headers=auth_headers(op_token),
            params={"admin_id": other_admin["id"]},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
    finally:
        delete_admin(access_token, operator["username"])
        delete_admin(access_token, other_admin["username"])


def test_get_users_sub_update_chart_administrator_can_view_other_admin(access_token):
    """Administrator (admins.read) can view another admin's subscription chart."""
    administrator = create_admin(access_token, role_id=2)
    other_admin = create_admin(access_token, role_id=3)
    try:
        admin_token = _login(administrator["username"], administrator["password"])
        response = client.get(
            "/api/users/sub_update/chart",
            headers=auth_headers(admin_token),
            params={"admin_id": other_admin["id"]},
        )
        assert response.status_code == status.HTTP_200_OK
    finally:
        delete_admin(access_token, administrator["username"])
        delete_admin(access_token, other_admin["username"])


def test_get_users_sub_update_chart_operator_can_view_own(access_token):
    """Operator can always view their own subscription chart."""
    operator = create_admin(access_token, role_id=3)
    try:
        op_token = _login(operator["username"], operator["password"])
        response = client.get(
            "/api/users/sub_update/chart",
            headers=auth_headers(op_token),
            params={"admin_id": operator["id"]},
        )
        assert response.status_code == status.HTTP_200_OK
    finally:
        delete_admin(access_token, operator["username"])


def test_get_users_returns_and_sorts_by_hwid_count(access_token):
    tag = unique_name("hwid_count")
    users = [create_user(access_token, username=f"{tag}_{name}") for name in ("a", "b", "c")]
    try:
        for user, devices in zip(users, (2, 0, 1)):
            set_user_hwids(user["id"], devices)

        for sort, expected in (("hwid_count", [0, 1, 2]), ("-hwid_count", [2, 1, 0])):
            response = client.get(
                "/api/users", headers=auth_headers(access_token), params={"search": tag, "sort": sort}
            )
            assert response.status_code == status.HTTP_200_OK, response.text
            body = response.json()
            # The count expression must not change the total
            assert body["total"] == 3
            assert [user["hwid_count"] for user in body["users"]] == expected
    finally:
        for user in users:
            # SQLite keeps a deleted user's devices and can hand its id to a later test's user
            set_user_hwids(user["id"], 0)
            delete_user(access_token, user["username"])
