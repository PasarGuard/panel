"""Tests for DB query overhead, session lifetime, and worker DB usage on #1195 routes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from PasarGuardNodeBridge import NodeAPIError
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.db import base
from app.db.crud.api_key import hash_api_key
from app.db.models import (
    Admin,
    AdminRole,
    AdminStatus,
    APIKey,
    APIKeyStatus,
    Group,
    User,
    UserStatus,
    UserUsageResetLogs,
)
from app.node import worker as worker_module
from app.node.worker import NodeWorkerService
from app.operation import OperatorType
from app.operation.node import NodeOperation
from tests.api import TestSession, app, client, engine
from tests.api.helpers import auth_headers, create_user, unique_name

ALL_NODES_IPS = "/api/node/online_stats/{user_id}/ip"
NODE_STATS = "/api/node/{node_id}/online_stats/{user_id}"
NODE_IPS = "/api/node/{node_id}/online_stats/{user_id}/ip"
ROUTES = [ALL_NODES_IPS, NODE_STATS, NODE_IPS]


def _make_node(stats: int = 2, ips: dict[str, int] | None = None):
    return SimpleNamespace(
        get_user_online_stats=AsyncMock(return_value=SimpleNamespace(value=stats)),
        get_user_online_ip_list=AsyncMock(return_value=SimpleNamespace(ips=ips if ips is not None else {"1.2.3.4": 2})),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "arguments"),
    [
        ("_get_user_online_stats_local", {"node_id": 7}),
        ("_get_user_ip_list_local", {"node_id": 7}),
        ("_get_user_ip_list_all_local", {}),
    ],
)
async def test_local_user_lookups_take_no_db_and_run_no_queries(method_name, arguments, monkeypatch):
    node = _make_node()
    manager = SimpleNamespace(
        get_node=AsyncMock(return_value=node), get_healthy_nodes=AsyncMock(return_value=[(7, node)])
    )
    monkeypatch.setattr("app.operation.node.node_manager", manager)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        operator = NodeOperation(operator_type=OperatorType.API)
        result = await getattr(operator, method_name)(user_id=42, **arguments)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert result
    assert statements == []
    calls = node.get_user_online_stats.await_args_list + node.get_user_online_ip_list.await_args_list
    assert [call.kwargs["email"] for call in calls] == ["42"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "arguments", "rpc_method", "rpc_payload", "rpc_response"),
    [
        (
            "_get_user_online_stats_remote",
            {"node_id": 7},
            "get_user_online_stats",
            {"node_id": 7, "user_id": 42},
            {7: 2},
        ),
        (
            "_get_user_ip_list_remote",
            {"node_id": 7},
            "get_user_ip_list",
            {"node_id": 7, "user_id": 42},
            {"ips": {"1.2.3.4": 2}},
        ),
        (
            "_get_user_ip_list_all_remote",
            {},
            "get_user_ip_list_all",
            {"user_id": 42},
            {"nodes": {7: {"ips": {"1.2.3.4": 2}}}},
        ),
    ],
)
async def test_remote_user_lookups_take_no_db_and_forward_payload(
    method_name, arguments, rpc_method, rpc_payload, rpc_response, monkeypatch
):
    request_mock = AsyncMock(return_value=rpc_response)
    monkeypatch.setattr("app.operation.node.node_nats_client.request", request_mock)

    operator = NodeOperation(operator_type=OperatorType.API)
    result = await getattr(operator, method_name)(user_id=42, **arguments)

    assert result
    request_mock.assert_awaited_once_with(rpc_method, rpc_payload)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_name", "payload", "expected"),
    [
        ("_get_user_online_stats_by_node", {"node_id": 7, "user_id": 42}, {7: 2}),
        ("_get_user_ip_list_by_node", {"node_id": 7, "user_id": 42}, {"ips": {"1.2.3.4": 2}}),
        ("_get_user_ip_list_all_nodes", {"user_id": 42}, {"nodes": {7: {"ips": {"1.2.3.4": 2}}}}),
    ],
)
async def test_node_worker_telemetry_rpcs_do_not_open_db(handler_name, payload, expected, monkeypatch):
    node = _make_node()
    manager = SimpleNamespace(
        get_node=AsyncMock(return_value=node), get_healthy_nodes=AsyncMock(return_value=[(7, node)])
    )
    monkeypatch.setattr("app.operation.node.node_manager", manager)

    def fail_get_db():
        raise AssertionError("telemetry RPC must not open GetDB()")

    monkeypatch.setattr(worker_module, "GetDB", fail_get_db)

    service = object.__new__(NodeWorkerService)
    service._node_operator = NodeOperation(operator_type=OperatorType.SYSTEM)

    result = await getattr(service, handler_name)(payload)
    assert result == expected


@pytest.mark.parametrize("path", ROUTES, ids=["all-nodes-ips", "node-stats", "node-ips"])
def test_routes_user_lookup_skips_admin_and_other_relation_joins(access_token, monkeypatch, path):
    node = _make_node()
    monkeypatch.setattr(
        "app.operation.node.node_manager",
        SimpleNamespace(
            get_node=AsyncMock(return_value=node),
            get_healthy_nodes=AsyncMock(return_value=[(5, node)]),
        ),
    )

    user = create_user(access_token)
    user_id = user["id"]
    try:
        # Add reset-history rows and a group so any eager selectin/joined load stands out.
        async def seed_relations():
            async with TestSession() as db:
                db_user = (
                    await db.scalars(select(User).options(selectinload(User.groups)).where(User.id == user_id))
                ).one()
                group = Group(name=unique_name("grp_overhead"), inbounds=[])
                db.add(group)
                await db.flush()
                db_user.groups.append(group)
                for _ in range(5):
                    db.add(UserUsageResetLogs(user_id=user_id, used_traffic_at_reset=123))
                await db.commit()
                return group.id

        group_id = asyncio.run(seed_relations())
        statements: list[str] = []

        def record(_conn, _cursor, statement, *_args):
            statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            response = client.get(path.format(node_id=5, user_id=user_id), headers=auth_headers(access_token))
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", record)

        assert response.status_code == 200, response.text
        user_selects = [sql for sql in statements if "FROM users" in sql]
        assert len(user_selects) == 1
        user_sql = user_selects[0].lower()
        assert "join admins" not in user_sql
        assert "join next_plans" not in user_sql
        assert all(UserUsageResetLogs.__tablename__ not in sql.lower() for sql in statements)
        assert all("users_groups_association" not in sql.lower() for sql in statements)

        async def cleanup_group():
            async with TestSession() as db:
                grp = (await db.scalars(select(Group).where(Group.id == group_id))).one_or_none()
                if grp is not None:
                    await db.delete(grp)
                    await db.commit()

        asyncio.run(cleanup_group())
    finally:
        client.delete(f"/api/user/by-id/{user_id}", headers=auth_headers(access_token))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "raise_node_error"),
    [
        (ALL_NODES_IPS, False),
        (NODE_STATS, False),
        (NODE_IPS, False),
        (NODE_STATS, True),
    ],
    ids=["all-nodes-ips", "node-stats", "node-ips", "node-stats-error"],
)
async def test_routes_release_db_connection_before_awaiting_node_io(tmp_path, monkeypatch, path, raise_node_error):
    db_file = tmp_path / "pooled_1195.db"
    pooled_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        poolclass=AsyncAdaptedQueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=1.0,
    )
    pooled_session = async_sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=pooled_engine)

    async with pooled_engine.begin() as conn:
        await conn.run_sync(base.Base.metadata.create_all)

    raw_key = f"pg_key_{uuid4()}"
    async with pooled_session() as setup_db:
        role = AdminRole(name="owner", is_owner=True, permissions={})
        setup_db.add(role)
        await setup_db.flush()

        admin = Admin(
            username="pool_admin",
            hashed_password="x",
            role_id=role.id,
            status=AdminStatus.active,
        )
        setup_db.add(admin)
        await setup_db.flush()

        api_key = APIKey(
            admin_id=admin.id,
            name="pool_key",
            key_hash=hash_api_key(raw_key),
            api_key_trimmed=f"{raw_key[:10]}...{raw_key[-4:]}",
            status=APIKeyStatus.active,
            inherit_permissions=True,
            max_requests=5,
            request_count=0,
            delete_on_limit=False,
        )
        user = User(
            username="pool_user",
            admin_id=admin.id,
            status=UserStatus.active,
        )
        setup_db.add_all([api_key, user])
        await setup_db.commit()
        key_id = api_key.id
        user_id = user.id

    async def pooled_get_db():
        async with pooled_session() as db:
            try:
                yield db
            except Exception:
                await db.rollback()
                raise
            finally:
                await db.close()

    node_entered = asyncio.Event()
    release_node = asyncio.Event()

    async def blocked_stats(*, email: str):
        node_entered.set()
        await release_node.wait()
        if raise_node_error:
            raise NodeAPIError(502, "node unavailable")
        return SimpleNamespace(value=3)

    async def blocked_ips(*, email: str):
        node_entered.set()
        await release_node.wait()
        return SimpleNamespace(ips={"10.0.0.1": 4})

    blocked_node = SimpleNamespace(
        get_user_online_stats=AsyncMock(side_effect=blocked_stats),
        get_user_online_ip_list=AsyncMock(side_effect=blocked_ips),
    )
    monkeypatch.setattr(
        "app.operation.node.node_manager",
        SimpleNamespace(
            get_node=AsyncMock(return_value=blocked_node),
            get_healthy_nodes=AsyncMock(return_value=[(5, blocked_node)]),
        ),
    )

    prev_override = app.dependency_overrides.get(base.get_db)
    app.dependency_overrides[base.get_db] = pooled_get_db
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as async_client:
            request_task = asyncio.create_task(
                async_client.get(path.format(node_id=5, user_id=user_id), headers={"X-Api-Key": raw_key})
            )
            await asyncio.wait_for(node_entered.wait(), timeout=2.0)

            # While the route is waiting on node I/O, the 1-slot pool must already be free and
            # the limited API-key request_count must already be committed.
            assert pooled_engine.pool.checkedout() == 0
            async with pooled_session() as probe_db:
                committed_count = (
                    await probe_db.execute(select(APIKey.request_count).where(APIKey.id == key_id))
                ).scalar_one()
                assert committed_count == 1

            release_node.set()
            response = await asyncio.wait_for(request_task, timeout=2.0)

        assert pooled_engine.pool.checkedout() == 0
        if raise_node_error:
            assert response.status_code == 502
        else:
            assert response.status_code == 200, response.text
    finally:
        if prev_override is not None:
            app.dependency_overrides[base.get_db] = prev_override
        else:
            app.dependency_overrides.pop(base.get_db, None)
        await pooled_engine.dispose()


@pytest.mark.asyncio
async def test_route_cancellation_mid_node_wait_keeps_pool_clean_and_preserves_committed_delete_on_limit(
    tmp_path, monkeypatch
):
    db_file = tmp_path / "pooled_cancel_1195.db"
    pooled_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        poolclass=AsyncAdaptedQueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=1.0,
    )
    pooled_session = async_sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=pooled_engine)

    async with pooled_engine.begin() as conn:
        await conn.run_sync(base.Base.metadata.create_all)

    raw_key = f"pg_key_{uuid4()}"
    async with pooled_session() as setup_db:
        role = AdminRole(name="owner", is_owner=True, permissions={})
        setup_db.add(role)
        await setup_db.flush()

        admin = Admin(
            username="cancel_admin",
            hashed_password="x",
            role_id=role.id,
            status=AdminStatus.active,
        )
        setup_db.add(admin)
        await setup_db.flush()

        api_key = APIKey(
            admin_id=admin.id,
            name="one_shot_key",
            key_hash=hash_api_key(raw_key),
            api_key_trimmed=f"{raw_key[:10]}...{raw_key[-4:]}",
            status=APIKeyStatus.active,
            inherit_permissions=True,
            max_requests=1,
            request_count=0,
            delete_on_limit=True,
        )
        user = User(username="cancel_user", admin_id=admin.id, status=UserStatus.active)
        setup_db.add_all([api_key, user])
        await setup_db.commit()
        key_id = api_key.id
        user_id = user.id

    async def pooled_get_db():
        async with pooled_session() as db:
            try:
                yield db
            except Exception:
                await db.rollback()
                raise
            finally:
                await db.close()

    node_entered = asyncio.Event()
    never_finishes = asyncio.Event()

    async def hanging_ips(*, email: str):
        node_entered.set()
        await never_finishes.wait()
        return SimpleNamespace(ips={})

    hanging_node = SimpleNamespace(get_user_online_ip_list=AsyncMock(side_effect=hanging_ips))
    monkeypatch.setattr("app.routers.authentication.notify_delete_api_key", AsyncMock())
    monkeypatch.setattr(
        "app.operation.node.node_manager",
        SimpleNamespace(
            get_node=AsyncMock(return_value=hanging_node),
            get_healthy_nodes=AsyncMock(return_value=[(5, hanging_node)]),
        ),
    )

    prev_override = app.dependency_overrides.get(base.get_db)
    app.dependency_overrides[base.get_db] = pooled_get_db
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as async_client:
            request_task = asyncio.create_task(
                async_client.get(ALL_NODES_IPS.format(user_id=user_id), headers={"X-Api-Key": raw_key})
            )
            await asyncio.wait_for(node_entered.wait(), timeout=2.0)
            assert pooled_engine.pool.checkedout() == 0

            request_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request_task

        assert pooled_engine.pool.checkedout() == 0
        async with pooled_session() as verify_db:
            remaining = (await verify_db.scalars(select(APIKey).where(APIKey.id == key_id))).one_or_none()
            assert remaining is None
    finally:
        if prev_override is not None:
            app.dependency_overrides[base.get_db] = prev_override
        else:
            app.dependency_overrides.pop(base.get_db, None)
        await pooled_engine.dispose()
