from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PasarGuardNodeBridge import Health, NodeAPIError
from PasarGuardNodeBridge.common.service_pb2 import BackendType
from PasarGuardNodeBridge.storage import LifecycleStatus
from pydantic import ValidationError

from app.core.xray import XRayConfig
from app.db.models import CoreType, NodeStatus
from app.jobs import node_checker
from app.models.node import NodeModify
from app.operation import node as node_operation_module
from app.operation.node import NodeOperation


def test_default_timeout_allows_slow_node_startup():
    assert NodeModify(default_timeout=300).default_timeout == 300

    with pytest.raises(ValidationError):
        NodeModify(default_timeout=2)


@pytest.mark.asyncio
async def test_attach_requires_remote_core_to_be_started():
    state = SimpleNamespace(
        observed=LifecycleStatus.BROKEN,
        desired=LifecycleStatus.HEALTHY,
        epoch=1,
    )
    pg_node = SimpleNamespace(
        get_lifecycle_state=AsyncMock(return_value=state),
        info=AsyncMock(
            return_value=SimpleNamespace(
                started=False,
                node_version="0.5.4",
                core_version="1.0.20260223",
            )
        ),
        connect=AsyncMock(),
    )

    assert await NodeOperation._attach_if_running(pg_node, "slow-node") is None
    pg_node.connect.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_or_attach_probes_broken_desired_healthy_lifecycle(monkeypatch: pytest.MonkeyPatch):
    state = SimpleNamespace(observed=LifecycleStatus.BROKEN, desired=LifecycleStatus.HEALTHY)
    pg_node = SimpleNamespace(get_lifecycle_state=AsyncMock(return_value=state), start=AsyncMock())
    attached = object()
    attach = AsyncMock(return_value=attached)
    monkeypatch.setattr(NodeOperation, "_attach_if_running", attach)

    result = await NodeOperation._start_or_attach_node(
        pg_node,
        SimpleNamespace(name="slow-node"),
        object(),
        [],
        object(),
    )

    assert result is attached
    attach.assert_awaited_once_with(pg_node, "slow-node")
    pg_node.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_force_start_skips_attach_and_starts_core(monkeypatch: pytest.MonkeyPatch):
    started = SimpleNamespace(node_version="0.5.4", core_version="26.3.27")
    pg_node = SimpleNamespace(
        get_lifecycle_state=AsyncMock(),
        start=AsyncMock(return_value=started),
        stop=AsyncMock(),
    )
    attach = AsyncMock(return_value=object())
    monkeypatch.setattr(NodeOperation, "_attach_if_running", attach)
    db_node = SimpleNamespace(name="england", keep_alive=60)
    core = SimpleNamespace(type=None, to_str=lambda: "{}", exclude_inbound_tags=[])

    result = await NodeOperation._start_or_attach_node(
        pg_node,
        db_node,
        core,
        [],
        object(),
        force_start=True,
    )

    assert result is started
    attach.assert_not_awaited()
    pg_node.stop.assert_awaited_once()
    pg_node.start.assert_awaited_once()


@pytest.mark.parametrize(("version", "supported"), [("v0.5.7", False), ("2720ee9", False), ("v0.5.8", True)])
async def test_classic_shadowsocks_checks_node_version_before_restarting(version, supported):
    info = SimpleNamespace(node_version=version)
    pg_node = SimpleNamespace(
        info=AsyncMock(return_value=info),
        start=AsyncMock(return_value=info),
        stop=AsyncMock(),
    )
    db_node = SimpleNamespace(name="shadowsocks", keep_alive=60)
    core = XRayConfig(
        {
            "inbounds": [{"tag": "ss", "protocol": "shadowsocks", "port": 8388}],
            "outbounds": [{"tag": "direct", "protocol": "freedom"}],
        }
    )

    start = NodeOperation._start_or_attach_node(pg_node, db_node, core, [], BackendType.XRAY, force_start=True)
    if supported:
        assert await start is info
        pg_node.start.assert_awaited_once()
    else:
        with pytest.raises(NodeAPIError, match="require node v0.5.8"):
            await start
        pg_node.stop.assert_not_awaited()
        pg_node.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_connect_node_attaches_when_remote_start_finishes_after_timeout(monkeypatch: pytest.MonkeyPatch):
    pg_node = object()
    db_node = SimpleNamespace(id=19, name="slow-node", status=NodeStatus.connecting)
    core = SimpleNamespace(type=CoreType.xray)
    attached = SimpleNamespace(node_version="0.5.4", core_version="1.0.20260223")

    monkeypatch.setattr(node_operation_module.node_manager, "get_node", AsyncMock(return_value=pg_node))
    monkeypatch.setattr(
        NodeOperation,
        "_start_or_attach_node",
        AsyncMock(side_effect=NodeAPIError(-1, "Request timed out")),
    )
    attach = AsyncMock(return_value=attached)
    monkeypatch.setattr(NodeOperation, "_attach_if_running", attach)

    result = await NodeOperation.connect_node(db_node, core, [])

    assert result == {
        "node_id": 19,
        "status": NodeStatus.connected,
        "message": "",
        "xray_version": "1.0.20260223",
        "node_version": "0.5.4",
        "old_status": NodeStatus.connecting,
    }
    attach.assert_awaited_once_with(pg_node, "slow-node")


@pytest.mark.asyncio
async def test_health_check_attaches_ambiguous_timed_out_start_before_reconnect(monkeypatch: pytest.MonkeyPatch):
    state = SimpleNamespace(observed=LifecycleStatus.BROKEN, desired=LifecycleStatus.HEALTHY)
    node = MagicMock()
    node.requires_hard_reset.return_value = False
    node.get_lifecycle_state = AsyncMock(return_value=state)
    node.get_health = AsyncMock(return_value=Health.NOT_CONNECTED)
    node.info = AsyncMock(return_value=SimpleNamespace(started=True))
    db_node = SimpleNamespace(id=19, name="slow-node", status=NodeStatus.error, default_timeout=10)

    monkeypatch.setattr(
        node_checker,
        "verify_node_backend_health",
        AsyncMock(return_value=(Health.NOT_CONNECTED, None, None)),
    )
    attach = AsyncMock(return_value=object())
    monkeypatch.setattr(NodeOperation, "_attach_if_running", attach)
    reconnect = AsyncMock()
    monkeypatch.setattr(node_checker.node_operator, "connect_single_node", reconnect)

    await node_checker.process_node_health_check(db_node, node)

    attach.assert_awaited_once_with(node, "slow-node")
    reconnect.assert_not_awaited()


class _FakeDB:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *args):
        return False


def _patch_health_check_db(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(node_checker, "_owns_health_checks", lambda: True)
    monkeypatch.setattr(node_checker, "GetDB", lambda: _FakeDB())
    monkeypatch.setattr(NodeOperation, "_update_single_node_status", AsyncMock())
    monkeypatch.setattr(node_checker, "get_bridge_memory", lambda: (None, None, None))


@pytest.mark.asyncio
async def test_health_check_reapplies_config_when_keep_alive_stopped_core(monkeypatch: pytest.MonkeyPatch):
    """pg-node keep-alive stops Xray but leaves HTTP up. Panel must POST /start again."""
    node = MagicMock()
    node.requires_hard_reset.return_value = False
    node.get_lifecycle_state = AsyncMock(return_value=None)
    node.update_observed_lifecycle = AsyncMock()
    db_node = SimpleNamespace(id=19, name="dead-core", status=NodeStatus.connected, default_timeout=10)

    _patch_health_check_db(monkeypatch)
    monkeypatch.setattr(
        node_checker,
        "verify_node_backend_health",
        AsyncMock(return_value=(Health.BROKEN, 500, "backend not initialized")),
    )
    reconnect = AsyncMock()
    monkeypatch.setattr(node_checker.node_operator, "connect_single_node", reconnect)

    await node_checker.process_node_health_check(db_node, node)

    reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_health_check_waits_when_core_not_started_during_in_flight_start(monkeypatch: pytest.MonkeyPatch):
    node = MagicMock()
    node.requires_hard_reset.return_value = False
    node.get_lifecycle_state = AsyncMock(return_value=None)
    node.update_observed_lifecycle = AsyncMock()
    db_node = SimpleNamespace(id=19, name="starting-node", status=NodeStatus.connected, default_timeout=10)

    _patch_health_check_db(monkeypatch)
    NodeOperation._in_flight_connects.add(19)
    monkeypatch.setattr(
        node_checker,
        "verify_node_backend_health",
        AsyncMock(return_value=(Health.BROKEN, 500, "backend not initialized")),
    )
    reconnect = AsyncMock()
    monkeypatch.setattr(node_checker.node_operator, "connect_single_node", reconnect)

    try:
        await node_checker.process_node_health_check(db_node, node)
    finally:
        NodeOperation._in_flight_connects.discard(19)

    reconnect.assert_not_awaited()


def test_should_reconnect_skips_core_not_started_500():
    assert node_checker.should_reconnect_after_health_error(500, "core is not started yet") is False
    assert node_checker.is_core_not_started_error(500, "core is not started yet") is True
    assert node_checker.is_core_starting_error(503, "core is not started yet") is True
    assert node_checker.is_core_dead_error(500, "backend not initialized") is True
    assert node_checker.should_reconnect_after_health_error(500, "backend not initialized") is False
    assert node_checker.should_reconnect_after_health_error(400, "bad request") is True


@pytest.mark.asyncio
async def test_health_check_waits_when_core_is_still_starting(monkeypatch: pytest.MonkeyPatch):
    """pg-node still has a backend object; another Start would kill that process."""
    node = MagicMock()
    node.requires_hard_reset.return_value = False
    node.get_lifecycle_state = AsyncMock(return_value=None)
    node.update_observed_lifecycle = AsyncMock()
    db_node = SimpleNamespace(id=19, name="starting-core", status=NodeStatus.connected, default_timeout=10)

    _patch_health_check_db(monkeypatch)
    monkeypatch.setattr(
        node_checker,
        "verify_node_backend_health",
        AsyncMock(return_value=(Health.BROKEN, 503, "core is not started yet")),
    )
    reconnect = AsyncMock()
    monkeypatch.setattr(node_checker.node_operator, "connect_single_node", reconnect)

    await node_checker.process_node_health_check(db_node, node)

    reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_connect_node_skips_when_already_healthy(monkeypatch: pytest.MonkeyPatch):
    pg_node = SimpleNamespace(
        get_health=AsyncMock(return_value=Health.HEALTHY),
        get_versions=AsyncMock(return_value=("0.5.4", "26.3.27")),
        start=AsyncMock(),
    )
    db_node = SimpleNamespace(id=3, name="Hetz Tunnel", status=NodeStatus.connected)
    monkeypatch.setattr(node_operation_module.node_manager, "get_node", AsyncMock(return_value=pg_node))
    start_or_attach = AsyncMock()
    monkeypatch.setattr(NodeOperation, "_start_or_attach_node", start_or_attach)

    result = await NodeOperation.connect_node(db_node, object(), [])

    assert result is None
    start_or_attach.assert_not_awaited()
    pg_node.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_force_start_without_stop_first_keeps_core_running(monkeypatch: pytest.MonkeyPatch):
    started = SimpleNamespace(node_version="0.5.5", core_version="26.10.10")
    pg_node = SimpleNamespace(
        get_lifecycle_state=AsyncMock(),
        start=AsyncMock(return_value=started),
        stop=AsyncMock(),
    )
    attach = AsyncMock(return_value=object())
    monkeypatch.setattr(NodeOperation, "_attach_if_running", attach)
    db_node = SimpleNamespace(name="england", keep_alive=60)
    core = SimpleNamespace(type=None, to_str=lambda: "{}", exclude_inbound_tags=[])

    result = await NodeOperation._start_or_attach_node(
        pg_node,
        db_node,
        core,
        [],
        object(),
        force_start=True,
        stop_first=False,
    )

    assert result is started
    attach.assert_not_awaited()
    pg_node.stop.assert_not_awaited()
    pg_node.start.assert_awaited_once()
