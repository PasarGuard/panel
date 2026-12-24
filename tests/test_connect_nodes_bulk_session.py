"""Bulk connect: pool safety, session isolation, and notification guards (#1243, #1265)."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PasarGuardNodeBridge import Health
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.db.base import Base
from app.db.crud.node import update_node_status
from app.db.models import CoreConfig, CoreType, Node, NodeStatus
from app.jobs import node_checker
from app.models.node import BulkNodeSelection
from app.node.worker import NodeWorkerService
from app.operation import node as node_module
from app.operation.node import NodeOperation


async def _make_pooled_db(tmp_path, *, pool_size: int = 1, pool_timeout: float = 1.0):
    db_file = tmp_path / "bulk_pool.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        poolclass=AsyncAdaptedQueuePool,
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=pool_timeout,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)

    class PooledGetDB:
        def __init__(self):
            self.db = session_factory()

        async def __aenter__(self):
            return self.db

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            if exc_type is not None:
                await self.db.rollback()
            await self.db.close()

    return engine, session_factory, PooledGetDB


async def _seed_nodes(session_factory, specs: list[tuple[str, int, NodeStatus]]) -> list[int]:
    ids = []
    async with session_factory() as db:
        core_map: dict[int, int] = {}
        for core_key in sorted({core_id for _, core_id, _ in specs}):
            core = CoreConfig(name=f"core-{core_key}", config={"inbounds": []})
            db.add(core)
            await db.flush()
            core_map[core_key] = core.id
        for idx, (name, core_key, status) in enumerate(specs, start=1):
            node = Node(
                name=name,
                address=f"127.0.0.{idx}",
                port=62050 + idx,
                api_port=62060 + idx,
                server_ca="test-ca",
                api_key="test-key",
                core_config_id=core_map[core_key],
                status=status,
            )
            db.add(node)
            await db.flush()
            ids.append(node.id)
        await db.commit()
    return ids


@pytest.mark.asyncio
async def test_bulk_connect_writes_status_on_its_own_session(monkeypatch):
    caller_db = object()
    status_db = object()
    sessions_used = []

    class FakeGetDB:
        async def __aenter__(self):
            return status_db

        async def __aexit__(self, *exc_info):
            return False

    async def fake_bulk_update(db, updates):
        sessions_used.append(db)
        return {u["node_id"] for u in updates}

    async def fake_connect_node(self, db_node, core, users, *, force_start=False, stop_first=True):
        return {
            "node_id": db_node.id,
            "status": NodeStatus.connected,
            "message": "",
            "xray_version": "1.8.0",
            "node_version": "0.1.0",
            "old_status": NodeStatus.connected,
        }

    monkeypatch.setattr(node_module, "GetDB", FakeGetDB)
    monkeypatch.setattr(node_module, "bulk_update_node_status", fake_bulk_update)
    monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
    monkeypatch.setattr(
        NodeOperation,
        "_get_core_users_map",
        AsyncMock(return_value=({1: SimpleNamespace(type=CoreType.xray)}, {1: []})),
    )
    monkeypatch.setattr(NodeOperation, "connect_node", fake_connect_node)

    op = object.__new__(NodeOperation)
    node = SimpleNamespace(id=1, name="n1", status=NodeStatus.connected, core_config_id=1)

    await op._connect_nodes_bulk_local(caller_db, [node])

    assert sessions_used == [status_db]


@pytest.mark.asyncio
async def test_initialize_nodes_completes_with_single_connection_pool(tmp_path, monkeypatch):
    engine, session_factory, PooledGetDB = await _make_pooled_db(tmp_path, pool_size=1, pool_timeout=1.0)
    try:
        node_ids = await _seed_nodes(
            session_factory,
            [("xray-1", 1, NodeStatus.connecting), ("mtproto-1", 2, NodeStatus.connecting)],
        )

        bridge = SimpleNamespace(
            get_health=AsyncMock(return_value=Health.HEALTHY),
            get_versions=AsyncMock(return_value=("0.13.0", "1.8.24")),
        )
        cores = {
            1: SimpleNamespace(type=CoreType.xray),
            2: SimpleNamespace(type=CoreType.mtproto),
        }

        monkeypatch.setattr(node_checker, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_checker, "ensure_bridge_memory", AsyncMock())
        monkeypatch.setattr(node_checker, "set_on_leadership_lost", lambda _cb: None)
        monkeypatch.setattr(node_checker, "needs_job_leader", lambda: False)
        monkeypatch.setattr(node_checker, "on_shutdown", lambda _cb: None)
        monkeypatch.setattr(node_checker.scheduler, "add_job", lambda *a, **kw: None)
        monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
        monkeypatch.setattr(node_module.node_manager, "get_node", AsyncMock(return_value=bridge))
        monkeypatch.setattr(node_module.core_manager, "get_cores", AsyncMock(return_value=cores))
        monkeypatch.setattr(node_module.notification, "connect_node", AsyncMock())
        monkeypatch.setattr(node_module.notification, "error_node", AsyncMock())

        op = object.__new__(NodeOperation)
        op._connect_bulk_impl = op._connect_nodes_bulk_local
        monkeypatch.setattr(node_checker, "node_operator", op)

        await node_checker.initialize_nodes()

        async with session_factory() as check_db:
            rows = (await check_db.scalars(select(Node).where(Node.id.in_(node_ids)).order_by(Node.id))).all()
            assert [r.status for r in rows] == [NodeStatus.connected, NodeStatus.connected]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_worker_connect_nodes_bulk_completes_with_single_connection_pool(tmp_path, monkeypatch):
    engine, session_factory, PooledGetDB = await _make_pooled_db(tmp_path, pool_size=1, pool_timeout=1.0)
    try:
        node_ids = await _seed_nodes(session_factory, [("xray-worker", 1, NodeStatus.connecting)])

        bridge = SimpleNamespace(
            get_health=AsyncMock(return_value=Health.HEALTHY),
            get_versions=AsyncMock(return_value=("0.13.0", "1.8.24")),
        )

        from app.node import worker as worker_module

        monkeypatch.setattr(worker_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(worker_module.core_manager, "_reload_from_cache", AsyncMock())
        monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
        monkeypatch.setattr(node_module.node_manager, "get_node", AsyncMock(return_value=bridge))
        monkeypatch.setattr(
            node_module.core_manager,
            "get_cores",
            AsyncMock(return_value={1: SimpleNamespace(type=CoreType.xray)}),
        )
        monkeypatch.setattr(node_module.notification, "connect_node", AsyncMock())
        monkeypatch.setattr(node_module.notification, "error_node", AsyncMock())

        op = object.__new__(NodeOperation)
        op._connect_bulk_impl = op._connect_nodes_bulk_local
        service = SimpleNamespace(_node_operator=op)

        await NodeWorkerService._connect_nodes_bulk(service, {"node_ids": node_ids, "force_start": False})

        async with session_factory() as check_db:
            node = (await check_db.scalars(select(Node).where(Node.id == node_ids[0]))).one()
            assert node.status == NodeStatus.connected
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_bulk_connect_callers_do_not_saturate_pool(tmp_path, monkeypatch):
    pool_size = 4
    engine, session_factory, PooledGetDB = await _make_pooled_db(tmp_path, pool_size=pool_size, pool_timeout=1.0)
    try:
        node_ids = await _seed_nodes(
            session_factory,
            [(f"n-{i}", 1, NodeStatus.connecting) for i in range(pool_size)],
        )

        barrier = asyncio.Barrier(pool_size)
        checkedout_at_barrier = []

        async def get_versions():
            await barrier.wait()
            checkedout_at_barrier.append(engine.pool.checkedout())
            return ("0.13.0", "1.8.24")

        bridge = SimpleNamespace(
            get_health=AsyncMock(return_value=Health.HEALTHY),
            get_versions=AsyncMock(side_effect=get_versions),
        )

        from app.node import worker as worker_module

        monkeypatch.setattr(worker_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(worker_module.core_manager, "_reload_from_cache", AsyncMock())
        monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
        monkeypatch.setattr(node_module.node_manager, "get_node", AsyncMock(return_value=bridge))
        monkeypatch.setattr(
            node_module.core_manager,
            "get_cores",
            AsyncMock(return_value={1: SimpleNamespace(type=CoreType.xray)}),
        )
        monkeypatch.setattr(node_module.notification, "connect_node", AsyncMock())
        monkeypatch.setattr(node_module.notification, "error_node", AsyncMock())

        op = object.__new__(NodeOperation)
        op._connect_bulk_impl = op._connect_nodes_bulk_local
        service = SimpleNamespace(_node_operator=op)

        await asyncio.gather(
            *[
                NodeWorkerService._connect_nodes_bulk(service, {"node_ids": [nid], "force_start": False})
                for nid in node_ids
            ]
        )

        assert checkedout_at_barrier == [0] * pool_size
        async with session_factory() as check_db:
            rows = (await check_db.scalars(select(Node).where(Node.id.in_(node_ids)).order_by(Node.id))).all()
            assert [r.status for r in rows] == [NodeStatus.connected] * pool_size
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_restart_nodes_releases_read_session_before_status_write(tmp_path, monkeypatch):
    engine, session_factory, PooledGetDB = await _make_pooled_db(tmp_path, pool_size=1, pool_timeout=1.0)
    try:
        node_ids = await _seed_nodes(session_factory, [("restart-1", 1, NodeStatus.connecting)])

        async def fake_connect_node(db_node, core, users, *, force_start=False, stop_first=True):
            assert engine.pool.checkedout() == 0
            return {
                "node_id": db_node.id,
                "status": NodeStatus.connected,
                "message": "",
                "xray_version": "1.8.24",
                "node_version": "0.13.0",
                "old_status": db_node.status,
            }

        monkeypatch.setattr(node_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
        monkeypatch.setattr(
            node_module.core_manager,
            "get_cores",
            AsyncMock(return_value={1: SimpleNamespace(type=CoreType.xray)}),
        )
        monkeypatch.setattr(NodeOperation, "connect_node", staticmethod(fake_connect_node))
        monkeypatch.setattr(node_module.notification, "connect_node", AsyncMock())
        monkeypatch.setattr(node_module.notification, "error_node", AsyncMock())

        op = object.__new__(NodeOperation)
        op._connect_bulk_impl = op._connect_nodes_bulk_local
        admin = SimpleNamespace(username="admin")

        async with PooledGetDB() as db:
            resp = await op.bulk_restart_nodes(db, BulkNodeSelection(ids=node_ids), admin)

        assert resp.nodes == ["restart-1"]
        assert resp.count == 1
        async with session_factory() as check_db:
            node = (await check_db.scalars(select(Node).where(Node.id == node_ids[0]))).one()
            assert node.status == NodeStatus.connected
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_connect_skips_notifications_for_superseded_rows(tmp_path, monkeypatch):
    engine, session_factory, PooledGetDB = await _make_pooled_db(tmp_path, pool_size=2, pool_timeout=2.0)
    try:
        node_ids = await _seed_nodes(
            session_factory,
            [("superseded-node", 1, NodeStatus.connecting), ("updated-node", 1, NodeStatus.connecting)],
        )
        superseded_id, updated_id = node_ids

        async with session_factory() as read_db:
            nodes = (await read_db.scalars(select(Node).where(Node.id.in_(node_ids)).order_by(Node.id))).all()

        async def fake_connect_node(db_node, core, users, *, force_start=False, stop_first=True):
            if db_node.id == superseded_id:
                # Another worker commits a newer status before bulk_update_node_status runs.
                async with session_factory() as other_db:
                    live = (await other_db.scalars(select(Node).where(Node.id == superseded_id))).one()
                    await update_node_status(
                        other_db,
                        live,
                        status=NodeStatus.connected,
                        message="connected elsewhere",
                        xray_version="1.8.24",
                        node_version="0.13.0",
                    )
                return {
                    "node_id": db_node.id,
                    "status": NodeStatus.error,
                    "message": "stale timeout",
                    "xray_version": "",
                    "node_version": "",
                    "old_status": db_node.status,
                }
            return {
                "node_id": db_node.id,
                "status": NodeStatus.connected,
                "message": "",
                "xray_version": "1.8.24",
                "node_version": "0.13.0",
                "old_status": db_node.status,
            }

        connect_notif = AsyncMock()
        error_notif = AsyncMock()

        monkeypatch.setattr(node_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
        monkeypatch.setattr(
            node_module.core_manager,
            "get_cores",
            AsyncMock(return_value={1: SimpleNamespace(type=CoreType.xray)}),
        )
        monkeypatch.setattr(NodeOperation, "connect_node", staticmethod(fake_connect_node))
        monkeypatch.setattr(node_module.notification, "connect_node", connect_notif)
        monkeypatch.setattr(node_module.notification, "error_node", error_notif)

        op = object.__new__(NodeOperation)
        await op._connect_nodes_bulk_local(None, nodes)
        await asyncio.sleep(0)

        async with session_factory() as check_db:
            rows = {r.id: r for r in (await check_db.scalars(select(Node).where(Node.id.in_(node_ids)))).all()}
            assert rows[superseded_id].status == NodeStatus.connected
            assert rows[superseded_id].message == "connected elsewhere"
            assert rows[updated_id].status == NodeStatus.connected

        assert [call.args[0].id for call in connect_notif.call_args_list] == [updated_id]
        error_notif.assert_not_called()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_connect_preserves_core_apply_error_after_routine_version_refresh(tmp_path, monkeypatch):
    engine, session_factory, PooledGetDB = await _make_pooled_db(tmp_path, pool_size=2, pool_timeout=2.0)
    try:
        (node_id,) = await _seed_nodes(session_factory, [("core-apply-node", 1, NodeStatus.connected)])
        initial_ts = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

        async with session_factory() as setup_db:
            live = (await setup_db.scalars(select(Node).where(Node.id == node_id))).one()
            live.xray_version = "1.8.0"
            live.node_version = "0.5.0"
            live.message = ""
            live.last_status_change = initial_ts
            await setup_db.commit()

        async with session_factory() as read_db:
            nodes = (await read_db.scalars(select(Node).where(Node.id == node_id))).all()

        async def fake_connect_node(db_node, core, users, *, force_start=False, stop_first=True):
            # Health leader runs a routine version refresh without changing status or last_status_change.
            async with session_factory() as other_db:
                live = (await other_db.scalars(select(Node).where(Node.id == node_id))).one()
                live.node_version = "0.5.1"
                await other_db.commit()
            return {
                "node_id": db_node.id,
                "status": NodeStatus.error,
                "message": "node version too old for classic shadowsocks",
                "xray_version": "",
                "node_version": "",
                "old_status": db_node.status,
            }

        error_notif = AsyncMock()
        monkeypatch.setattr(node_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
        monkeypatch.setattr(
            node_module.core_manager,
            "get_cores",
            AsyncMock(return_value={1: SimpleNamespace(type=CoreType.xray)}),
        )
        monkeypatch.setattr(NodeOperation, "connect_node", staticmethod(fake_connect_node))
        monkeypatch.setattr(node_module.notification, "connect_node", AsyncMock())
        monkeypatch.setattr(node_module.notification, "error_node", error_notif)

        op = object.__new__(NodeOperation)
        await op._connect_nodes_bulk_local(None, nodes, force_start=True)
        await asyncio.sleep(0)

        async with session_factory() as check_db:
            row = (await check_db.scalars(select(Node).where(Node.id == node_id))).one()
            assert row.status == NodeStatus.error
            assert row.message == "node version too old for classic shadowsocks"

        assert [call.args[0].id for call in error_notif.call_args_list] == [node_id]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("live_health", "expected_status", "expect_connect_notif"),
    [
        (Health.HEALTHY, NodeStatus.connected, True),
        (Health.BROKEN, NodeStatus.error, False),
    ],
)
async def test_bulk_connect_reconciles_skipped_success_after_in_flight_health_error(
    tmp_path, monkeypatch, live_health, expected_status, expect_connect_notif
):
    engine, session_factory, PooledGetDB = await _make_pooled_db(tmp_path, pool_size=1, pool_timeout=1.0)
    try:
        (node_id,) = await _seed_nodes(session_factory, [("reconcile-node", 1, NodeStatus.error)])
        t0 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

        async with session_factory() as setup_db:
            live = (await setup_db.scalars(select(Node).where(Node.id == node_id))).one()
            live.message = "old error"
            live.last_status_change = t0
            await setup_db.commit()

        async with session_factory() as read_db:
            nodes = (await read_db.scalars(select(Node).where(Node.id == node_id))).all()

        async def fake_connect_node(db_node, core, users, *, force_start=False, stop_first=True):
            # Health check updates error message/timestamp while Start is still running.
            async with session_factory() as other_db:
                live = (await other_db.scalars(select(Node).where(Node.id == node_id))).one()
                await update_node_status(other_db, live, status=NodeStatus.error, message="probe failed during start")
            return {
                "node_id": db_node.id,
                "status": NodeStatus.connected,
                "message": "",
                "xray_version": "1.8.24",
                "node_version": "0.13.0",
                "old_status": db_node.status,
            }

        bridge = SimpleNamespace(
            get_health=AsyncMock(return_value=live_health),
            get_versions=AsyncMock(return_value=("0.13.0", "1.8.24")),
        )
        connect_notif = AsyncMock()

        monkeypatch.setattr(node_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
        monkeypatch.setattr(node_module.node_manager, "get_node", AsyncMock(return_value=bridge))
        monkeypatch.setattr(
            node_module.core_manager,
            "get_cores",
            AsyncMock(return_value={1: SimpleNamespace(type=CoreType.xray)}),
        )
        monkeypatch.setattr(NodeOperation, "connect_node", staticmethod(fake_connect_node))
        monkeypatch.setattr(node_module.notification, "connect_node", connect_notif)
        monkeypatch.setattr(node_module.notification, "error_node", AsyncMock())

        op = object.__new__(NodeOperation)
        await op._connect_nodes_bulk_local(None, nodes)
        await asyncio.sleep(0)

        async with session_factory() as check_db:
            row = (await check_db.scalars(select(Node).where(Node.id == node_id))).one()
            assert row.status == expected_status

        if expect_connect_notif:
            assert [call.args[0].id for call in connect_notif.call_args_list] == [node_id]
        else:
            connect_notif.assert_not_called()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_connect_reconcile_preserves_newer_error_committed_during_health_probe(tmp_path, monkeypatch):
    engine, session_factory, PooledGetDB = await _make_pooled_db(tmp_path, pool_size=1, pool_timeout=1.0)
    try:
        (node_id,) = await _seed_nodes(session_factory, [("reconcile-race-node", 1, NodeStatus.error)])
        t0 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

        async with session_factory() as setup_db:
            live = (await setup_db.scalars(select(Node).where(Node.id == node_id))).one()
            live.message = "old error"
            live.last_status_change = t0
            await setup_db.commit()

        async with session_factory() as read_db:
            nodes = (await read_db.scalars(select(Node).where(Node.id == node_id))).all()

        async def fake_connect_node(db_node, core, users, *, force_start=False, stop_first=True):
            async with session_factory() as other_db:
                live = (await other_db.scalars(select(Node).where(Node.id == node_id))).one()
                await update_node_status(other_db, live, status=NodeStatus.error, message="probe failed during start")
            return {
                "node_id": db_node.id,
                "status": NodeStatus.connected,
                "message": "",
                "xray_version": "1.8.24",
                "node_version": "0.13.0",
                "old_status": db_node.status,
            }

        async def racing_get_health():
            # Another health check commits a newer error while reconciliation's health probe is in flight.
            async with session_factory() as other_db:
                live = (await other_db.scalars(select(Node).where(Node.id == node_id))).one()
                await update_node_status(
                    other_db, live, status=NodeStatus.error, message="newer probe failed during reconcile"
                )
            return Health.HEALTHY

        bridge = SimpleNamespace(
            get_health=AsyncMock(side_effect=racing_get_health),
            get_versions=AsyncMock(return_value=("0.13.0", "1.8.24")),
        )
        connect_notif = AsyncMock()

        monkeypatch.setattr(node_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
        monkeypatch.setattr(node_module.node_manager, "get_node", AsyncMock(return_value=bridge))
        monkeypatch.setattr(
            node_module.core_manager,
            "get_cores",
            AsyncMock(return_value={1: SimpleNamespace(type=CoreType.xray)}),
        )
        monkeypatch.setattr(NodeOperation, "connect_node", staticmethod(fake_connect_node))
        monkeypatch.setattr(node_module.notification, "connect_node", connect_notif)
        monkeypatch.setattr(node_module.notification, "error_node", AsyncMock())

        op = object.__new__(NodeOperation)
        await op._connect_nodes_bulk_local(None, nodes)
        await asyncio.sleep(0)

        async with session_factory() as check_db:
            row = (await check_db.scalars(select(Node).where(Node.id == node_id))).one()
            assert row.status == NodeStatus.error
            assert row.message == "newer probe failed during reconcile"

        connect_notif.assert_not_called()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_connect_reconcile_skips_node_reopened_as_connecting_by_modify(tmp_path, monkeypatch):
    engine, session_factory, PooledGetDB = await _make_pooled_db(tmp_path, pool_size=1, pool_timeout=1.0)
    try:
        (node_id,) = await _seed_nodes(session_factory, [("modified-node", 1, NodeStatus.error)])
        t0 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

        async with session_factory() as setup_db:
            live = (await setup_db.scalars(select(Node).where(Node.id == node_id))).one()
            live.message = "old error"
            live.last_status_change = t0
            await setup_db.commit()

        async with session_factory() as read_db:
            nodes = (await read_db.scalars(select(Node).where(Node.id == node_id))).all()

        async def fake_connect_node(db_node, core, users, *, force_start=False, stop_first=True):
            # Concurrent modify_node resets status to connecting before replacing the bridge.
            async with session_factory() as other_db:
                live = (await other_db.scalars(select(Node).where(Node.id == node_id))).one()
                live.address = "10.0.0.99"
                live.status = NodeStatus.connecting
                live.message = None
                await other_db.commit()
            return {
                "node_id": db_node.id,
                "status": NodeStatus.connected,
                "message": "",
                "xray_version": "1.8.24",
                "node_version": "0.13.0",
                "old_status": db_node.status,
            }

        old_bridge = SimpleNamespace(
            get_health=AsyncMock(return_value=Health.HEALTHY),
            get_versions=AsyncMock(return_value=("0.13.0", "1.8.24")),
        )
        connect_notif = AsyncMock()

        monkeypatch.setattr(node_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
        monkeypatch.setattr(node_module.node_manager, "get_node", AsyncMock(return_value=old_bridge))
        monkeypatch.setattr(
            node_module.core_manager,
            "get_cores",
            AsyncMock(return_value={1: SimpleNamespace(type=CoreType.xray)}),
        )
        monkeypatch.setattr(NodeOperation, "connect_node", staticmethod(fake_connect_node))
        monkeypatch.setattr(node_module.notification, "connect_node", connect_notif)
        monkeypatch.setattr(node_module.notification, "error_node", AsyncMock())

        op = object.__new__(NodeOperation)
        await op._connect_nodes_bulk_local(None, nodes)
        await asyncio.sleep(0)

        async with session_factory() as check_db:
            row = (await check_db.scalars(select(Node).where(Node.id == node_id))).one()
            assert row.status == NodeStatus.connecting
            assert row.address == "10.0.0.99"

        connect_notif.assert_not_called()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_connect_reconcile_skips_when_bridge_instance_replaced_during_probe(tmp_path, monkeypatch):
    engine, session_factory, PooledGetDB = await _make_pooled_db(tmp_path, pool_size=1, pool_timeout=1.0)
    try:
        (node_id,) = await _seed_nodes(session_factory, [("bridge-swap-node", 1, NodeStatus.error)])
        t0 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

        async with session_factory() as setup_db:
            live = (await setup_db.scalars(select(Node).where(Node.id == node_id))).one()
            live.message = "old error"
            live.last_status_change = t0
            await setup_db.commit()

        async with session_factory() as read_db:
            nodes = (await read_db.scalars(select(Node).where(Node.id == node_id))).all()

        async def fake_connect_node(db_node, core, users, *, force_start=False, stop_first=True):
            async with session_factory() as other_db:
                live = (await other_db.scalars(select(Node).where(Node.id == node_id))).one()
                await update_node_status(other_db, live, status=NodeStatus.error, message="probe failed during start")
            return {
                "node_id": db_node.id,
                "status": NodeStatus.connected,
                "message": "",
                "xray_version": "1.8.24",
                "node_version": "0.13.0",
                "old_status": db_node.status,
            }

        new_bridge = SimpleNamespace(
            get_health=AsyncMock(return_value=Health.BROKEN),
            get_versions=AsyncMock(return_value=("", "")),
        )
        active_bridge = {"current": None}

        async def swap_during_health():
            active_bridge["current"] = new_bridge
            return Health.HEALTHY

        old_bridge = SimpleNamespace(
            get_health=AsyncMock(side_effect=swap_during_health),
            get_versions=AsyncMock(return_value=("0.13.0", "1.8.24")),
        )
        active_bridge["current"] = old_bridge
        connect_notif = AsyncMock()

        monkeypatch.setattr(node_module, "GetDB", PooledGetDB)
        monkeypatch.setattr(node_module.node_manager, "update_node", AsyncMock())
        monkeypatch.setattr(
            node_module.node_manager,
            "get_node",
            AsyncMock(side_effect=lambda _node_id: active_bridge["current"]),
        )
        monkeypatch.setattr(
            node_module.core_manager,
            "get_cores",
            AsyncMock(return_value={1: SimpleNamespace(type=CoreType.xray)}),
        )
        monkeypatch.setattr(NodeOperation, "connect_node", staticmethod(fake_connect_node))
        monkeypatch.setattr(node_module.notification, "connect_node", connect_notif)
        monkeypatch.setattr(node_module.notification, "error_node", AsyncMock())

        op = object.__new__(NodeOperation)
        await op._connect_nodes_bulk_local(None, nodes)
        await asyncio.sleep(0)

        async with session_factory() as check_db:
            row = (await check_db.scalars(select(Node).where(Node.id == node_id))).one()
            assert row.status == NodeStatus.error
            assert row.message == "probe failed during start"

        connect_notif.assert_not_called()
    finally:
        await engine.dispose()
