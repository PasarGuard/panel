"""A user renewed or reset while the review job runs ends up active, in the database and on the nodes."""

from __future__ import annotations

from datetime import UTC, datetime as dt, timedelta as td
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.db.crud.user import (
    REVIEW_CONDITIONS,
    get_active_to_expire_users,
    get_active_to_limited_users,
    get_user,
    modify_user,
    reset_user_data_usage,
    update_users_status,
)
from app.db.models import NextPlan, User, UserStatus
from app.jobs import review_users
from app.models.proxy import ProxyTable
from app.models.settings import General
from app.models.user import UserModify
from app.operation import OperatorType, user as user_module
from app.operation.user import UserOperation
from tests.test_record_usages import session_factory  # noqa: F401

SELECT = {
    UserStatus.expired: get_active_to_expire_users,
    UserStatus.limited: get_active_to_limited_users,
}
# An active user that the review job is about to end, and the edit that keeps it active
ENDED = {
    UserStatus.expired: {"expire": dt.now(UTC) - td(days=2)},
    UserStatus.limited: {"data_limit": 100, "used_traffic": 200},
}
RENEW = {
    UserStatus.expired: UserModify(expire=dt.now(UTC) + td(days=30)),
    UserStatus.limited: UserModify(data_limit=1000),
}


# An edit that leaves the user past its limit, so it sets the ended status itself
STILL_ENDED = {
    UserStatus.expired: UserModify(expire=dt.now(UTC) - td(days=1)),
    UserStatus.limited: UserModify(data_limit=150),
}


async def _add_user(session_factory, **values) -> str:  # noqa: F811
    async with session_factory() as db:
        user = User(username=f"renew_{uuid4().hex[:12]}", proxy_settings=ProxyTable().dict(no_obj=True))
        user.status = UserStatus.active
        for name, value in values.items():
            setattr(user, name, value)
        db.add(user)
        await db.commit()
        return user.username


async def _status(session_factory, username: str) -> UserStatus:  # noqa: F811
    async with session_factory() as db:
        return (await get_user(db, username)).status


async def _end_user(db, username: str, status: UserStatus) -> list[User]:
    users = [user for user in await SELECT[status](db) if user.username == username]
    assert len(users) == 1
    return await update_users_status(db, users, status, condition=REVIEW_CONDITIONS[status])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [UserStatus.expired, UserStatus.limited])
async def test_job_commits_between_the_load_and_the_write_of_an_edit(session_factory, status):  # noqa: F811
    username = await _add_user(session_factory, **ENDED[status])

    async with session_factory() as edit_db, session_factory() as job_db:
        db_user = await get_user(edit_db, username)
        assert len(await _end_user(job_db, username, status)) == 1
        modified = await modify_user(edit_db, db_user, RENEW[status])
        assert modified.status == UserStatus.active

    assert await _status(session_factory, username) == UserStatus.active


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [UserStatus.expired, UserStatus.limited])
async def test_edit_commits_between_the_select_and_the_update_of_the_job(session_factory, status):  # noqa: F811
    renewed = await _add_user(session_factory, **ENDED[status])
    ended = await _add_user(session_factory, **ENDED[status])

    async with session_factory() as edit_db, session_factory() as job_db:
        users = [user for user in await SELECT[status](job_db) if user.username in (renewed, ended)]
        assert len(users) == 2
        await modify_user(edit_db, await get_user(edit_db, renewed), RENEW[status])
        updated = await update_users_status(job_db, users, status, condition=REVIEW_CONDITIONS[status])

    assert [user.username for user in updated] == [ended]
    assert await _status(session_factory, renewed) == UserStatus.active
    assert await _status(session_factory, ended) == status


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [UserStatus.expired, UserStatus.limited])
async def test_job_skips_a_user_that_an_edit_already_ended(session_factory, status):  # noqa: F811
    username = await _add_user(session_factory, **ENDED[status])

    async with session_factory() as edit_db, session_factory() as job_db:
        users = [user for user in await SELECT[status](job_db) if user.username == username]
        edited = await modify_user(edit_db, await get_user(edit_db, username), STILL_ENDED[status])
        assert edited.status == status
        assert await update_users_status(job_db, users, status, condition=REVIEW_CONDITIONS[status]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [UserStatus.expired, UserStatus.limited])
async def test_next_plan_commit_keeps_a_user_renewed_after_the_update(session_factory, status, monkeypatch):  # noqa: F811
    renewed = await _add_user(session_factory, **ENDED[status])
    ended = await _add_user(session_factory, **ENDED[status])
    with_plan = await _add_user(session_factory, **ENDED[status])

    async with session_factory() as db:
        user = await get_user(db, with_plan)
        db.add(NextPlan(user_id=user.id, user_template_id=None, data_limit=5000, expire=86400))
        await db.commit()

    async def renew_after_the_update(users):
        # The job has committed the ended users by now, and has not started with the next plans
        if renewed in [user.username for user in users]:
            assert await _status(session_factory, renewed) == status
            async with session_factory() as edit_db:
                await modify_user(edit_db, await get_user(edit_db, renewed), RENEW[status])

    monkeypatch.setattr(review_users, "general_settings", AsyncMock(return_value=General()))
    monkeypatch.setattr(review_users, "sync_users", renew_after_the_update)
    monkeypatch.setattr(review_users, "_notify_status_change", AsyncMock())
    monkeypatch.setattr(review_users, "_notify_next_plan", AsyncMock())

    async with session_factory() as job_db:
        users = [user for user in await SELECT[status](job_db) if user.username in (renewed, ended, with_plan)]
        assert len(users) == 3
        await review_users.apply_status_changes(job_db, users, status)

    assert await _status(session_factory, renewed) == UserStatus.active
    assert await _status(session_factory, ended) == status
    async with session_factory() as db:
        user = await get_user(db, with_plan)
        assert (user.status, user.data_limit, user.next_plan) == (UserStatus.active, 5000, None)


@pytest.mark.asyncio
async def test_reset_commits_between_the_select_and_the_update_of_the_job(session_factory):  # noqa: F811
    username = await _add_user(session_factory, **ENDED[UserStatus.limited])

    async with session_factory() as edit_db, session_factory() as job_db:
        users = [user for user in await get_active_to_limited_users(job_db) if user.username == username]
        await reset_user_data_usage(edit_db, await get_user(edit_db, username))
        condition = REVIEW_CONDITIONS[UserStatus.limited]
        assert await update_users_status(job_db, users, UserStatus.limited, condition=condition) == []

    assert await _status(session_factory, username) == UserStatus.active


@pytest.mark.asyncio
async def test_an_edit_that_does_not_renew_keeps_the_user_ended(session_factory):  # noqa: F811
    username = await _add_user(session_factory, **ENDED[UserStatus.expired])

    async with session_factory() as edit_db, session_factory() as job_db:
        db_user = await get_user(edit_db, username)
        await _end_user(job_db, username, UserStatus.expired)
        await modify_user(edit_db, db_user, UserModify(data_limit=1000))

    assert await _status(session_factory, username) == UserStatus.expired


@pytest.mark.asyncio
@pytest.mark.parametrize("job_runs", [True, False])
async def test_a_user_ended_during_the_edit_is_sent_to_the_nodes_again(session_factory, job_runs):  # noqa: F811
    username = await _add_user(session_factory, **ENDED[UserStatus.expired])
    operator = UserOperation(operator_type=OperatorType.SYSTEM)

    async with session_factory() as edit_db, session_factory() as job_db:
        db_user = await get_user(edit_db, username)
        if job_runs:
            await _end_user(job_db, username, UserStatus.expired)

        with (
            patch.object(operator, "notification_snapshot"),
            patch.object(operator, "update_user", new_callable=AsyncMock, return_value=db_user) as update_user,
            patch.object(operator, "validate_user", new_callable=AsyncMock, return_value=db_user),
            patch.object(user_module, "node_payload_signature", new_callable=AsyncMock, return_value=("same",)),
            patch.object(user_module.notification, "modify_user", new_callable=AsyncMock),
            patch.object(user_module.notification, "user_status_change", new_callable=AsyncMock),
        ):
            await operator._apply_modified_user(
                edit_db, db_user, RENEW[UserStatus.expired], SimpleNamespace(username="owner")
            )

    assert update_user.await_count == (1 if job_runs else 0)


@pytest.mark.asyncio
async def test_job_commits_while_a_template_is_applied_to_many_users(session_factory):  # noqa: F811
    usernames = [await _add_user(session_factory, **ENDED[UserStatus.expired]) for _ in range(2)]
    operator = UserOperation(operator_type=OperatorType.SYSTEM)
    template = SimpleNamespace(id=1, is_disabled=False, reset_usages=False)
    admin = SimpleNamespace(username="owner")

    async with session_factory() as edit_db, session_factory() as job_db:
        db_users = [await get_user(edit_db, username) for username in usernames]

        async def end_first_user(*_args, **_kwargs):
            if edit_db.info.setdefault("ended", False) is False:
                edit_db.info["ended"] = True
                await _end_user(job_db, usernames[0], UserStatus.expired)

        with (
            patch.object(operator, "_get_validated_users_by_ids", new_callable=AsyncMock, return_value=db_users),
            patch.object(
                operator, "_get_validated_template_with_access", new_callable=AsyncMock, return_value=template
            ),
            patch.object(operator, "_enforce_template_hwid_limit", new_callable=AsyncMock),
            patch.object(operator, "_notification_snapshots", return_value={}),
            patch.object(operator, "load_base_user_args", side_effect=lambda _: {"expire": dt.now(UTC) + td(days=30)}),
            patch.object(operator, "_prepare_modified_user", new_callable=AsyncMock, side_effect=end_first_user),
            patch.object(operator, "_load_users_by_ids", new_callable=AsyncMock, return_value=[]),
            patch.object(user_module, "sync_users", new_callable=AsyncMock),
            patch.object(user_module, "notification", MagicMock()),
            patch.object(user_module.asyncio, "create_task"),
        ):
            body = SimpleNamespace(ids=[user.id for user in db_users], user_template_id=1, note=None)
            await operator.bulk_apply_template_to_users(edit_db, body, admin)

    assert [await _status(session_factory, username) for username in usernames] == [UserStatus.active] * 2


@pytest.mark.asyncio
async def test_job_leaves_the_nodes_alone_when_every_user_was_renewed():
    user = SimpleNamespace(id=1, username="renewed", next_plan=None)
    with (
        patch.object(review_users, "update_users_status", new_callable=AsyncMock, return_value=[]) as update,
        patch.object(review_users, "sync_users", new_callable=AsyncMock) as sync,
        patch.object(review_users, "_notify_status_change", new_callable=AsyncMock) as notify,
    ):
        await review_users.apply_status_changes(AsyncMock(), [user], UserStatus.expired)

    assert update.await_args.kwargs["condition"] is REVIEW_CONDITIONS[UserStatus.expired]
    sync.assert_not_awaited()
    notify.assert_not_awaited()
