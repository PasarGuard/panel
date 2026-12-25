"""bulk_update_node_status: row order, deadlock/timeout retry, and stale-write guard (#1243, #1265)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.db.base import Base
from app.db.crud import node as node_crud_module
from app.db.crud.node import bulk_update_node_status, update_node_status
from app.db.models import CoreConfig, Node, NodeStatus


class _PostgresDeadlock(Exception):
    sqlstate = "40P01"


RETRIABLE_ERRORS = {
    "mysql_1213": OperationalError("statement", {}, OSError(1213, "Deadlock found when trying to get lock")),
    "mysql_1205": OperationalError("statement", {}, OSError(1205, "Lock wait timeout exceeded")),
    "postgresql_40P01": DBAPIError("statement", {}, _PostgresDeadlock("deadlock detected")),
    "sqlite_locked": OperationalError("statement", {}, Exception("database is locked")),
}


class _ConnProxy:
    def __init__(self, inner, on_execute):
        self._inner = inner
        self._on_execute = on_execute

    async def execute(self, stmt, params=None, *args, **kwargs):
        return await self._on_execute(self._inner.execute, stmt, params, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _intercept_bulk_execute(db, on_execute):
    orig_connection = db.connection

    async def wrapped_connection():
        return _ConnProxy(await orig_connection(), on_execute)

    db.connection = wrapped_connection


async def _make_db(tmp_path):
    db_file = tmp_path / "bulk_deadlock.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        poolclass=AsyncAdaptedQueuePool,
        pool_size=2,
        max_overflow=0,
        pool_timeout=2.0,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)
    return engine, session_factory


async def _seed_nodes(session_factory, count: int = 2, status: NodeStatus = NodeStatus.connecting) -> list[int]:
    ids = []
    async with session_factory() as db:
        core = CoreConfig(name="core-1", config={"inbounds": []})
        db.add(core)
        await db.flush()
        for idx in range(1, count + 1):
            node = Node(
                name=f"node-{idx}",
                address=f"127.0.0.{idx}",
                port=62050 + idx,
                api_port=62060 + idx,
                server_ca="test-ca",
                api_key="test-key",
                core_config_id=core.id,
                status=status,
            )
            db.add(node)
            await db.flush()
            ids.append(node.id)
        await db.commit()
    return ids


@pytest.mark.asyncio
async def test_bulk_update_node_status_sorts_by_node_id(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        id1, id2 = await _seed_nodes(session_factory, count=2)
        seen_order = []

        async def spy(orig_execute, stmt, params=None, *args, **kwargs):
            if isinstance(params, list):
                seen_order.append([row["node_id"] for row in params])
            return await orig_execute(stmt, params, *args, **kwargs)

        async with session_factory() as db:
            _intercept_bulk_execute(db, spy)
            applied = await bulk_update_node_status(
                db,
                [
                    {
                        "node_id": id2,
                        "status": NodeStatus.connected,
                        "message": "",
                        "xray_version": "1",
                        "node_version": "2",
                    },
                    {
                        "node_id": id1,
                        "status": NodeStatus.error,
                        "message": "down",
                        "xray_version": "1",
                        "node_version": "2",
                    },
                ],
            )

        assert seen_order == [[id1, id2]]
        assert set(applied) == {id1, id2}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_key", RETRIABLE_ERRORS)
async def test_bulk_update_node_status_retries_and_releases_connection_during_backoff(tmp_path, monkeypatch, error_key):
    engine, session_factory = await _make_db(tmp_path)
    try:
        (node_id,) = await _seed_nodes(session_factory, count=1)
        checkedout_during_sleep = []
        attempts = 0

        async def fake_sleep(delay):
            checkedout_during_sleep.append((delay, engine.pool.checkedout()))

        monkeypatch.setattr(node_crud_module.asyncio, "sleep", fake_sleep)

        async def fail_once(orig_execute, stmt, params=None, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RETRIABLE_ERRORS[error_key]
            return await orig_execute(stmt, params, *args, **kwargs)

        async with session_factory() as db:
            _intercept_bulk_execute(db, fail_once)
            applied = await bulk_update_node_status(
                db,
                [
                    {
                        "node_id": node_id,
                        "status": NodeStatus.connected,
                        "message": "",
                        "xray_version": "1.8.0",
                        "node_version": "0.13.0",
                    }
                ],
            )

        assert attempts == 2
        assert set(applied) == {node_id}
        assert checkedout_during_sleep == [(0.1, 0)]

        async with session_factory() as check_db:
            node = (await check_db.scalars(select(Node).where(Node.id == node_id))).one()
            assert node.status == NodeStatus.connected
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_update_node_status_raises_when_retries_exhausted(tmp_path, monkeypatch):
    engine, session_factory = await _make_db(tmp_path)
    try:
        (node_id,) = await _seed_nodes(session_factory, count=1)
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        monkeypatch.setattr(node_crud_module.asyncio, "sleep", fake_sleep)

        async def always_deadlock(_orig_execute, _stmt, _params=None, *_args, **_kwargs):
            raise RETRIABLE_ERRORS["mysql_1213"]

        async with session_factory() as db:
            _intercept_bulk_execute(db, always_deadlock)
            with pytest.raises(OperationalError):
                await bulk_update_node_status(
                    db,
                    [
                        {
                            "node_id": node_id,
                            "status": NodeStatus.connected,
                            "message": "",
                            "xray_version": "1",
                            "node_version": "2",
                        }
                    ],
                )

        assert len(sleeps) == node_crud_module.DEADLOCK_MAX_RETRIES - 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_update_node_status_retry_does_not_overwrite_concurrent_status_change(tmp_path, monkeypatch):
    engine, session_factory = await _make_db(tmp_path)
    try:
        (node_id,) = await _seed_nodes(session_factory, count=1, status=NodeStatus.connecting)

        attempts = 0
        concurrent_timestamp = None

        async def fake_sleep(_delay):
            nonlocal concurrent_timestamp
            # Another worker connects the node after attempt 1 rolled back on 1205.
            async with session_factory() as other_db:
                live = (await other_db.scalars(select(Node).where(Node.id == node_id))).one()
                updated = await update_node_status(
                    other_db,
                    live,
                    status=NodeStatus.connected,
                    message="fresh connected",
                    xray_version="1.8.24",
                    node_version="0.13.0",
                )
                concurrent_timestamp = updated.last_status_change

        monkeypatch.setattr(node_crud_module.asyncio, "sleep", fake_sleep)

        async def fail_first_1205(orig_execute, stmt, params=None, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RETRIABLE_ERRORS["mysql_1205"]
            return await orig_execute(stmt, params, *args, **kwargs)

        async with session_factory() as db:
            _intercept_bulk_execute(db, fail_first_1205)
            applied = await bulk_update_node_status(
                db,
                [
                    {
                        "node_id": node_id,
                        "status": NodeStatus.error,
                        "message": "stale error",
                        "xray_version": "",
                        "node_version": "",
                    }
                ],
            )

        assert set(applied) == set()
        async with session_factory() as check_db:
            node = (await check_db.scalars(select(Node).where(Node.id == node_id))).one()
            assert node.status == NodeStatus.connected
            assert node.message == "fresh connected"
            assert node.last_status_change == concurrent_timestamp
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_update_node_status_retry_does_not_overwrite_same_status_same_second_update(tmp_path, monkeypatch):
    engine, session_factory = await _make_db(tmp_path)
    try:
        (node_id,) = await _seed_nodes(session_factory, count=1, status=NodeStatus.error)
        same_second = datetime(2026, 12, 24, 7, 33, 55, tzinfo=UTC)

        async with session_factory() as setup_db:
            node = (await setup_db.scalars(select(Node).where(Node.id == node_id))).one()
            node.message = "old error"
            node.last_status_change = same_second
            await setup_db.commit()

        attempts = 0

        async def fake_sleep(_delay):
            # Concurrent worker writes a different error message within the exact same second (MySQL DATETIME).
            async with session_factory() as other_db:
                live = (await other_db.scalars(select(Node).where(Node.id == node_id))).one()
                live.status = NodeStatus.error
                live.message = "newer error"
                live.last_status_change = same_second
                await other_db.commit()

        monkeypatch.setattr(node_crud_module.asyncio, "sleep", fake_sleep)

        async def fail_first(orig_execute, stmt, params=None, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RETRIABLE_ERRORS["mysql_1213"]
            return await orig_execute(stmt, params, *args, **kwargs)

        async with session_factory() as db:
            _intercept_bulk_execute(db, fail_first)
            applied = await bulk_update_node_status(
                db,
                [
                    {
                        "node_id": node_id,
                        "status": NodeStatus.error,
                        "message": "stale error",
                        "xray_version": "",
                        "node_version": "",
                    }
                ],
            )

        assert set(applied) == set()
        async with session_factory() as check_db:
            node = (await check_db.scalars(select(Node).where(Node.id == node_id))).one()
            assert node.status == NodeStatus.error
            assert node.message == "newer error"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_update_node_status_refreshes_timestamp_on_retry(tmp_path, monkeypatch):
    engine, session_factory = await _make_db(tmp_path)
    try:
        (node_id,) = await _seed_nodes(session_factory, count=1, status=NodeStatus.connecting)
        t1 = datetime(2026, 12, 24, 7, 33, 54, tzinfo=UTC)
        t2 = t1 + timedelta(seconds=2)
        times = iter([t1, t2])

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return next(times)

        attempts = 0
        monkeypatch.setattr(node_crud_module, "datetime", FakeDatetime)
        monkeypatch.setattr(node_crud_module.asyncio, "sleep", AsyncMock())

        async def fail_first(orig_execute, stmt, params=None, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RETRIABLE_ERRORS["mysql_1213"]
            return await orig_execute(stmt, params, *args, **kwargs)

        async with session_factory() as db:
            _intercept_bulk_execute(db, fail_first)
            applied = await bulk_update_node_status(
                db,
                [
                    {
                        "node_id": node_id,
                        "status": NodeStatus.connected,
                        "message": "",
                        "xray_version": "1.8.24",
                        "node_version": "0.13.0",
                    }
                ],
            )

        assert set(applied) == {node_id}
        async with session_factory() as check_db:
            node = (await check_db.scalars(select(Node).where(Node.id == node_id))).one()
            assert node.last_status_change.replace(tzinfo=None) == t2.replace(tzinfo=None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_update_node_status_does_not_retry_non_retriable_error(tmp_path, monkeypatch):
    engine, session_factory = await _make_db(tmp_path)
    try:
        (node_id,) = await _seed_nodes(session_factory, count=1)
        sleep_mock = AsyncMock()
        monkeypatch.setattr(node_crud_module.asyncio, "sleep", sleep_mock)

        non_retriable = OperationalError("statement", {}, OSError(1062, "Duplicate entry"))

        async def fail_non_retriable(_orig_execute, _stmt, _params=None, *_args, **_kwargs):
            raise non_retriable

        async with session_factory() as db:
            _intercept_bulk_execute(db, fail_non_retriable)
            with pytest.raises(OperationalError):
                await bulk_update_node_status(
                    db,
                    [
                        {
                            "node_id": node_id,
                            "status": NodeStatus.connected,
                            "message": "",
                            "xray_version": "1",
                            "node_version": "2",
                        }
                    ],
                )

        sleep_mock.assert_not_awaited()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_update_node_status_skips_concurrently_disabled_node(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        id1, id2 = await _seed_nodes(session_factory, count=2, status=NodeStatus.connecting)

        async with session_factory() as disable_db:
            node1 = (await disable_db.scalars(select(Node).where(Node.id == id1))).one()
            node1.status = NodeStatus.disabled
            await disable_db.commit()

        async with session_factory() as db:
            applied = await bulk_update_node_status(
                db,
                [
                    {
                        "node_id": id1,
                        "status": NodeStatus.connected,
                        "message": "",
                        "xray_version": "1.8.24",
                        "node_version": "0.13.0",
                    },
                    {
                        "node_id": id2,
                        "status": NodeStatus.connected,
                        "message": "",
                        "xray_version": "1.8.24",
                        "node_version": "0.13.0",
                    },
                ],
            )

        assert set(applied) == {id2}
        async with session_factory() as check_db:
            rows = {r.id: r for r in (await check_db.scalars(select(Node).where(Node.id.in_([id1, id2])))).all()}
            assert rows[id1].status == NodeStatus.disabled
            assert rows[id2].status == NodeStatus.connected
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_update_node_status_retries_a_locked_first_read(tmp_path, monkeypatch):
    engine, session_factory = await _make_db(tmp_path)
    try:
        (node_id,) = await _seed_nodes(session_factory, count=1)
        async with session_factory() as db:
            real_execute, reads = db.execute, []

            async def execute(*args, **kwargs):
                reads.append(1)
                if len(reads) == 1:
                    raise OperationalError("SELECT", {}, Exception("database is locked"))
                return await real_execute(*args, **kwargs)

            monkeypatch.setattr(db, "execute", execute)
            applied = await bulk_update_node_status(
                db,
                [
                    {
                        "node_id": node_id,
                        "status": NodeStatus.connected,
                        "message": "",
                        "xray_version": "1.8.0",
                        "node_version": "0.1.0",
                    }
                ],
            )
        assert applied == {node_id: NodeStatus.connecting}
    finally:
        await engine.dispose()
