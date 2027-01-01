"""An edit of an admin and the job that limits admins over their data limit, at the same moment."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.db.crud.admin import get_admin
from app.db.models import Admin, AdminRole, AdminStatus, Group, ProxyInbound, User
from app.models.admin import AdminDetails, AdminModify, AdminRoleData, BulkAdminSelection
from app.models.proxy import ProxyTable
from app.node import bridge, sync as node_sync
from app.operation import OperatorType, admin as admin_operation, admin_sync
from app.operation.admin import AdminOperation
from tests.test_node_bridge import FakeNodeState, attach_fake_transport, close_node, make_node
from tests.test_reset_admin_usage_relative import session_factory  # noqa: F401

OWNER = AdminDetails(username="root", role=AdminRoleData(id=1, name="owner", is_owner=True))
operator = AdminOperation(OperatorType.API)


@pytest.fixture
def notifications(monkeypatch):
    for name in ("modify_admin", "admin_usage_reset"):
        monkeypatch.setattr(admin_operation.notification, name, AsyncMock())


@pytest.fixture
def node_calls(monkeypatch, notifications):
    """The user names that were removed from and sent to the nodes, in order."""
    calls: list[tuple[str, list[str]]] = []

    def record(action: str):
        async def call(users, **_):
            calls.append((action, [user.username for user in users]))

        return call

    monkeypatch.setattr(admin_sync, "sync_remove_users", record("remove"))
    monkeypatch.setattr(admin_sync, "sync_users", record("sync"))
    return calls


async def _add_admin(factory, *, disconnect_when_disabled: bool = True, **values) -> int:
    """An active admin that has just reached its data limit, with one active user."""
    async with factory() as db:
        role = AdminRole(name="reseller", is_owner=False, permissions={}, limits={}, features={}, access={})
        role.disconnect_users_when_limited = True
        role.disconnect_users_when_disabled = disconnect_when_disabled
        db.add(role)
        await db.flush()
        fields = {"used_traffic": 100, "data_limit": 100, **values}
        admin = Admin(username="seller", hashed_password="x", role_id=role.id, **fields)
        db.add(admin)
        await db.flush()
        user = User(username="customer", proxy_settings=ProxyTable().dict(no_obj=True))
        user.admin_id = admin.id
        user.groups = [Group(name="customers", inbounds=[ProxyInbound(tag="in")])]
        db.add(user)
        await db.commit()
        return admin.id


async def _status(factory) -> AdminStatus:
    async with factory() as db:
        return (await db.execute(select(Admin.status).where(Admin.username == "seller"))).scalar_one()


async def _raise_limit(db, admin):
    await operator._modify_admin(db, admin, AdminModify(data_limit=1000), OWNER)


async def _disable(db, admin):
    await operator._modify_admin(db, admin, AdminModify(status=AdminStatus.disabled), OWNER)


async def _reset(db, admin):
    await operator._reset_admin_usage(db, admin, OWNER)


async def _bulk_reset(db, admin):
    await operator.bulk_reset_admins_usage(db, BulkAdminSelection(ids={admin.id}), OWNER)


async def _bulk_disable(db, admin):
    await operator.bulk_set_admins_disabled(db, BulkAdminSelection(ids={admin.id}), OWNER, is_disabled=True)


EDITS = [
    pytest.param(_raise_limit, AdminStatus.active, id="raise-limit"),
    pytest.param(_reset, AdminStatus.active, id="reset"),
    pytest.param(_bulk_reset, AdminStatus.active, id="bulk-reset"),
    pytest.param(_disable, AdminStatus.disabled, id="disable"),
    pytest.param(_bulk_disable, AdminStatus.disabled, id="bulk-disable"),
]


async def _run_job(factory) -> int:
    async with factory() as db:
        return await admin_sync.limit_exceeded_admins(db)


@pytest.mark.parametrize(("edit", "expected"), EDITS)
async def test_the_job_keeps_an_edit_made_after_it_selected_the_admin(
    session_factory,  # noqa: F811
    node_calls,
    monkeypatch,
    edit,
    expected,
):
    await _add_admin(session_factory, disconnect_when_disabled=False)
    select_admins = admin_sync.get_active_to_limited_admins

    async def select_then_edit(db):
        selected = await select_admins(db)
        assert len(selected) == 1
        async with session_factory() as other:
            await edit(other, await get_admin(other, "seller"))
        return selected

    monkeypatch.setattr(admin_sync, "get_active_to_limited_admins", select_then_edit)

    assert await _run_job(session_factory) == 0

    assert await _status(session_factory) == expected
    assert node_calls == []


@pytest.mark.parametrize(("edit", "expected"), EDITS)
async def test_an_edit_sees_that_the_job_limited_the_admin_after_it_was_loaded(
    session_factory,  # noqa: F811
    node_calls,
    monkeypatch,
    edit,
    expected,
):
    await _add_admin(session_factory, disconnect_when_disabled=False)
    load_bulk = operator._get_validated_bulk_admins

    async def load_then_job(db, ids, admin):
        admins = await load_bulk(db, ids, admin)
        assert await _run_job(session_factory) == 1
        return admins

    async with session_factory() as db:
        if edit in (_bulk_reset, _bulk_disable):
            monkeypatch.setattr(operator, "_get_validated_bulk_admins", load_then_job)
            await edit(db, await get_admin(db, "seller"))
        else:
            admin = await get_admin(db, "seller")
            assert await _run_job(session_factory) == 1
            await edit(db, admin)

    assert await _status(session_factory) == expected
    # The job took the users off the nodes, and the new status serves them again
    assert node_calls == [("remove", ["customer"]), ("sync", ["customer"])]


async def test_the_job_limits_an_admin_over_its_limit(session_factory, node_calls):  # noqa: F811
    await _add_admin(session_factory)

    assert await _run_job(session_factory) == 1
    assert await _run_job(session_factory) == 0

    assert await _status(session_factory) == AdminStatus.limited
    assert node_calls == [("remove", ["customer"])]
    async with session_factory() as db:
        assert (await get_admin(db, "seller")).last_status_change is not None


async def test_a_reset_activates_an_admin_that_is_limited_without_usage(session_factory, node_calls):  # noqa: F811
    await _add_admin(session_factory, used_traffic=0, status=AdminStatus.limited)

    async with session_factory() as db:
        await _reset(db, await get_admin(db, "seller"))

    assert await _status(session_factory) == AdminStatus.active
    assert node_calls == [("sync", ["customer"])]


async def test_an_admin_is_not_limited_after_a_move_when_its_limit_was_raised(session_factory, node_calls):  # noqa: F811
    await _add_admin(session_factory)

    async with session_factory() as db:
        admin = await get_admin(db, "seller")
        async with session_factory() as other:
            await _raise_limit(other, await get_admin(other, "seller"))

        assert not await admin_sync.limit_admin_if_exceeded(db, admin)
        assert (admin.status, admin.data_limit) == (AdminStatus.active, 1000)

    assert await _status(session_factory) == AdminStatus.active


async def _permissive_role(factory):
    async with factory() as db:
        role = await db.scalar(select(AdminRole).where(AdminRole.name == "operator"))
        role.disconnect_users_when_limited = False
        role.disconnect_users_when_disabled = False
        await db.commit()
        return role.id


async def test_role_only_edit_after_limit(session_factory, node_calls):  # noqa: F811
    await _add_admin(session_factory)
    permissive = await _permissive_role(session_factory)
    async with session_factory() as db:
        admin = await get_admin(db, "seller")
        restrictive = admin.role_id
        assert await _run_job(session_factory) == 1
        await operator._modify_admin(db, admin, AdminModify(role_id=permissive), OWNER)
        assert admin.role.id == permissive
        await operator._modify_admin(db, admin, AdminModify(role_id=restrictive), OWNER)

    assert await _status(session_factory) == AdminStatus.limited
    assert node_calls == [("remove", ["customer"]), ("sync", ["customer"]), ("remove", ["customer"])]


async def test_role_edit_reloads_concurrently_replaced_role(session_factory, node_calls):  # noqa: F811
    await _add_admin(session_factory, status=AdminStatus.disabled)
    permissive = await _permissive_role(session_factory)
    async with session_factory() as db:
        admin = await get_admin(db, "seller")
        restrictive = admin.role_id
        async with session_factory() as other:
            await operator._modify_admin(
                other, await get_admin(other, "seller"), AdminModify(role_id=permissive), OWNER
            )
        # This equals the original value. A stale identity map would omit the UPDATE.
        result = await operator._modify_admin(db, admin, AdminModify(role_id=restrictive), OWNER)
        assert result.role.id == restrictive
    async with session_factory() as db:
        assert (await get_admin(db, "seller")).role.id == restrictive
    assert node_calls == [("sync", ["customer"]), ("remove", ["customer"])]


async def test_reset_without_disconnect_skips_dispatch(session_factory, node_calls):  # noqa: F811
    await _add_admin(session_factory, status=AdminStatus.limited)
    permissive = await _permissive_role(session_factory)
    async with session_factory() as db:
        admin = await get_admin(db, "seller")
        await operator._modify_admin(db, admin, AdminModify(role_id=permissive), OWNER)
        node_calls.clear()
        await _reset(db, admin)
    assert node_calls == []


async def _enable(db, admin):
    await operator._modify_admin(db, admin, AdminModify(status=AdminStatus.active), OWNER)


async def _bulk_enable(db, admin):
    await operator.bulk_set_admins_disabled(db, BulkAdminSelection(ids={admin.id}), OWNER, is_disabled=False)


@pytest.mark.parametrize(
    ("first", "second", "initial", "expected"),
    [
        (None, _reset, AdminStatus.active, AdminStatus.active),
        (None, _raise_limit, AdminStatus.active, AdminStatus.active),
        (_disable, _enable, AdminStatus.active, AdminStatus.active),
        (_enable, _disable, AdminStatus.disabled, AdminStatus.disabled),
        (_bulk_disable, _bulk_enable, AdminStatus.active, AdminStatus.active),
        (_bulk_reset, _bulk_disable, AdminStatus.limited, AdminStatus.disabled),
    ],
)
async def test_late_delivery_uses_committed_access(
    session_factory,  # noqa: F811
    monkeypatch,
    notifications,
    first,
    second,
    initial,
    expected,
):
    """Hold the first dispatch until the second has reached the node, then deliver it last."""
    await _add_admin(session_factory, status=initial)
    monkeypatch.setattr(node_sync, "GetDB", session_factory)
    monkeypatch.setattr(node_sync, "_current_state", node_sync.CurrentStateReader(gather_seconds=0))
    monkeypatch.setattr(bridge, "_refresh_handler", node_sync.refresh_node_users)
    pending = asyncio.Queue()
    delivered = asyncio.Event()
    node = make_node("grpc")
    state = FakeNodeState()

    async def dispatch(users, **_):
        pending.put_nowait(users)

    monkeypatch.setattr(node_sync, "_dispatch_users_update", dispatch)
    attach_fake_transport(monkeypatch, node, state)
    state.delta_started = delivered

    async def deliver(batch):
        delivered.clear()
        await node.update_users(batch)
        await delivered.wait()

    try:
        async with asyncio.timeout(10):
            await node.connect("0.5.4", "26.10.10")
            async with session_factory() as db:
                if first is None:
                    assert await admin_sync.limit_exceeded_admins(db) == 1
                else:
                    await first(db, await get_admin(db, "seller"))
                delayed = await pending.get()
                async with session_factory() as other:
                    await second(other, await get_admin(other, "seller"))
                latest = await pending.get()
                assert bool(delayed[0].inbounds) != bool(latest[0].inbounds)
                await deliver(latest)
                await deliver(delayed)
            assert await _status(session_factory) == expected
            assert state.users[delayed[0].email] == (["in"] if expected == AdminStatus.active else [])
    finally:
        await close_node(node)


async def test_overlapping_bulk_edits_refresh_each_role(
    session_factory,  # noqa: F811
    monkeypatch,
    node_calls,
):
    """Both requests validate active admins, then disable commits before enable locks."""
    seller_id = await _add_admin(session_factory)
    async with session_factory() as db:
        role = await db.scalar(select(AdminRole).where(AdminRole.name == "operator"))
        second = Admin(username="second", hashed_password="x", role_id=role.id)
        db.add(second)
        await db.flush()
        db.add(User(username="other", admin_id=second.id, proxy_settings=ProxyTable().dict(no_obj=True)))
        await db.commit()
        selection = BulkAdminSelection(ids={seller_id, second.id})

    ready = asyncio.Barrier(3)
    policy_changed = asyncio.Event()
    disabled = asyncio.Event()
    validate = operator._get_validated_bulk_admins

    async with session_factory() as disabling, session_factory() as enabling:

        async def validate_then_wait(db, ids, admin):
            admins = await validate(db, ids, admin)
            await ready.wait()
            await (policy_changed if db is disabling else disabled).wait()
            return admins

        monkeypatch.setattr(operator, "_get_validated_bulk_admins", validate_then_wait)

        async def disable():
            await operator.bulk_set_admins_disabled(disabling, selection, OWNER, is_disabled=True)
            disabled.set()

        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            tasks.create_task(disable())
            tasks.create_task(operator.bulk_set_admins_disabled(enabling, selection, OWNER, is_disabled=False))
            await ready.wait()
            await _permissive_role(session_factory)
            policy_changed.set()

    async with session_factory() as db:
        assert list(await db.scalars(select(Admin.status))) == [AdminStatus.active, AdminStatus.active]
    assert node_calls == [("remove", ["customer"]), ("sync", ["customer"])]
