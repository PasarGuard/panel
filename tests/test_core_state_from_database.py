"""The database decides which core a node runs: not an old NATS snapshot, and not the default core."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from PasarGuardNodeBridge import Health
from sqlalchemy import select

from app.core.hosts import HostManager
from app.core.manager import CoreManager
from app.db.models import CoreType, NodeStatus, ProxyInbound
from app.jobs import inbound as inbound_job
from app.nats.kv_cas import MemoryCasKv
from app.operation import OperatorType, node as node_module
from app.operation.node import NodeOperation
from tests.api import GetTestDB

MISSING_CERTIFICATE = {
    "security": "tls",
    "tlsSettings": {"certificates": [{"certificateFile": "/gone/cert.pem", "keyFile": "/gone/key.pem"}]},
}


class _Kv(MemoryCasKv):
    async def put(self, key: str, value: bytes) -> int:
        self._rev += 1
        self._data[key] = (value, self._rev)
        return self._rev


def _core(core_id: int, port: int, stream_settings: dict | None = None) -> SimpleNamespace:
    inbound = {
        "tag": f"in-{core_id}",
        "protocol": "vless",
        "port": port,
        "settings": {"clients": [], "decryption": "none"},
    }
    if stream_settings:
        inbound["streamSettings"] = stream_settings
    return SimpleNamespace(
        id=core_id,
        name=f"core-{core_id}",
        type=CoreType.xray,
        config={"inbounds": [inbound], "outbounds": [{"tag": "direct", "protocol": "freedom"}]},
        exclude_inbound_tags=set(),
        fallbacks_inbound_tags=set(),
    )


async def _started(monkeypatch, rows: list, kv: _Kv | None = None) -> CoreManager:
    async def get_core_configs(db, query):
        return rows, len(rows)

    monkeypatch.setattr("app.core.manager.get_core_configs", get_core_configs)
    monkeypatch.setattr("app.core.manager.GetDB", GetTestDB)
    manager = CoreManager()
    manager._nats_enabled = False
    manager._kv = kv
    await manager.initialize(None)
    return manager


async def _port(manager: CoreManager, core_id: int) -> int:
    return json.loads((await manager.get_core(core_id)).to_str())["inbounds"][0]["port"]


async def test_restart_reads_cores_from_the_database_and_renews_the_snapshot(monkeypatch):
    kv = _Kv()
    await _started(monkeypatch, [_core(1, 1000)], kv)

    # The database was restored or edited while the panel was down
    assert await _port(await _started(monkeypatch, [_core(1, 1111)], kv), 1) == 1111
    snapshot = json.loads(kv._data[CoreManager.STATE_CACHE_KEY][0])
    assert snapshot["cores"]["1"]["config"]["inbounds"][0]["port"] == 1111


async def test_late_message_does_not_bring_an_old_core_back(monkeypatch):
    rows = [_core(1, 1111), _core(2, 2000)]
    manager = await _started(monkeypatch, rows)

    await manager._handle_core_message({"action": "update", "core": manager._core_payload_from_db(_core(1, 1000))})
    await manager._handle_core_message({"action": "remove", "core_id": 2})
    assert await _port(manager, 1) == 1111
    assert await _port(manager, 2) == 2000

    rows.pop()
    await manager._handle_core_message({"action": "remove", "core_id": 2})
    assert await manager.get_core(2) is None
    assert await manager.get_inbounds() == ["in-1"]


async def test_failed_read_after_a_message_is_retried(monkeypatch):
    manager = await _started(monkeypatch, [_core(1, 1000)])
    monkeypatch.setattr("app.core.manager.get_core_configs", AsyncMock(side_effect=OSError("database is down")))
    retry = Mock()
    monkeypatch.setattr("app.core.manager.router.request_resync", retry)

    with pytest.raises(OSError):
        await manager._handle_core_message({"action": "update", "core": {"id": 1}})
    retry.assert_called_once_with()


@pytest.mark.parametrize("change", ["edit", "remove"])
async def test_reload_does_not_undo_a_change_made_while_it_reads(monkeypatch, change):
    manager = await _started(monkeypatch, [_core(1, 1000), _core(2, 2000)])
    reading, resume = asyncio.Event(), asyncio.Event()

    async def slow_read(db, query):
        reading.set()
        await resume.wait()
        return [_core(1, 1000), _core(2, 2000)], 2

    monkeypatch.setattr("app.core.manager.get_core_configs", slow_read)
    reload = asyncio.create_task(manager.reload_from_db())
    await asyncio.wait_for(reading.wait(), 5)
    applied = asyncio.create_task(manager.update_core(_core(2, 2222)) if change == "edit" else manager.remove_core(2))
    await asyncio.wait({applied}, timeout=0.05)
    resume.set()
    await asyncio.wait_for(asyncio.gather(reload, applied), 5)

    if change == "edit":
        assert await _port(manager, 2) == 2222
    else:
        assert await manager.get_core(2) is None
        assert await manager.get_inbounds() == ["in-1"]


async def test_restart_reads_hosts_from_the_database(monkeypatch):
    kv = _Kv()
    await kv.put(HostManager.STATE_CACHE_KEY, b"{}")
    manager = HostManager()
    manager._nats_enabled = False
    manager._kv = kv
    read = AsyncMock(return_value={7: SimpleNamespace(priority=1)})
    monkeypatch.setattr(manager, "_read_hosts_from_db", read)
    monkeypatch.setattr(manager, "_serialize_state", lambda state: json.dumps(list(state)).encode())

    await manager.setup(None)

    assert list(manager._hosts) == [7]
    assert kv._data[HostManager.STATE_CACHE_KEY][0] == b"[7]"


def _node(monkeypatch, manager, *, attached: bool):
    pg_node = SimpleNamespace(
        get_health=AsyncMock(return_value=Health.NOT_CONNECTED),
        get_versions=AsyncMock(return_value=("0.6.0", "26.1.1")),
        start=AsyncMock(),
        stop=AsyncMock(),
    )
    monkeypatch.setattr(node_module, "core_manager", manager)
    monkeypatch.setattr(node_module.node_manager, "get_node", AsyncMock(return_value=pg_node))
    monkeypatch.setattr(NodeOperation, "_attach_if_running", AsyncMock(return_value=object() if attached else None))
    return pg_node


@pytest.mark.parametrize(
    ("attached", "force_start", "expected"),
    [(False, False, NodeStatus.error), (True, False, NodeStatus.connected), (True, True, NodeStatus.error)],
)
async def test_node_never_gets_the_default_core_instead_of_its_own(monkeypatch, attached, force_start, expected):
    manager = await _started(monkeypatch, [_core(1, 1000), _core(2, 2000, MISSING_CERTIFICATE)])
    pg_node = _node(monkeypatch, manager, attached=attached)

    cores, _ = await NodeOperation._get_core_users_map({2})
    db_node = SimpleNamespace(id=5, name="node", status=NodeStatus.connecting, core_config_id=2)
    result = await NodeOperation.connect_node(db_node, cores[2], [], force_start=force_start)

    assert result["status"] == expected
    assert ("Core config 2" in result["message"]) is (expected == NodeStatus.error)
    pg_node.start.assert_not_awaited()
    pg_node.stop.assert_not_awaited()


async def test_user_sync_of_an_unloadable_core_does_not_empty_the_node(monkeypatch):
    manager = await _started(monkeypatch, [_core(1, 1000), _core(2, 2000, MISSING_CERTIFICATE)])
    _node(monkeypatch, manager, attached=True)
    sync_full = AsyncMock()
    monkeypatch.setattr(node_module.node_manager, "sync_full", sync_full)
    operation = NodeOperation(OperatorType.API)
    db_node = SimpleNamespace(id=5, name="node", status=NodeStatus.connected, core_config_id=2)
    monkeypatch.setattr(operation, "get_validated_node", AsyncMock(return_value=db_node))

    with pytest.raises(HTTPException) as raised:
        await operation._sync_node_users_local(None, 5, False)

    assert raised.value.status_code == 409
    sync_full.assert_not_awaited()


@pytest.mark.parametrize("broken", [True, False])
async def test_cleanup_keeps_the_inbounds_of_a_core_it_cannot_load(monkeypatch, broken):
    async with GetTestDB() as db:
        db.add(ProxyInbound(tag="in-2"))
        await db.commit()
    rows = [_core(1, 1000), _core(2, 2000, MISSING_CERTIFICATE)] if broken else [_core(1, 1000)]
    monkeypatch.setattr(inbound_job, "core_manager", await _started(monkeypatch, rows))
    monkeypatch.setattr(inbound_job, "GetDB", GetTestDB)

    removed = AsyncMock()
    monkeypatch.setattr(inbound_job, "remove_inbounds", removed)
    await inbound_job.remove_old_inbounds()

    tags = {row.tag for call in removed.await_args_list for row in call.args[1]}
    assert ("in-2" in tags) is not broken
    async with GetTestDB() as db:
        await db.delete((await db.execute(select(ProxyInbound).where(ProxyInbound.tag == "in-2"))).scalar_one())
        await db.commit()
