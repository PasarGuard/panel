"""The cleanup deletes ended users a number of days after `last_status_change`, so every status change has to set it."""

from datetime import UTC, datetime as dt, timedelta as td
from types import SimpleNamespace

import pytest

from app.db.crud.bulk import reset_all_users_data_usage, update_users_datalimit, update_users_expire
from app.db.crud.user import (
    autodelete_expired_users,
    bulk_reset_user_data_usage,
    get_user,
    modify_user,
    reset_user_by_next,
    reset_user_data_usage,
    start_users_expire,
)
from app.db.models import Admin, NextPlan, User, UserStatus
from app.models.user import BulkUser, UserModify
from tests.test_record_usages import session_factory  # noqa: F401

DAY = 86_400

ACTIVE = {"status": UserStatus.active, "expire": td(days=1), "data_limit": 1000, "used_traffic": 500}
ON_HOLD = {"status": UserStatus.on_hold, "on_hold_expire_duration": DAY}
EXPIRED = ACTIVE | {"status": UserStatus.expired, "expire": -td(days=1)}
LIMITED = ACTIVE | {"status": UserStatus.limited, "used_traffic": 1000}


def _edit(**changes):
    async def edit(db, user):
        values = {key: dt.now(UTC) + value if isinstance(value, td) else value for key, value in changes.items()}
        await modify_user(db, user, UserModify(**values))

    return edit


def _bulk(operation, amount):
    async def bulk(db, user):
        await operation(db, BulkUser(amount=amount, users={user.id}))

    return bulk


async def _reset(db, user):
    await reset_user_data_usage(db, user)


async def _reset_during_edit(db, user):
    await reset_user_data_usage(db, user, commit=False)
    await modify_user(db, user, UserModify(note="reset"))


async def _bulk_reset(db, user):
    await bulk_reset_user_data_usage(db, [user])


async def _reset_all(db, user):
    await reset_all_users_data_usage(db)


async def _reset_all_of_admin(db, user):
    await reset_all_users_data_usage(db, SimpleNamespace(id=user.admin_id))


async def _next_plan(db, user):
    db.add(NextPlan(user_id=user.id, user_template_id=None, data_limit=5000, expire=DAY))
    await db.commit()
    await db.refresh(user, attribute_names=["next_plan"])
    await reset_user_by_next(db, user)


async def _start(db, user):
    await start_users_expire(db, [user])


async def _add_user(session_factory, name: str, **values) -> None:  # noqa: F811
    now = dt.now(UTC)
    expire = values.pop("expire", None)
    async with session_factory() as db:
        user = User(username=name, last_status_change=now - td(days=60), **values)
        user.expire = None if expire is None else now + expire
        user.admin = Admin(username=f"admin_{name}", hashed_password="secret", role_id=2)
        db.add(user)
        await db.commit()


async def _change(session_factory, name: str, change) -> tuple[UserStatus, td]:  # noqa: F811
    """Run the change, and return the stored status and how long ago it changed."""
    async with session_factory() as db:
        await change(db, await get_user(db, name))
    async with session_factory() as db:
        user = await get_user(db, name)
        return user.status, dt.now(UTC) - user.last_status_change.replace(tzinfo=UTC)


@pytest.mark.parametrize(
    ("user", "change", "status"),
    [
        pytest.param(ACTIVE, _edit(expire=-td(minutes=1)), UserStatus.expired, id="edit_expire"),
        pytest.param(ACTIVE, _edit(data_limit=400), UserStatus.limited, id="edit_data_limit"),
        pytest.param(ACTIVE, _edit(status=UserStatus.disabled), UserStatus.disabled, id="edit_status"),
        pytest.param(EXPIRED, _edit(expire=td(days=30)), UserStatus.active, id="edit_renew"),
        pytest.param(ACTIVE, _bulk(update_users_expire, -2 * DAY), UserStatus.expired, id="bulk_expire"),
        pytest.param(EXPIRED, _bulk(update_users_expire, 2 * DAY), UserStatus.active, id="bulk_renew"),
        pytest.param(ACTIVE, _bulk(update_users_datalimit, -600), UserStatus.limited, id="bulk_data_limit"),
        pytest.param(LIMITED, _bulk(update_users_datalimit, 600), UserStatus.active, id="bulk_more_data"),
        pytest.param(LIMITED, _reset, UserStatus.active, id="reset"),
        pytest.param(LIMITED, _reset_during_edit, UserStatus.active, id="reset_during_edit"),
        pytest.param(LIMITED, _bulk_reset, UserStatus.active, id="bulk_reset"),
        pytest.param(LIMITED, _reset_all, UserStatus.active, id="reset_all"),
        pytest.param(LIMITED, _reset_all_of_admin, UserStatus.active, id="reset_all_of_admin"),
        pytest.param(EXPIRED, _next_plan, UserStatus.active, id="next_plan"),
        pytest.param(ON_HOLD, _start, UserStatus.active, id="start_on_hold"),
    ],
)
async def test_status_change_sets_the_time(session_factory, user, change, status):  # noqa: F811
    await _add_user(session_factory, "changed", **user)

    new_status, age = await _change(session_factory, "changed", change)

    assert new_status == status
    assert age < td(minutes=5)


@pytest.mark.parametrize(
    ("user", "change"),
    [
        pytest.param(ACTIVE, _edit(expire=td(days=30), data_limit=2000), id="edit"),
        pytest.param(LIMITED, _edit(data_limit=900), id="edit_still_limited"),
        # The edit makes the user active first, and the quota ends it again
        pytest.param(LIMITED, _edit(status=UserStatus.active, data_limit=900), id="edit_back_to_limited"),
        pytest.param(EXPIRED, _edit(expire=-td(days=2)), id="edit_still_expired"),
        pytest.param(ACTIVE, _bulk(update_users_expire, 2 * DAY), id="bulk_expire"),
        pytest.param(EXPIRED, _bulk(update_users_expire, -DAY), id="bulk_still_expired"),
        pytest.param(ACTIVE, _bulk(update_users_datalimit, -100), id="bulk_data_limit"),
        pytest.param(EXPIRED, _reset, id="reset"),
        pytest.param(EXPIRED, _reset_all, id="reset_all"),
    ],
)
async def test_other_changes_keep_the_time(session_factory, user, change):  # noqa: F811
    await _add_user(session_factory, "kept", **user)

    status, age = await _change(session_factory, "kept", change)

    assert status == user["status"]
    assert age > td(days=59)


@pytest.mark.parametrize(
    "end",
    [
        pytest.param(_edit(expire=-td(minutes=1)), id="edit_expire"),
        pytest.param(_edit(data_limit=400), id="edit_data_limit"),
        pytest.param(_bulk(update_users_expire, -2 * DAY), id="bulk_expire"),
        pytest.param(_bulk(update_users_datalimit, -600), id="bulk_data_limit"),
    ],
)
async def test_cleanup_keeps_users_that_just_ended(session_factory, end):  # noqa: F811
    await _add_user(session_factory, "long_ago", **EXPIRED)
    await _add_user(session_factory, "just_now", **ACTIVE)
    await _change(session_factory, "just_now", end)

    async with session_factory() as db:
        deleted = await autodelete_expired_users(db, include_limited_users=True, default_autodelete_days=30)

    assert [user.username for user in deleted] == ["long_ago"]
