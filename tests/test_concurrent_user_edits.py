"""An edit or a revoke works on the stored groups and proxy settings, not on the ones it loaded before another request."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio

from app.db.crud.group import get_groups_by_ids
from app.db.crud.user import get_user
from app.db.crud.wireguard import ensure_wireguard_subnet_pools
from app.db.models import CoreConfig, CoreType, Group, ProxyInbound, User, UserStatus
from app.models.proxy import ProxyTable
from app.models.settings import General, HWIDSettings
from app.models.user import BulkUsersApplyTemplate, BulkUsersSelection, ModifyUserByTemplate, UserModify
from app.operation import OperatorType, user as user_module
from app.operation.user import UserOperation
from tests.test_record_usages import session_factory  # noqa: F401

OWNER = SimpleNamespace(id=1, username="owner", is_owner=True, role=None)


@pytest_asyncio.fixture
async def groups(session_factory) -> dict[str, int]:  # noqa: F811
    """One group with a WireGuard inbound and two without."""
    suffix = uuid4().hex[:8]
    async with session_factory() as db:
        added = {
            name: Group(name=f"{name}_{suffix}", inbounds=[ProxyInbound(tag=f"{name}_{suffix}")])
            for name in ("wg", "a", "b")
        }
        config = {"interface_name": f"wg_{suffix}", "address": ["10.91.0.1/24"]}
        db.add_all([*added.values(), CoreConfig(name=f"core_{suffix}", config=config, type=CoreType.wg)])
        await db.flush()
        await ensure_wireguard_subnet_pools(db)
        await db.commit()
        return {name: group.id for name, group in added.items()}


@pytest.fixture
def operator():
    operation = UserOperation(OperatorType.SYSTEM)

    async def requested_groups(db, model, admin, **_):
        return await get_groups_by_ids(db, model.group_ids, load_users=False, load_inbounds=True)

    async def validate_user(user, **_):
        return SimpleNamespace(id=user.id, username=user.username, status=user.status, subscription_url="")

    with (
        patch.object(operation, "validate_all_groups", side_effect=requested_groups),
        patch.object(operation, "validate_user", side_effect=validate_user),
        patch.object(operation, "_enforce_manual_user_write_access", new_callable=AsyncMock),
        patch.object(operation, "_build_bulk_action_response"),
        patch.object(operation, "notification_snapshot"),
        patch.object(user_module, "notification", new=AsyncMock()),
        patch.object(user_module, "general_settings", new=AsyncMock(return_value=General())),
        patch.object(user_module, "hwid_settings", new=AsyncMock(return_value=HWIDSettings())),
        patch.object(user_module, "sync_users", new_callable=AsyncMock),
        patch.object(user_module, "sync_user", new_callable=AsyncMock) as synced,
    ):
        operation.synced = synced
        yield operation


async def _add_user(session_factory, operator, group_ids: list[int]) -> str:  # noqa: F811
    async with session_factory() as db:
        user = User(username=f"edit_{uuid4().hex[:12]}", proxy_settings=ProxyTable().dict(no_obj=True))
        user.status = UserStatus.active
        db.add(user)
        await db.commit()
        username = user.username
    await _edit(session_factory, operator, username, group_ids=group_ids)
    return username


async def _edit(session_factory, operator, username: str, **values) -> None:  # noqa: F811
    async with session_factory() as db:
        user = await get_user(db, username)
        await operator._modify_user(db, user, UserModify(**values), OWNER, skip_role_limits=True)


async def _revoke(session_factory, operator, username: str) -> dict:  # noqa: F811
    async with session_factory() as db:
        await operator._revoke_user_sub(db, await get_user(db, username), OWNER)
    return (await _stored(session_factory, username))[1]


async def _stored(session_factory, username: str) -> tuple[set[int], dict]:  # noqa: F811
    async with session_factory() as db:
        user = await get_user(db, username)
        return {group.id for group in user.groups}, user.proxy_settings


def _credentials(proxy_settings: dict) -> dict:
    stable = {name: dict(settings) for name, settings in proxy_settings.items()}
    stable["wireguard"].pop("peer_ips", None)
    return stable


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "other", "requested"),
    [
        (["a"], ["b"], ["wg"]),
        (["a"], ["a", "b"], ["b"]),
        (["a"], ["b"], ["a"]),
    ],
    ids=["all differ", "group added meanwhile", "same groups as loaded"],
)
async def test_group_edit_replaces_the_groups_of_another_edit(
    session_factory,  # noqa: F811
    operator,
    groups,
    before,
    other,
    requested,
):
    username = await _add_user(session_factory, operator, [groups[name] for name in before])
    async with session_factory() as db:
        user = await get_user(db, username)
        await _edit(session_factory, operator, username, group_ids=[groups[name] for name in other])
        operator.synced.reset_mock()
        modify = UserModify(group_ids=[groups[name] for name in requested])
        await operator._modify_user(db, user, modify, OWNER, skip_role_limits=True)

    stored_groups, _ = await _stored(session_factory, username)
    assert stored_groups == {groups[name] for name in requested}
    # The other edit has sent its groups to the nodes, so this one has to send too
    operator.synced.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("resend", [False, True], ids=["groups only", "with the loaded proxy settings"])
async def test_group_edit_keeps_the_credentials_of_a_revoke(session_factory, operator, groups, resend):  # noqa: F811
    username = await _add_user(session_factory, operator, [groups["a"]])
    async with session_factory() as db:
        user = await get_user(db, username)
        loaded = user.proxy_settings
        revoked = await _revoke(session_factory, operator, username)
        modify = UserModify(group_ids=[groups["b"]], **({"proxy_settings": loaded} if resend else {}))
        await operator._modify_user(db, user, modify, OWNER, skip_role_limits=True)

    stored_groups, stored = await _stored(session_factory, username)
    assert stored_groups == {groups["b"]}
    assert _credentials(stored) == _credentials(revoked)
    assert stored["vless"]["id"] != loaded["vless"]["id"]


@pytest.mark.asyncio
async def test_edit_of_one_protocol_keeps_the_rest_of_a_revoke(session_factory, operator, groups):  # noqa: F811
    username = await _add_user(session_factory, operator, [groups["a"]])
    requested = str(uuid4())
    async with session_factory() as db:
        user = await get_user(db, username)
        proxy_settings = {**user.proxy_settings, "vless": {**user.proxy_settings["vless"], "id": requested}}
        revoked = await _revoke(session_factory, operator, username)
        modify = UserModify(proxy_settings=proxy_settings)
        await operator._modify_user(db, user, modify, OWNER, skip_role_limits=True)

    _, stored = await _stored(session_factory, username)
    assert stored["vless"]["id"] == requested
    assert stored["vmess"] == revoked["vmess"]
    assert stored["trojan"] == revoked["trojan"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["groups", "credentials", "revoke", "bulk revoke"])
async def test_released_wireguard_address_is_not_taken_back(session_factory, operator, groups, action):  # noqa: F811
    username = await _add_user(session_factory, operator, [groups["wg"]])
    async with session_factory() as db:
        user = await get_user(db, username)
        address = user.proxy_settings["wireguard"]["peer_ips"]
        assert address
        # Another edit releases the address, and the next user gets it
        await _edit(session_factory, operator, username, group_ids=[groups["a"]])
        next_user = await _add_user(session_factory, operator, [groups["wg"]])
        assert (await _stored(session_factory, next_user))[1]["wireguard"]["peer_ips"] == address

        if action == "groups":
            modify = UserModify(group_ids=[groups["wg"], groups["b"]])
            await operator._modify_user(db, user, modify, OWNER, skip_role_limits=True)
        elif action == "credentials":
            proxy_settings = {**user.proxy_settings, "trojan": {"password": "a-new-password-1"}}
            modify = UserModify(proxy_settings=proxy_settings)
            await operator._modify_user(db, user, modify, OWNER, skip_role_limits=True)
        elif action == "revoke":
            await operator._revoke_user_sub(db, user, OWNER)
        else:
            with patch.object(operator, "_get_validated_users_by_ids", new=AsyncMock(return_value=[user])):
                await operator.bulk_revoke_user_sub(db, BulkUsersSelection(ids=[user.id]), OWNER)

    _, stored = await _stored(session_factory, username)
    if action == "groups":
        assert stored["wireguard"]["peer_ips"]
    assert not set(stored["wireguard"]["peer_ips"]) & set(address)


@pytest.mark.asyncio
async def test_mtproto_limit_edit_keeps_the_secret_of_a_revoke(session_factory, operator, groups):  # noqa: F811
    username = await _add_user(session_factory, operator, [groups["a"]])
    await _revoke(session_factory, operator, username)
    async with session_factory() as db:
        user = await get_user(db, username)
        loaded = user.proxy_settings["mtproto"]
        modify = UserModify(proxy_settings={**user.proxy_settings, "mtproto": {**loaded, "max_tcp_conns": 7}})
        revoked = await _revoke(session_factory, operator, username)
        await operator._modify_user(db, user, modify, OWNER, skip_role_limits=True)

    _, stored = await _stored(session_factory, username)
    assert loaded["secret"] and loaded["secret"] != revoked["mtproto"]["secret"]
    assert stored["mtproto"]["secret"] == revoked["mtproto"]["secret"]
    assert stored["mtproto"]["max_tcp_conns"] == 7


@pytest.mark.asyncio
async def test_revoke_keeps_the_mtproto_limits_of_an_edit(session_factory, operator, groups):  # noqa: F811
    username = await _add_user(session_factory, operator, [groups["a"]])
    async with session_factory() as db:
        user = await get_user(db, username)
        loaded = user.proxy_settings["mtproto"]
        limits = {**loaded, "max_tcp_conns": 7}
        await _edit(session_factory, operator, username, proxy_settings={**user.proxy_settings, "mtproto": limits})
        await operator._revoke_user_sub(db, user, OWNER)

    _, stored = await _stored(session_factory, username)
    assert stored["mtproto"]["max_tcp_conns"] == 7
    assert stored["mtproto"]["secret"] not in (None, loaded["secret"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reset_usages", [False, True])
@pytest.mark.parametrize("bulk", [False, True])
async def test_template_keeps_the_credentials_of_a_revoke(
    session_factory,  # noqa: F811
    operator,
    groups,
    bulk,
    reset_usages,
):
    username = await _add_user(session_factory, operator, [groups["a"]])
    template = SimpleNamespace(
        is_disabled=False,
        data_limit=0,
        group_ids=[groups["b"]],
        data_limit_reset_strategy="no_reset",
        status=UserStatus.active,
        hwid_limit=None,
        expire_duration=0,
        reset_usages=reset_usages,
    )
    async with session_factory() as db:
        user = await get_user(db, username)
        revoked = await _revoke(session_factory, operator, username)
        with (
            patch.object(operator, "_get_validated_template_with_access", new=AsyncMock(return_value=template)),
            patch.object(operator, "_enforce_template_hwid_limit", new_callable=AsyncMock),
            patch.object(operator, "_get_validated_users_by_ids", new=AsyncMock(return_value=[user])),
        ):
            if bulk:
                body = BulkUsersApplyTemplate(ids=[user.id], user_template_id=1)
                await operator.bulk_apply_template_to_users(db, body, OWNER)
            else:
                await operator._modify_user_with_template(db, user, ModifyUserByTemplate(user_template_id=1), OWNER)

    stored_groups, stored = await _stored(session_factory, username)
    assert stored_groups == {groups["b"]}
    assert _credentials(stored) == _credentials(revoked)
