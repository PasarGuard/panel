"""Nodes that start together share one read of the users, without handing a node older users than it already has."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PasarGuardNodeBridge import create_proxy, create_user
from sqlalchemy import event, update

from app.core.manager import core_manager
from app.db.models import Group, ProxyInbound, User, UserStatus, users_groups_association
from app.models.protocol import ProxyProtocol
from app.models.proxy import ProxyTable
from app.node import node_manager
from app.node.user import core_users, core_users_from_rows, read_node_users
from app.operation import node as node_operation
from app.operation.node import NodeOperation
from tests.api import TestSession, engine
from tests.api.helpers import unique_name

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def single_process(monkeypatch):
    # Some CI jobs run with NATS and two workers
    monkeypatch.setattr(node_operation, "needs_shared_bridge_memory", lambda: False)
    monkeypatch.setattr(node_operation, "GetDB", TestSession)


@pytest.fixture
def heavy_reads():
    """Counts the statements that load every user's settings."""
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        if "proxy_settings" in statement and "FROM users" in statement:
            statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    yield statements
    event.remove(engine.sync_engine, "before_cursor_execute", record)


async def _seed_core_user_matrix() -> tuple[dict[str, str], dict[str, int]]:
    tags = {name: unique_name(f"matrix_{name}") for name in ("a", "b", "c", "d")}
    memberships = {
        "ab": (UserStatus.active, ["ab"]),
        "abc": (UserStatus.on_hold, ["ab", "bc"]),
        "d": (UserStatus.active, ["d"]),
        "bc_off": (UserStatus.active, ["bc", "off"]),
        "off": (UserStatus.active, ["off"]),
        "no_inbounds": (UserStatus.active, ["empty"]),
        "disabled": (UserStatus.disabled, ["ab"]),
    }
    async with TestSession() as session:
        inbounds = {name: ProxyInbound(tag=tag) for name, tag in tags.items()}
        groups = {
            "ab": Group(name=unique_name("matrix_ab"), inbounds=[inbounds["a"], inbounds["b"]]),
            "bc": Group(name=unique_name("matrix_bc"), inbounds=[inbounds["b"], inbounds["c"]]),
            "d": Group(name=unique_name("matrix_d"), inbounds=[inbounds["d"]]),
            "off": Group(name=unique_name("matrix_off"), inbounds=[inbounds["c"], inbounds["d"]], is_disabled=True),
            "empty": Group(name=unique_name("matrix_empty"), inbounds=[]),
        }
        session.add_all(groups.values())
        await session.flush()
        users = {
            key: User(
                username=unique_name(f"matrix_{key}"), proxy_settings=ProxyTable().dict(no_obj=True), status=status
            )
            for key, (status, _) in memberships.items()
        }
        session.add_all(users.values())
        await session.flush()
        await session.execute(
            users_groups_association.insert(),
            [
                {"user_id": users[key].id, "groups_id": groups[group_key].id}
                for key, (_, group_keys) in memberships.items()
                for group_key in group_keys
            ],
        )
        await session.commit()
        return tags, {key: user.id for key, user in users.items()}


def _matrix_core(inbounds: list[str], *protocols: ProxyProtocol) -> SimpleNamespace:
    return SimpleNamespace(inbounds=inbounds, protocols=frozenset(protocols))


def _inbounds_by_user(users, user_ids: dict[str, int]) -> dict[str, list[str]]:
    keys = {user_id: key for key, user_id in user_ids.items()}
    return {keys[int(user.email)]: sorted(user.inbounds) for user in users if int(user.email) in keys}


async def _loaders(monkeypatch, cores):
    monkeypatch.setattr(core_manager, "get_cores", AsyncMock(return_value=cores))
    _, loaders = await NodeOperation._get_core_users_map(set(cores))
    return loaders


async def _disable(user_id: int, *, sent: bool = True) -> None:
    async with TestSession() as session:
        await session.execute(update(User).where(User.id == user_id).values(status=UserStatus.disabled))
        await session.commit()
    if sent:
        await node_manager.update_user(create_user(str(user_id), create_proxy(), []))


async def test_shared_rows_match_the_joined_query_for_every_core():
    tags, user_ids = await _seed_core_user_matrix()
    cores = {
        1: _matrix_core([tags["a"], tags["b"]], ProxyProtocol.vless),
        2: _matrix_core([tags["b"], tags["c"]], ProxyProtocol.vmess, ProxyProtocol.trojan),
        3: _matrix_core([tags["d"]]),
        4: _matrix_core([], ProxyProtocol.shadowsocks),
        5: _matrix_core([unique_name("matrix_unknown")], ProxyProtocol.vless),
    }
    async with TestSession() as session:
        rows = await read_node_users(session)
        # core_users() with user ids still joins users, groups and inbounds in the database
        joined = {
            core_id: await core_users(session, core.inbounds, core.protocols, user_ids=set(user_ids.values()))
            for core_id, core in cores.items()
        }
    users_by_core = {
        core_id: core_users_from_rows(rows, core.inbounds, core.protocols) for core_id, core in cores.items()
    }

    def payloads(users):
        return {
            user.email: (sorted(user.inbounds), user.proxies.SerializeToString(deterministic=True))
            for user in users
            if int(user.email) in user_ids.values()
        }

    for core_id in cores:
        assert payloads(users_by_core[core_id]) == payloads(joined[core_id])

    assert {core_id: _inbounds_by_user(users, user_ids) for core_id, users in users_by_core.items()} == {
        1: {"ab": sorted([tags["a"], tags["b"]]), "abc": sorted([tags["a"], tags["b"]]), "bc_off": [tags["b"]]},
        2: {"ab": [tags["b"]], "abc": sorted([tags["b"], tags["c"]]), "bc_off": sorted([tags["b"], tags["c"]])},
        3: {"d": [tags["d"]]},
        4: {
            "ab": sorted([tags["a"], tags["b"]]),
            "abc": sorted([tags["a"], tags["b"], tags["c"]]),
            "d": [tags["d"]],
            "bc_off": sorted([tags["b"], tags["c"]]),
        },
        5: {},
    }

    ab_user = str(user_ids["ab"])
    vless_only = next(user for user in users_by_core[1] if user.email == ab_user)
    assert vless_only.proxies.vless.id and not vless_only.proxies.vmess.id and not vless_only.proxies.trojan.password
    vmess_trojan = next(user for user in users_by_core[2] if user.email == ab_user)
    assert vmess_trojan.proxies.vmess.id and vmess_trojan.proxies.trojan.password and not vmess_trojan.proxies.vless.id


async def test_users_are_read_once_for_all_cores(monkeypatch, heavy_reads):
    tags, user_ids = await _seed_core_user_matrix()
    cores = {1: _matrix_core([tags["a"]]), 2: _matrix_core([tags["d"]]), 3: _matrix_core([])}
    loaders = await _loaders(monkeypatch, cores)
    assert heavy_reads == []

    users = await asyncio.gather(*(loaders[core_id]() for core_id in (1, 2, 3, 1, 2, 3)))

    assert len(heavy_reads) == 1
    assert users[0] is users[3]
    assert _inbounds_by_user(users[0], user_ids) == {"ab": [tags["a"]], "abc": [tags["a"]]}
    assert _inbounds_by_user(users[1], user_ids) == {"d": [tags["d"]]}


async def test_node_that_starts_later_does_not_get_a_user_disabled_meanwhile(monkeypatch, heavy_reads):
    tags, user_ids = await _seed_core_user_matrix()
    loaders = await _loaders(monkeypatch, {1: _matrix_core([tags["a"]])})
    assert set(_inbounds_by_user(await loaders[1](), user_ids)) == {"ab", "abc"}

    # Running nodes get this change at once; a node that restarts after it must not get the older users
    await _disable(user_ids["ab"])

    assert set(_inbounds_by_user(await loaders[1](), user_ids)) == {"abc"}
    assert len(heavy_reads) == 2


async def test_change_sent_during_a_read_is_not_missed(monkeypatch):
    tags, user_ids = await _seed_core_user_matrix()
    loaders = await _loaders(monkeypatch, {1: _matrix_core([tags["a"]])})
    read = node_operation.read_node_users
    reading, finish = asyncio.Event(), asyncio.Event()

    async def slow_read(db):
        rows = await read(db)
        reading.set()
        await finish.wait()
        return rows

    monkeypatch.setattr(node_operation, "read_node_users", slow_read)
    first = asyncio.create_task(loaders[1]())
    await reading.wait()
    await _disable(user_ids["ab"])
    second = asyncio.create_task(loaders[1]())
    await asyncio.sleep(0)
    finish.set()

    assert set(_inbounds_by_user(await first, user_ids)) == {"ab", "abc"}
    assert set(_inbounds_by_user(await second, user_ids)) == {"abc"}


async def test_other_processes_changes_are_not_missed(monkeypatch, heavy_reads):
    monkeypatch.setattr(node_operation, "needs_shared_bridge_memory", lambda: True)
    tags, user_ids = await _seed_core_user_matrix()
    loaders = await _loaders(monkeypatch, {1: _matrix_core([tags["a"]])})
    assert set(_inbounds_by_user(await loaders[1](), user_ids)) == {"ab", "abc"}

    await _disable(user_ids["ab"], sent=False)  # sent to the nodes by another process

    later = await asyncio.gather(*(loaders[1]() for _ in range(5)))
    assert all(set(_inbounds_by_user(users, user_ids)) == {"abc"} for users in later)
    # The first of the five starts a read; the others arrive while it runs and share the next one
    assert len(heavy_reads) == 3


async def test_failed_read_is_not_shared(monkeypatch):
    tags, user_ids = await _seed_core_user_matrix()
    loaders = await _loaders(monkeypatch, {1: _matrix_core([tags["a"]])})
    read = node_operation.read_node_users
    monkeypatch.setattr(node_operation, "read_node_users", AsyncMock(side_effect=RuntimeError("database unavailable")))
    with pytest.raises(RuntimeError, match="database unavailable"):
        await loaders[1]()

    monkeypatch.setattr(node_operation, "read_node_users", read)
    assert set(_inbounds_by_user(await loaders[1](), user_ids)) == {"ab", "abc"}
