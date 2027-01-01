"""A user renewed or reset while the review job runs ends up active, in the database and on the nodes."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime as dt, timedelta as td
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import update

from app.db.crud.user import (
    REVIEW_CONDITIONS,
    get_active_to_expire_users,
    get_active_to_limited_users,
    get_on_hold_to_active_users,
    get_user,
    modify_user,
    reset_user_by_next,
    reset_user_data_usage,
    revoke_user_sub,
    update_users_status,
)
from app.db.crud.wireguard import ensure_wireguard_subnet_pools
from app.db.models import (
    CoreConfig,
    CoreType,
    Group,
    NextPlan,
    ProxyInbound,
    User,
    UserStatus,
    UserStatusCreate,
    UserTemplate,
)
from app.jobs import review_users
from app.models.proxy import ProxyTable
from app.models.settings import General, OnHoldTimeoutAction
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


def _on_hold(**values) -> dict:
    now = dt.now(UTC)
    on_hold = {"status": UserStatus.on_hold, "on_hold_expire_duration": 86400, "edit_at": now - td(hours=1)}
    return {**on_hold, "on_hold_timeout": now - td(minutes=1), **values}


async def _run_on_hold_job(
    session_factory,  # noqa: F811
    monkeypatch,
    action,
    edit,
    sync: AsyncMock | None = None,
) -> tuple[AsyncMock, AsyncMock]:
    """Run the job with the edit committed right after the job selected its users."""

    async def select_then_edit(db):
        users = await get_on_hold_to_active_users(db)
        async with session_factory() as edit_db:
            await edit(edit_db)
        return users

    settings = General(on_hold_timeout_action=action)
    sync, removed = sync or AsyncMock(), AsyncMock()
    monkeypatch.setattr(review_users, "GetDB", session_factory)
    monkeypatch.setattr(review_users, "get_on_hold_to_active_users", select_then_edit)
    monkeypatch.setattr(review_users, "general_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(review_users, "sync_users", sync)
    monkeypatch.setattr(review_users, "sync_remove_user", AsyncMock())
    monkeypatch.setattr(review_users, "sync_remove_user_awaited", AsyncMock())
    monkeypatch.setattr(review_users, "_notify_status_change", AsyncMock())
    monkeypatch.setattr(review_users.notification, "bulk_remove_users", removed)
    monkeypatch.setattr(
        review_users.user_operator,
        "validate_user",
        AsyncMock(side_effect=lambda user, **_: SimpleNamespace(id=user.id, username=user.username)),
    )
    await review_users.on_hold_to_active_users_job()
    return sync, removed


def _synced(sync: AsyncMock) -> dict[str, UserStatus]:
    return {user.username: user.status for call in sync.await_args_list for user in call.args[0]}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", list(OnHoldTimeoutAction))
async def test_on_hold_job_keeps_a_user_disabled_after_the_select(session_factory, monkeypatch, action):  # noqa: F811
    connected = {"online_at": dt.now(UTC)} if action != OnHoldTimeoutAction.delete else {}
    edited = await _add_user(session_factory, **_on_hold(**connected))
    untouched = await _add_user(session_factory, **_on_hold())

    async def disable(db):
        await modify_user(db, await get_user(db, edited), UserModify(status=UserStatus.disabled))

    sync, _ = await _run_on_hold_job(session_factory, monkeypatch, action, disable)

    async with session_factory() as db:
        user = await get_user(db, edited)
        assert (user.status, user.expire, user.on_hold_expire_duration) == (UserStatus.disabled, None, 86400)
        other = await get_user(db, untouched)
        if action == OnHoldTimeoutAction.delete:
            assert other is None
        else:
            activated = action == OnHoldTimeoutAction.activate
            assert other.status == (UserStatus.active if activated else UserStatus.disabled)
    # The delete action took the user off the nodes before it looked again, so its current state is sent
    assert _synced(sync).get(edited) == (UserStatus.disabled if action == OnHoldTimeoutAction.delete else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", list(OnHoldTimeoutAction))
async def test_on_hold_job_keeps_a_user_whose_timeout_was_extended(session_factory, monkeypatch, action):  # noqa: F811
    extended = await _add_user(session_factory, **_on_hold())
    untouched = await _add_user(session_factory, **_on_hold())

    async def extend(db):
        await modify_user(db, await get_user(db, extended), UserModify(on_hold_timeout=dt.now(UTC) + td(days=7)))

    sync, removed = await _run_on_hold_job(session_factory, monkeypatch, action, extend)

    assert await _status(session_factory, extended) == UserStatus.on_hold
    if action == OnHoldTimeoutAction.delete:
        assert _synced(sync) == {extended: UserStatus.on_hold}
        assert [user.username for user in removed.call_args.args[0]] == [untouched]
    else:
        assert list(_synced(sync)) == [untouched]


@pytest.mark.asyncio
async def test_deleted_users_leave_the_nodes_when_the_kept_ones_cannot_be_sent(session_factory, monkeypatch):  # noqa: F811
    extended = await _add_user(session_factory, **_on_hold())
    untouched = await _add_user(session_factory, **_on_hold())

    async def extend(db):
        await modify_user(db, await get_user(db, extended), UserModify(on_hold_timeout=dt.now(UTC) + td(days=7)))

    failing_sync = AsyncMock(side_effect=RuntimeError("sync failed"))
    with pytest.raises(RuntimeError, match="sync failed"):
        await _run_on_hold_job(session_factory, monkeypatch, OnHoldTimeoutAction.delete, extend, failing_sync)

    async with session_factory() as db:
        assert await get_user(db, untouched) is None
    # The delete is committed, so its second removal must not depend on the other users of the batch
    assert [call.args[0].username for call in review_users.sync_remove_user.await_args_list] == [untouched]


@pytest.mark.asyncio
async def test_on_hold_job_uses_the_duration_of_an_edit(session_factory, monkeypatch):  # noqa: F811
    username = await _add_user(session_factory, **_on_hold())

    async def extend(db):
        await modify_user(db, await get_user(db, username), UserModify(on_hold_expire_duration=30 * 86400))

    await _run_on_hold_job(session_factory, monkeypatch, OnHoldTimeoutAction.activate, extend)

    async with session_factory() as db:
        user = await get_user(db, username)
        assert user.status == UserStatus.active
        assert user.expire > dt.now(UTC) + td(days=29)


@pytest.mark.asyncio
async def test_on_hold_job_does_nothing_when_every_user_was_edited(session_factory, monkeypatch):  # noqa: F811
    username = await _add_user(session_factory, **_on_hold())

    async def disable(db):
        await modify_user(db, await get_user(db, username), UserModify(status=UserStatus.disabled))

    sync, _ = await _run_on_hold_job(session_factory, monkeypatch, OnHoldTimeoutAction.activate, disable)

    sync.assert_not_awaited()
    assert await _status(session_factory, username) == UserStatus.disabled


async def _add_next_plan(session_factory, username: str, **values) -> None:  # noqa: F811
    async with session_factory() as db:
        user = await get_user(db, username)
        plan = {"user_template_id": None, "data_limit": 5000, "expire": 86400, **values}
        db.add(NextPlan(user_id=user.id, **plan))
        await db.commit()


async def _run_next_plans(session_factory, monkeypatch, status, usernames, edit) -> AsyncMock:  # noqa: F811
    sync = AsyncMock()
    monkeypatch.setattr(review_users, "general_settings", AsyncMock(return_value=General()))
    monkeypatch.setattr(review_users, "sync_users", sync)
    monkeypatch.setattr(review_users, "_notify_status_change", AsyncMock())
    monkeypatch.setattr(review_users, "_notify_next_plan", AsyncMock())
    async with session_factory() as job_db:
        users = [user for user in await SELECT[status](job_db) if user.username in usernames]
        assert len(users) == len(usernames)
        async with session_factory() as edit_db:
            await edit(edit_db)
        await review_users.apply_status_changes(job_db, users, status)
    return sync


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [UserStatus.expired, UserStatus.limited])
async def test_next_plan_waits_when_the_user_was_renewed(session_factory, monkeypatch, status):  # noqa: F811
    usernames = [await _add_user(session_factory, **ENDED[status]) for _ in range(3)]
    for username in usernames:
        await _add_next_plan(session_factory, username)
    renewed = usernames[1]

    async def renew(db):
        await modify_user(db, await get_user(db, renewed), RENEW[status])

    sync = await _run_next_plans(session_factory, monkeypatch, status, usernames, renew)

    async with session_factory() as db:
        users = {username: await get_user(db, username) for username in usernames}
    assert users[renewed].status == UserStatus.active
    assert users[renewed].next_plan is not None
    if status == UserStatus.expired:
        assert users[renewed].expire > dt.now(UTC) + td(days=29)
    else:
        assert (users[renewed].data_limit, users[renewed].used_traffic) == (1000, 200)
    # The users before and after it still get their plan
    for username in (usernames[0], usernames[2]):
        assert (users[username].data_limit, users[username].next_plan) == (5000, None)
    assert list(_synced(sync)) == [usernames[0], usernames[2]]


@pytest.mark.asyncio
@pytest.mark.parametrize("replaced", [True, False])
async def test_next_plan_that_was_changed_is_not_applied(session_factory, monkeypatch, replaced):  # noqa: F811
    username = await _add_user(session_factory, **ENDED[UserStatus.limited])
    await _add_next_plan(session_factory, username)
    new_plan = {"data_limit": 9000, "expire": 86400} if replaced else None

    async def change_plan(db):
        await modify_user(db, await get_user(db, username), UserModify(next_plan=new_plan))

    sync = await _run_next_plans(session_factory, monkeypatch, UserStatus.limited, [username], change_plan)

    sync.assert_not_awaited()
    async with session_factory() as db:
        user = await get_user(db, username)
        assert (user.data_limit, user.used_traffic) == (100, 200)
        assert (user.next_plan.data_limit if user.next_plan else None) == (9000 if replaced else None)


@pytest.mark.asyncio
async def test_next_plan_carries_over_the_traffic_of_an_edited_limit(session_factory, monkeypatch):  # noqa: F811
    ended = {"expire": dt.now(UTC) - td(days=2), "data_limit": 1000, "used_traffic": 200}
    username = await _add_user(session_factory, **ended)
    await _add_next_plan(session_factory, username, add_remaining_traffic=True)

    async def raise_limit(db):
        await modify_user(db, await get_user(db, username), UserModify(data_limit=3000))

    await _run_next_plans(session_factory, monkeypatch, UserStatus.expired, [username], raise_limit)

    async with session_factory() as db:
        assert (await get_user(db, username)).data_limit == 5000 + 3000 - 200


@pytest.mark.asyncio
async def test_next_plan_without_an_expire_replaces_the_expire_of_an_edit(session_factory, monkeypatch):  # noqa: F811
    username = await _add_user(session_factory, **ENDED[UserStatus.limited])
    await _add_next_plan(session_factory, username, expire=0)

    async def set_expire(db):
        await modify_user(db, await get_user(db, username), UserModify(expire=dt.now(UTC) + td(days=1)))

    await _run_next_plans(session_factory, monkeypatch, UserStatus.limited, [username], set_expire)

    async with session_factory() as db:
        user = await get_user(db, username)
        assert (user.status, user.data_limit, user.expire) == (UserStatus.active, 5000, None)


@pytest.mark.asyncio
async def test_on_hold_plan_does_not_start_with_an_earlier_connection(session_factory, monkeypatch):  # noqa: F811
    template_id, _ = await _add_wireguard_template(
        session_factory, status=UserStatusCreate.on_hold, expire_duration=86400
    )
    username = await _add_user(session_factory, **ENDED[UserStatus.expired])
    await _add_next_plan(session_factory, username, user_template_id=template_id)

    async def connect(db):
        await db.execute(update(User).where(User.username == username).values(online_at=dt.now(UTC)))
        await db.commit()

    await _run_next_plans(session_factory, monkeypatch, UserStatus.expired, [username], connect)

    async with session_factory() as db:
        user = await get_user(db, username)
        assert (user.status, user.online_at) == (UserStatus.on_hold, None)


async def _add_wireguard_template(session_factory, **values) -> tuple[int, dict[str, int]]:  # noqa: F811
    """A template whose group gives access to a WireGuard core, and two more groups."""
    async with session_factory() as db:
        inbound = ProxyInbound(tag="wg0")
        groups = [Group(name=name, inbounds=[inbound]) for name in ("plan", "before", "added")]
        template = UserTemplate(
            name="plan",
            username_prefix=None,
            username_suffix=None,
            extra_settings=None,
            groups=groups[:1],
            data_limit=5000,
            **values,
        )
        core = CoreConfig(name="wg", config={"interface_name": "wg0", "address": ["10.77.0.1/24"]}, type=CoreType.wg)
        db.add_all([inbound, *groups, template, core])
        await db.flush()
        await ensure_wireguard_subnet_pools(db)
        await db.commit()
        return template.id, {group.name: group.id for group in groups}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [UserStatus.expired, UserStatus.limited])
async def test_next_plan_keeps_the_credentials_of_a_revoke(session_factory, monkeypatch, status):  # noqa: F811
    template_id, _ = await _add_wireguard_template(session_factory)
    username = await _add_user(session_factory, **ENDED[status])
    await _add_next_plan(session_factory, username, user_template_id=template_id)
    revoked = {}

    async def revoke(db):
        revoked.update((await revoke_user_sub(db, await get_user(db, username))).proxy_settings)

    await _run_next_plans(session_factory, monkeypatch, status, [username], revoke)

    async with session_factory() as db:
        user = await get_user(db, username)
        assert (user.status, user.data_limit, user.next_plan) == (UserStatus.active, 5000, None)
        # The plan gives the user its peer IP and keys, and leaves the new credentials alone
        assert user.proxy_settings["wireguard"]["peer_ips"]
        assert {**user.proxy_settings, "wireguard": None} == {**revoked, "wireguard": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("edited_groups", [["before", "added"], ["added"], ["plan"]])
async def test_next_plan_replaces_the_groups_of_an_edit(session_factory, monkeypatch, edited_groups):  # noqa: F811
    template_id, group_ids = await _add_wireguard_template(session_factory)
    username = await _add_user(session_factory, **ENDED[UserStatus.expired])
    async with session_factory() as db:
        await modify_user(db, await get_user(db, username), UserModify(group_ids=[group_ids["before"]]))
    await _add_next_plan(session_factory, username, user_template_id=template_id)

    async def change_groups(db):
        edit = UserModify(group_ids=[group_ids[name] for name in edited_groups])
        await modify_user(db, await get_user(db, username), edit)

    await _run_next_plans(session_factory, monkeypatch, UserStatus.expired, [username], change_groups)

    async with session_factory() as db:
        user = await get_user(db, username)
        assert (user.status, user.next_plan) == (UserStatus.active, None)
        assert [group.name for group in user.groups] == ["plan"]
        assert len(user.proxy_settings["wireguard"]["peer_ips"]) == 1


@pytest.mark.asyncio
async def test_next_plan_does_not_wait_for_an_edit_of_the_old_group(session_factory, monkeypatch):  # noqa: F811
    """A group edit locks the group and then the subnets, which the plan has locked already."""
    template_id, group_ids = await _add_wireguard_template(session_factory)
    username = await _add_user(session_factory, **ENDED[UserStatus.expired])
    async with session_factory() as db:
        if db.get_bind().dialect.name == "sqlite":
            pytest.skip("SQLite has no row locks")
        await modify_user(db, await get_user(db, username), UserModify(group_ids=[group_ids["before"]]))
    await _add_next_plan(session_factory, username, user_template_id=template_id)

    async with session_factory() as group_edit:

        async def disable_group(_):
            await group_edit.execute(update(Group).where(Group.id == group_ids["before"]).values(is_disabled=True))

        run = _run_next_plans(session_factory, monkeypatch, UserStatus.expired, [username], disable_group)
        await asyncio.wait_for(run, timeout=20)
        await group_edit.commit()

    async with session_factory() as db:
        user = await get_user(db, username)
        assert (user.status, user.next_plan) == (UserStatus.active, None)
        assert [group.name for group in user.groups] == ["plan"]


@pytest.mark.asyncio
async def test_admin_can_apply_the_next_plan_of_a_user_that_has_not_ended(session_factory):  # noqa: F811
    username = await _add_user(session_factory, expire=dt.now(UTC) + td(days=30))
    await _add_next_plan(session_factory, username)

    async with session_factory() as db:
        user = await reset_user_by_next(db, await get_user(db, username))
        assert (user.status, user.data_limit, user.next_plan) == (UserStatus.active, 5000, None)
