"""Group changes work on the credentials and addresses that are stored when they are written, not on older copies."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.db.crud import user as user_crud
from app.db.crud.group import get_groups_by_ids
from app.db.crud.user import create_user, get_user, modify_user, revoke_user_sub
from app.db.crud.wireguard import ensure_wireguard_subnet_pools
from app.db.models import CoreConfig, CoreType, Group, ProxyInbound, User, UserStatus
from app.models.group import BulkGroup, BulkGroupSelection, GroupModify
from app.models.proxy import ProxyTable
from app.models.user import UserCreate, UserModify
from app.operation import OperatorType, group as group_module
from app.operation.group import GroupOperation
from tests.test_record_usages import session_factory  # noqa: F401

OWNER = SimpleNamespace(id=1, username="owner", is_owner=True, role=None)


@pytest_asyncio.fixture
async def groups(session_factory) -> dict[str, int]:  # noqa: F811
    """Two groups with a WireGuard inbound of their own and one without."""
    async with session_factory() as db:
        added = {}
        for number, name in enumerate(("wg_a", "wg_b", "plain")):
            added[name] = Group(name=name, inbounds=[ProxyInbound(tag=name)])
            if name != "plain":
                config = {"interface_name": name, "address": [f"10.9{number}.0.1/24"]}
                db.add(CoreConfig(name=name, config=config, type=CoreType.wg))
        db.add_all(added.values())
        await db.flush()
        await ensure_wireguard_subnet_pools(db)
        await db.commit()
        return {name: group.id for name, group in added.items()}


@pytest.fixture
def operator():
    operation = GroupOperation(OperatorType.SYSTEM)
    with (
        patch.object(operation, "check_inbound_tags", new_callable=AsyncMock),
        patch.object(group_module, "notification", new=AsyncMock()),
        patch.object(group_module, "sync_users", new_callable=AsyncMock) as synced,
    ):
        operation.synced = synced
        yield operation


async def _add_user(session_factory, group_ids: list[int]) -> User:  # noqa: F811
    async with session_factory() as db:
        user = User(username=f"race_{uuid4().hex[:12]}", proxy_settings=ProxyTable().dict(no_obj=True))
        user.status = UserStatus.active
        db.add(user)
        await db.commit()
        return await modify_user(db, await get_user(db, user.username), UserModify(group_ids=group_ids))


async def _change(session_factory, operator, action: str, groups: dict[str, int], user_id: int) -> None:  # noqa: F811
    """Run a group operation that changes which WireGuard inbounds the user reaches."""
    plain, wg_a, wg_b = groups["plain"], groups["wg_a"], groups["wg_b"]
    async with session_factory() as db:
        if action == "modify":
            await operator.modify_group(db, plain, GroupModify(name="plain", inbound_tags=["plain", "wg_b"]), OWNER)
        elif action == "disable":
            await operator.bulk_set_groups_disabled(db, BulkGroupSelection(ids=[wg_a]), OWNER, is_disabled=True)
        elif action == "add":
            await operator.bulk_add_groups(db, BulkGroup(group_ids=[wg_b], users=[user_id]), OWNER)
        elif action == "remove from users":
            await operator.bulk_remove_groups(db, BulkGroup(group_ids=[wg_a], users=[user_id]), OWNER)
        elif action == "delete":
            await operator.remove_group(db, wg_a, OWNER)
        else:
            await operator.bulk_remove_groups_by_id(db, BulkGroupSelection(ids=[wg_a]), OWNER)


ACTIONS = {
    "modify": {"wg_a", "wg_b"},
    "disable": set(),
    "add": {"wg_a", "wg_b"},
    "remove from users": set(),
    "delete": set(),
    "delete many": set(),
}


def _networks(user: User) -> set[str]:
    names = {"10.90": "wg_a", "10.91": "wg_b"}
    return {names[address[:5]] for address in user.proxy_settings["wireguard"]["peer_ips"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ACTIONS)
async def test_group_change_keeps_the_credentials_of_a_revoke(session_factory, operator, groups, action):  # noqa: F811
    """The user is revoked after the group operation loaded the members and before it stores their addresses."""
    user = await _add_user(session_factory, [groups["plain"], groups["wg_a"]])
    sync_users_allocations = group_module.sync_users_allocations

    async def revoke():
        async with session_factory() as db:
            # Not `revoke_user_sub`, which can write an old address back itself
            stored = await db.get(User, user.id, with_for_update={"key_share": True})
            stored.proxy_settings = user_crud.build_revoked_proxy_settings(stored)
            await db.commit()
            return stored.proxy_settings

    async def revoke_then_allocate(db, users, **kwargs):
        assert [loaded.id for loaded in users] == [user.id]
        if db.get_bind().dialect.name != "sqlite":  # one writer at a time there, so nothing can come in between
            revokes.append(asyncio.create_task(revoke()))
            await asyncio.wait(revokes, timeout=0.5)  # it has to wait if the operation has locked the user already
        return await sync_users_allocations(db, users, **kwargs)

    revokes: list[asyncio.Task[dict]] = []
    with patch.object(group_module, "sync_users_allocations", new=revoke_then_allocate):
        await _change(session_factory, operator, action, groups, user.id)
    revoked = await asyncio.gather(*revokes)

    async with session_factory() as db:
        stored = await get_user(db, user.username)
    assert _networks(stored) == ACTIONS[action]
    if revoked:
        assert stored.proxy_settings["vless"] == revoked[0]["vless"] != user.proxy_settings["vless"]
        assert stored.proxy_settings["wireguard"]["private_key"] != user.proxy_settings["wireguard"]["private_key"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ACTIONS)
async def test_group_change_and_revoke_at_the_same_time(session_factory, operator, groups, action):  # noqa: F811
    """Whichever of the two is first, the revoked credentials stay and the addresses follow the groups."""
    user = await _add_user(session_factory, [groups["plain"], groups["wg_a"]])

    async def revoke():
        async with session_factory() as db:
            return (await revoke_user_sub(db, await get_user(db, user.username))).proxy_settings

    _, revoked = await asyncio.gather(_change(session_factory, operator, action, groups, user.id), revoke())

    async with session_factory() as db:
        stored = await get_user(db, user.username)
    assert stored.proxy_settings["vless"] == revoked["vless"]


@pytest.mark.asyncio
async def test_user_gets_addresses_for_the_access_the_groups_give_now(session_factory, operator, groups):  # noqa: F811
    """A group is changed after a request loaded it and before that request adds a user to it."""
    edited = await _add_user(session_factory, [groups["plain"]])
    async with session_factory() as db, session_factory() as other:
        loaded = await get_groups_by_ids(db, [groups["wg_a"], groups["plain"]], load_users=False, load_inbounds=True)
        edited = await get_user(db, edited.username)
        await _change(session_factory, operator, "disable", groups, edited.id)
        await _change(session_factory, operator, "modify", groups, edited.id)

        new_user = UserCreate(username=f"race_{uuid4().hex[:12]}", group_ids=[group.id for group in loaded])
        created = await create_user(db, new_user, loaded, None)
        edited = await modify_user(db, edited, UserModify(group_ids=new_user.group_ids), groups=loaded)

        for username in (created.username, edited.username):
            assert _networks(await get_user(other, username)) == {"wg_b"}


@pytest.mark.asyncio
async def test_exhausted_subnet_keeps_the_group(session_factory, operator, groups):  # noqa: F811
    """Deleting a group and releasing the addresses of its members is one transaction."""
    user = await _add_user(session_factory, [groups["wg_a"]])
    exhausted = AsyncMock(side_effect=ValueError("exhausted"))
    failing = patch.object(group_module, "sync_users_allocations", new=exhausted)
    with failing, pytest.raises(Exception, match="exhausted"):
        await _change(session_factory, operator, "delete", groups, user.id)

    async with session_factory() as db:
        assert await db.scalar(select(Group.id).where(Group.id == groups["wg_a"]))
        assert _networks(await get_user(db, user.username)) == {"wg_a"}
    operator.synced.assert_not_awaited()
