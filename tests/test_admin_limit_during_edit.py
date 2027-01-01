"""An edit of an admin and the job that limits admins over their data limit, at the same moment."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.db.crud.admin import get_admin
from app.db.models import Admin, AdminRole, AdminStatus, User
from app.models.admin import AdminDetails, AdminModify, AdminRoleData, BulkAdminSelection
from app.models.proxy import ProxyTable
from app.operation import OperatorType, admin as admin_operation, admin_sync
from app.operation.admin import AdminOperation
from tests.test_reset_admin_usage_relative import session_factory  # noqa: F401

OWNER = AdminDetails(username="root", role=AdminRoleData(id=1, name="owner", is_owner=True))
operator = AdminOperation(OperatorType.API)


@pytest.fixture
def node_calls(monkeypatch):
    """The user names that were removed from and sent to the nodes, in order."""
    calls: list[tuple[str, list[str]]] = []

    def record(action: str):
        async def call(users, **_):
            calls.append((action, [user.username for user in users]))

        return call

    monkeypatch.setattr(admin_sync, "sync_remove_users", record("remove"))
    monkeypatch.setattr(admin_sync, "sync_users", record("sync"))
    for name in ("modify_admin", "admin_usage_reset"):
        monkeypatch.setattr(admin_operation.notification, name, AsyncMock())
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
