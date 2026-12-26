"""The job leader catches a core up that this panel only attached to (#1285)."""

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PasarGuardNodeBridge import Health, NodeAPIError

from app.db.models import CoreType, NodeStatus
from app.jobs import node_refresh as module
from app.jobs.node_refresh import NodeRefresh
from app.node import NodeManager, UserSyncPreemptedError
from app.node.bridge import supports_live_full_sync
from app.operation import node as node_operation
from app.operation.node import NodeOperation


class _DB:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _nodes(*statuses):
    return [SimpleNamespace(id=index, name=f"n{index}", status=status) for index, status in enumerate(statuses, 1)]


@pytest.fixture
def stand(monkeypatch):
    """The refresh with a node manager that has every node attached; returns it with the recorded calls."""
    calls, nodes = [], {}

    async def refresh_running_core(db_node, node, *, with_config):
        calls.append((db_node.id, with_config))
        return True

    async def get_node_by_id(db, node_id, **_):
        return nodes.get(node_id)

    monkeypatch.setattr(module, "GetDB", _DB)
    monkeypatch.setattr(module, "get_node_by_id", get_node_by_id)
    monkeypatch.setattr(module, "needs_shared_bridge_memory", lambda: True)
    bridge = SimpleNamespace(get_health=AsyncMock(return_value=Health.HEALTHY))
    monkeypatch.setattr(module.node_manager, "get_node", AsyncMock(return_value=bridge))
    monkeypatch.setattr(NodeOperation, "refresh_running_core", staticmethod(refresh_running_core))
    monkeypatch.setattr(module, "_starts_with_panel", lambda: True)
    leading = SimpleNamespace(now=True)
    monkeypatch.setattr(module, "_is_leader", lambda: leading.now)
    refresh = NodeRefresh()

    async def run(*statuses, leader=True):
        leading.now = leader
        db_nodes = _nodes(*statuses)
        nodes.clear()
        nodes.update({node.id: node for node in db_nodes})
        refresh.schedule(db_nodes)
        if refresh._task is not None:
            await refresh._task
        done, calls[:] = sorted(calls), []
        return done

    return SimpleNamespace(refresh=refresh, leading=leading, run=run, calls=calls, bridge=bridge)


CONNECTED, ERROR = NodeStatus.connected, NodeStatus.error


async def test_only_the_leader_refreshes_every_node_once_after_the_start(stand):
    assert await stand.run(CONNECTED, CONNECTED, leader=False) == []
    assert await stand.run(CONNECTED, CONNECTED) == [(1, True), (2, True)]
    assert await stand.run(CONNECTED, CONNECTED) == []


async def test_the_leader_did_it_long_ago(stand):
    # A worker from the start of the panel that becomes leader much later
    assert await stand.run(CONNECTED, leader=False) == []
    stand.refresh._due_since[1] -= module.HANDOVER_SECONDS + 1
    assert await stand.run(CONNECTED, leader=False) == []
    assert await stand.run(CONNECTED) == []


async def test_a_worker_that_replaces_another_does_not_apply_configs(stand, monkeypatch):
    monkeypatch.setattr(module, "_starts_with_panel", lambda: False)
    stand.refresh.__init__()
    assert await stand.run(CONNECTED) == []


@pytest.mark.parametrize(("age", "with_panel"), [(5, True), (module.PANEL_START_SECONDS + 5, False)])
def test_the_supervisor_tells_a_panel_start_from_a_new_worker(monkeypatch, age, with_panel):
    parent = SimpleNamespace(create_time=lambda: module.time.time() - age)
    monkeypatch.setattr(module.psutil, "Process", lambda pid: parent)
    assert module._starts_with_panel() is with_panel


async def test_unfinished_work_survives_a_loss_of_the_leadership(stand, monkeypatch):
    refresh_running_core = NodeOperation.refresh_running_core
    monkeypatch.setattr(NodeOperation, "refresh_running_core", AsyncMock(side_effect=NodeAPIError(500, "no")))
    await stand.run(CONNECTED)
    monkeypatch.setattr(NodeOperation, "refresh_running_core", staticmethod(refresh_running_core))
    stand.refresh._not_before.clear()
    assert await stand.run(CONNECTED, leader=False) == []
    assert await stand.run(CONNECTED) == [(1, True)]


async def test_leadership_is_checked_again_before_each_node(stand, monkeypatch):
    done = []

    async def lose_it(db_node, node, *, with_config):
        done.append(db_node.id)
        stand.leading.now = False
        return True

    monkeypatch.setattr(module, "CONCURRENCY", 1)
    monkeypatch.setattr(NodeOperation, "refresh_running_core", staticmethod(lose_it))
    await stand.run(CONNECTED, CONNECTED)
    assert done == [1]
    assert stand.refresh._due == {2: True}


async def test_node_that_was_down_gets_the_config_when_it_is_back(stand):
    await stand.run(CONNECTED, CONNECTED)
    stand.refresh._done_at.clear()
    assert await stand.run(CONNECTED, ERROR) == []
    # The leadership can change while the node is down, or right after it is back
    assert await stand.run(CONNECTED, ERROR, leader=False) == []
    assert await stand.run(CONNECTED, CONNECTED, leader=False) == []
    assert await stand.run(CONNECTED, CONNECTED) == [(2, True)]
    # A link that comes and goes waits for the interval
    await stand.run(CONNECTED, ERROR)
    assert await stand.run(CONNECTED, CONNECTED) == []
    stand.refresh._not_before.clear()
    assert await stand.run(CONNECTED, CONNECTED) == [(2, True)]


async def test_lost_updates_send_the_users_only_and_wait_for_a_leader(stand):
    await stand.run(CONNECTED)
    stand.refresh._done_at[1] -= module.REQUEST_INTERVAL
    stand.refresh.request_users()
    assert await stand.run(CONNECTED, leader=False) == []
    assert await stand.run(CONNECTED) == [(1, False)]
    assert await stand.run(CONNECTED) == []


async def test_failed_refresh_is_tried_again_later(stand, monkeypatch):
    failing = AsyncMock(side_effect=NodeAPIError(500, "no"))
    monkeypatch.setattr(NodeOperation, "refresh_running_core", failing)
    await stand.run(CONNECTED)
    await stand.run(CONNECTED)
    assert failing.await_count == 1
    stand.refresh._not_before.clear()
    await stand.run(CONNECTED)
    assert failing.await_count == 2
    assert failing.await_args.kwargs == {"with_config": True}


async def test_single_worker_leaves_the_config_to_its_own_start(stand, monkeypatch):
    monkeypatch.setattr(module, "needs_shared_bridge_memory", lambda: False)
    assert await stand.run(CONNECTED) == []


def _running_node(monkeypatch, *, version="0.6.0", start=None):
    order = []

    @contextlib.asynccontextmanager
    async def fence():
        order.append("fence")
        try:
            yield SimpleNamespace(check=lambda: order.append("check"))
        finally:
            order.append("released")

    async def users():
        order.append("users")
        return ["all users"]

    core = SimpleNamespace(type=CoreType.xray, to_str=lambda: "assigned", exclude_inbound_tags=["x"])
    monkeypatch.setattr(
        NodeOperation, "_get_core_users_map", staticmethod(AsyncMock(return_value=({1: core}, {1: users})))
    )
    monkeypatch.setattr(node_operation.core_manager, "get_cores", AsyncMock(return_value={1: core}))
    db_node = SimpleNamespace(
        id=5, name="n", core_config_id=None, keep_alive=60, default_timeout=10, status=NodeStatus.connected
    )
    monkeypatch.setattr(node_operation, "GetDB", _DB)
    monkeypatch.setattr(node_operation, "get_node_by_id", AsyncMock(return_value=db_node))
    node = SimpleNamespace(
        node_version=AsyncMock(return_value=version),
        get_extra=AsyncMock(return_value={"core_config_id": 1}),
        full_sync_fence=fence,
        capture_queued_work=AsyncMock(side_effect=lambda: order.append("capture") or ["claimed"]),
        release_queued_work=AsyncMock(side_effect=lambda captured: order.append(f"release {captured}")),
        retire_queued_work=AsyncMock(),
        start=start or AsyncMock(side_effect=lambda **_: order.append("start")),
        stop=AsyncMock(side_effect=lambda: order.append("stop")),
        set_health=AsyncMock(),
        sync_users=AsyncMock(),
    )
    manager = NodeManager()
    manager._nodes[db_node.id] = node
    monkeypatch.setattr(node_operation, "node_manager", manager)
    return db_node, node, order


async def test_refresh_sends_a_start_inside_the_fence_and_never_a_stop(monkeypatch):
    db_node, node, order = _running_node(monkeypatch)
    assert await NodeOperation.refresh_running_core(db_node, node, with_config=True)
    release = "release ['claimed']"
    assert order == ["fence", "capture", "users", "check", "start", "check", release, "released"]
    sent = node.start.await_args.kwargs
    assert (sent["config"], sent["users"], sent["exclude_inbounds"]) == ("assigned", ["all users"], ["x"])
    node.stop.assert_not_awaited()
    assert db_node.id not in NodeOperation._in_flight_connects


async def test_refresh_leaves_older_nodes_alone(monkeypatch):
    db_node, node, order = _running_node(monkeypatch, version="0.5.7")
    for with_config in (True, False):
        assert await NodeOperation.refresh_running_core(db_node, node, with_config=with_config)
    assert order == []


async def test_refresh_never_replaces_a_core_that_cannot_be_loaded(monkeypatch):
    db_node, node, order = _running_node(monkeypatch)
    monkeypatch.setattr(node_operation.core_manager, "get_cores", AsyncMock(return_value={}))
    for with_config in (True, False):
        assert await NodeOperation.refresh_running_core(db_node, node, with_config=with_config)
    assert order == []


async def test_users_only_refresh_uses_the_full_sync(monkeypatch):
    db_node, node, _ = _running_node(monkeypatch)
    assert await NodeOperation.refresh_running_core(db_node, node, with_config=False)
    node.sync_users.assert_awaited_once_with(["all users"], flush_pending=False)
    node.start.assert_not_awaited()


@pytest.mark.parametrize("with_config", [True, False])
async def test_nothing_is_sent_to_a_changed_connection_or_core(monkeypatch, with_config):
    db_node, node, order = _running_node(monkeypatch)
    node_operation.node_manager._nodes[db_node.id] = object()
    assert not await NodeOperation.refresh_running_core(db_node, node, with_config=with_config)
    node_operation.node_manager._nodes[db_node.id] = node
    node.get_extra.return_value = {"core_config_id": 2}
    assert not await NodeOperation.refresh_running_core(db_node, node, with_config=with_config)
    assert order == []
    node.sync_users.assert_not_awaited()


async def test_disabling_the_node_cancels_the_refresh_and_stops_the_core(monkeypatch):
    started = asyncio.Event()

    async def hang(**_):
        started.set()
        await asyncio.Event().wait()

    db_node, node, order = _running_node(monkeypatch, start=AsyncMock(side_effect=hang))
    refresh = asyncio.create_task(NodeOperation.refresh_running_core(db_node, node, with_config=True))
    await started.wait()
    db_node.status = NodeStatus.disabled
    await asyncio.wait_for(node_operation.node_manager.remove_node(db_node.id), 2)
    with pytest.raises(UserSyncPreemptedError):
        await refresh
    # Stopped once the Start let go of the node, and the claimed updates are given back
    assert order[-3:] == ["stop", "release ['claimed']", "released"]
    assert db_node.id not in NodeOperation._in_flight_connects


async def test_core_is_stopped_when_another_worker_disabled_the_node_during_the_start(monkeypatch):
    db_node, node, order = _running_node(monkeypatch)

    async def start(**_):
        db_node.status = NodeStatus.disabled

    node.start = start
    assert await NodeOperation.refresh_running_core(db_node, node, with_config=True)
    assert "stop" in order


async def test_timed_out_refresh_keeps_the_attachment(monkeypatch):
    attach = AsyncMock()
    monkeypatch.setattr(NodeOperation, "_attach_if_running", staticmethod(attach))
    db_node, node, _ = _running_node(monkeypatch, start=AsyncMock(side_effect=NodeAPIError(-1, "Request timed out")))
    with pytest.raises(NodeAPIError):
        await NodeOperation.refresh_running_core(db_node, node, with_config=True)
    attach.assert_awaited_once()
    node.release_queued_work.assert_awaited_once_with(["claimed"])
    assert db_node.id not in NodeOperation._in_flight_connects


@pytest.mark.parametrize(("version", "supported"), [("0.5.7", False), ("0.5.8", True), ("0.6.0", True), ("", False)])
def test_live_full_sync_versions(version, supported):
    assert supports_live_full_sync(version) is supported


async def test_no_second_task_while_one_runs(stand, monkeypatch):
    release = asyncio.Event()

    async def slow(*_, **__):
        await release.wait()
        return True

    monkeypatch.setattr(NodeOperation, "refresh_running_core", staticmethod(slow))
    nodes = _nodes(CONNECTED)
    monkeypatch.setattr(module, "get_node_by_id", AsyncMock(return_value=nodes[0]))
    stand.refresh.schedule(nodes)
    task = stand.refresh._task
    await asyncio.sleep(0)
    stand.refresh.request_users()
    stand.refresh.schedule(nodes)
    assert stand.refresh._task is task
    release.set()
    await task
    await stand.refresh.stop()


@pytest.mark.parametrize("with_config", [True, False])
async def test_nothing_is_sent_when_another_worker_changed_the_core_meanwhile(monkeypatch, with_config):
    db_node, node, _ = _running_node(monkeypatch)
    # This worker has not heard of it yet: its copy of the node and the connection still name the old core
    changed = SimpleNamespace(**{**vars(db_node), "core_config_id": 2})
    monkeypatch.setattr(node_operation, "get_node_by_id", AsyncMock(return_value=changed))
    with pytest.raises(UserSyncPreemptedError):
        await NodeOperation.refresh_running_core(db_node, node, with_config=with_config)
    node.start.assert_not_awaited()
    node.sync_users.assert_not_awaited()
