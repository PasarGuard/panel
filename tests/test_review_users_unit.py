"""Expire/limit review jobs sync users in bulk instead of per row."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime as dt, timedelta as td
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event, inspect as sa_inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db import base
from app.db.crud.user import (
    get_active_to_expire_users,
    get_active_to_limited_users,
    get_on_hold_to_active_users,
    start_users_expire,
    update_users_status,
)
from app.db.models import (
    Admin,
    AdminRole,
    Group,
    NextPlan,
    User,
    UserStatus,
    UserUsageResetLogs,
    users_groups_association,
)
from app.jobs import review_users
from app.models.settings import General, HWIDSettings, OnHoldTimeoutAction
from app.models.user import UserNotificationResponse
from app.operation import OperatorType, user as user_module
from app.operation.subscription import SubscriptionOperation
from app.operation.user import UserOperation


@pytest.fixture(autouse=True)
def _default_general_settings(monkeypatch):
    # The jobs read panel settings; without this they would hit the app database (empty in unit tests)
    async def general_settings():
        return General()

    for module in (review_users, user_module):
        monkeypatch.setattr(module, "general_settings", general_settings)


def _user(user_id: int, *, next_plan=None) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=f"u{user_id}", next_plan=next_plan)


async def _update_status(_db, users, _status, *, condition=None):
    return users


@pytest.mark.asyncio
async def test_apply_status_changes_syncs_plain_users_in_one_call():
    users = [_user(1), _user(2), _user(3)]

    async def _validate(db_user, include_subscription_url=True):
        return SimpleNamespace(id=db_user.id, username=db_user.username)

    with (
        patch("app.jobs.review_users.update_users_status", side_effect=_update_status) as update_status,
        patch("app.jobs.review_users.sync_users", new_callable=AsyncMock) as sync,
        patch.object(review_users.user_operator, "validate_user", side_effect=_validate),
        patch("app.jobs.review_users.notification.bulk_user_status_change", new_callable=AsyncMock) as status_change,
        patch("app.jobs.review_users.reset_user_by_next", new_callable=AsyncMock) as reset_next,
    ):
        await review_users.apply_status_changes(AsyncMock(), users, UserStatus.expired)

    update_status.assert_awaited_once()
    assert update_status.await_args.args[1] == users
    sync.assert_awaited_once_with(users)
    reset_next.assert_not_called()
    status_change.assert_called_once()
    assert [user.id for user in status_change.call_args.args[0]] == [1, 2, 3]


@pytest.mark.asyncio
async def test_apply_status_changes_resets_next_plan_users_separately():
    next_plan = SimpleNamespace(data_limit=1)
    plain = _user(1)
    planned = _user(2, next_plan=next_plan)
    reset_user = _user(2)
    reset_user.status = UserStatus.active

    async def _validate(db_user, include_subscription_url=True):
        return SimpleNamespace(id=db_user.id, username=db_user.username)

    with (
        patch("app.jobs.review_users.update_users_status", side_effect=_update_status) as update_status,
        patch("app.jobs.review_users.sync_users", new_callable=AsyncMock) as sync,
        patch.object(review_users.user_operator, "validate_user", side_effect=_validate),
        patch("app.jobs.review_users.notification.bulk_user_status_change", new_callable=AsyncMock),
        patch(
            "app.jobs.review_users.notification.bulk_user_data_reset_by_next", new_callable=AsyncMock
        ) as reset_notify,
        patch(
            "app.jobs.review_users.reset_user_by_next", new_callable=AsyncMock, return_value=reset_user
        ) as reset_next,
    ):
        await review_users.apply_status_changes(AsyncMock(), [plain, planned], UserStatus.limited)

    update_status.assert_awaited_once()
    assert update_status.await_args.args[1] == [plain]
    reset_next.assert_awaited_once()
    assert [call.args[0] for call in sync.await_args_list] == [[plain], [reset_user]]
    reset_notify.assert_called_once()
    assert [user.id for user in reset_notify.call_args.args[0]] == [2]


@pytest.mark.asyncio
async def test_apply_status_changes_skips_status_update_when_already_active():
    users = [_user(1)]
    with (
        patch("app.jobs.review_users.update_users_status", new_callable=AsyncMock) as update_status,
        patch("app.jobs.review_users.sync_users", new_callable=AsyncMock) as sync,
        patch.object(
            review_users.user_operator,
            "validate_user",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(id=1, username="u1"),
        ),
        patch("app.jobs.review_users.notification.bulk_user_status_change", new_callable=AsyncMock),
    ):
        await review_users.apply_status_changes(AsyncMock(), users, UserStatus.active)

    update_status.assert_not_called()
    sync.assert_awaited_once_with(users)


@pytest.fixture
async def db_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(base.Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest.mark.asyncio
async def test_expire_query_skips_usage_logs(db_session):
    user = User(username="expiring", status=UserStatus.active)
    user.expire = dt.now(UTC) - td(hours=1)
    db_session.add(user)
    await db_session.flush()
    db_session.add(UserUsageResetLogs(user_id=user.id, used_traffic_at_reset=9))
    await db_session.commit()

    expired = await get_active_to_expire_users(db_session)
    assert len(expired) == 1
    assert "usage_logs" in sa_inspect(expired[0]).unloaded
    assert expired[0].lifetime_used_traffic == 9


@pytest.mark.asyncio
async def test_start_users_expire_updates_all_rows_in_one_statement(db_session):
    users = [
        User(username="hold1", status=UserStatus.on_hold, on_hold_expire_duration=3600),
        User(username="hold2", status=UserStatus.on_hold, on_hold_expire_duration=7200),
    ]
    db_session.add_all(users)
    await db_session.commit()

    updated = await start_users_expire(db_session, users)
    assert all(user.status == UserStatus.active for user in updated)
    assert all(user.on_hold_expire_duration is None for user in updated)
    assert updated[0].expire is not None
    assert updated[1].expire is not None


@pytest.mark.asyncio
async def test_start_users_expire_keeps_notification_validation_async_safe(db_session):
    user = User(
        username="hold-notify",
        status=UserStatus.on_hold,
        on_hold_expire_duration=3600,
        on_hold_timeout=dt.now(UTC) - td(minutes=1),
        used_traffic=100,
    )
    db_session.add(user)
    await db_session.flush()
    db_session.add(UserUsageResetLogs(user_id=user.id, used_traffic_at_reset=9))
    await db_session.commit()

    on_hold = await get_on_hold_to_active_users(db_session)
    assert len(on_hold) == 1
    assert "usage_logs" in sa_inspect(on_hold[0]).unloaded
    assert on_hold[0].lifetime_used_traffic == 109

    updated = await start_users_expire(db_session, on_hold)
    assert "usage_logs" in sa_inspect(updated[0]).unloaded
    validated = UserNotificationResponse.model_validate(updated[0])
    assert validated.lifetime_used_traffic == 109
    assert validated.status == UserStatus.active


async def _seed_review_user(
    db_session,
    *,
    username: str,
    status: UserStatus,
    used_traffic: int = 100,
    reseted: int = 9,
    data_limit: int | None = None,
    expire=None,
    on_hold_expire_duration: int | None = None,
    on_hold_timeout=None,
):
    role = AdminRole(
        name=f"role-{username}",
        is_owner=False,
        permissions={},
        limits={},
        features={},
        access={},
    )
    db_session.add(role)
    await db_session.flush()
    admin = Admin(username=f"admin-{username}", hashed_password="secret", role_id=role.id)
    group = Group(name=f"group-{username}", inbounds=[])
    user = User(
        username=username,
        status=status,
        used_traffic=used_traffic,
        data_limit=data_limit,
        on_hold_expire_duration=on_hold_expire_duration,
        on_hold_timeout=on_hold_timeout,
    )
    if expire is not None:
        user.expire = expire
    db_session.add_all([admin, group, user])
    await db_session.flush()
    user.admin_id = admin.id
    await db_session.execute(users_groups_association.insert().values(user_id=user.id, groups_id=group.id))
    if reseted:
        db_session.add(UserUsageResetLogs(user_id=user.id, used_traffic_at_reset=reseted))
    await db_session.commit()
    return user.id, admin.username, group.name, used_traffic + reseted


def _count_selects(engine):
    select_count = {"n": 0}

    def _count(_conn, _cursor, statement, *_args):
        if str(statement).lstrip().lower().startswith("select"):
            select_count["n"] += 1

    event.listen(engine.sync_engine, "before_cursor_execute", _count)
    return select_count, lambda: event.remove(engine.sync_engine, "before_cursor_execute", _count)


@pytest.mark.asyncio
async def test_on_hold_notification_keeps_groups_admin_and_issues_no_sql(db_session):
    await _seed_review_user(
        db_session,
        username="hold-full",
        status=UserStatus.on_hold,
        on_hold_expire_duration=3600,
        on_hold_timeout=dt.now(UTC) - td(minutes=1),
    )
    on_hold = await get_on_hold_to_active_users(db_session)
    updated = await start_users_expire(db_session, on_hold)
    user = updated[0]
    state = sa_inspect(user)
    assert "usage_logs" in state.unloaded
    assert "groups" not in state.unloaded
    assert "admin" not in state.unloaded

    select_count, stop = _count_selects(db_session.bind)
    try:
        validated = UserNotificationResponse.model_validate(user)
    finally:
        stop()

    assert select_count["n"] == 0
    assert validated.lifetime_used_traffic == 109
    assert validated.group_names == ["group-hold-full"]
    assert validated.admin is not None
    assert validated.admin.username == "admin-hold-full"


async def _assert_status_job_validation(db_session, users, status: UserStatus, lifetime: int):
    updated = await update_users_status(db_session, users, status)
    select_count, stop = _count_selects(db_session.bind)
    try:
        validated = [UserNotificationResponse.model_validate(user) for user in updated]
    finally:
        stop()
    assert select_count["n"] == 0
    assert {user.lifetime_used_traffic for user in validated} == {lifetime}
    assert all(user.status == status for user in validated)
    return validated


@pytest.mark.asyncio
async def test_expire_notification_validation_stays_async_safe(db_session):
    await _seed_review_user(
        db_session,
        username="expiring-full",
        status=UserStatus.active,
        expire=dt.now(UTC) - td(hours=1),
    )
    expired = await get_active_to_expire_users(db_session)
    assert len(expired) == 1
    await _assert_status_job_validation(db_session, expired, UserStatus.expired, 109)


@pytest.mark.asyncio
async def test_limit_notification_validation_stays_async_safe(db_session):
    await _seed_review_user(
        db_session,
        username="limited-full",
        status=UserStatus.active,
        used_traffic=50,
        reseted=10,
        data_limit=50,
    )
    limited = await get_active_to_limited_users(db_session)
    assert len(limited) == 1
    await _assert_status_job_validation(db_session, limited, UserStatus.limited, 60)


@pytest.mark.asyncio
async def test_wiped_lifetime_expression_does_not_lazy_load_usage_logs(db_session):
    await _seed_review_user(
        db_session,
        username="wiped-expr",
        status=UserStatus.on_hold,
        on_hold_expire_duration=3600,
        on_hold_timeout=dt.now(UTC) - td(minutes=1),
    )
    on_hold = await get_on_hold_to_active_users(db_session)
    user = on_hold[0]
    user.__dict__.pop("_reseted_usage_query", None)

    select_count, stop = _count_selects(db_session.bind)
    try:
        validated = UserNotificationResponse.model_validate(user)
    finally:
        stop()

    assert select_count["n"] == 0
    assert "usage_logs" in sa_inspect(user).unloaded
    assert validated.lifetime_used_traffic == user.used_traffic


@pytest.mark.asyncio
async def test_start_users_expire_validates_many_users_without_sql(db_session):
    for i in range(25):
        await _seed_review_user(
            db_session,
            username=f"hold-bulk-{i}",
            status=UserStatus.on_hold,
            used_traffic=100 + i,
            reseted=7,
            on_hold_expire_duration=3600,
            on_hold_timeout=dt.now(UTC) - td(minutes=1),
        )

    on_hold = await get_on_hold_to_active_users(db_session)
    assert len(on_hold) == 25
    updated = await start_users_expire(db_session, on_hold)

    select_count, stop = _count_selects(db_session.bind)
    try:
        validated = [UserNotificationResponse.model_validate(user) for user in updated]
    finally:
        stop()

    assert select_count["n"] == 0
    assert {user.lifetime_used_traffic for user in validated} == {107 + i for i in range(25)}
    assert all(user.status == UserStatus.active for user in validated)
    for _ in range(200):
        again = [UserNotificationResponse.model_validate(user) for user in updated]
        assert {user.lifetime_used_traffic for user in again} == {107 + i for i in range(25)}


@pytest.mark.asyncio
async def test_validate_user_after_on_hold_activation(db_session, monkeypatch):
    await _seed_review_user(
        db_session,
        username="hold-validate",
        status=UserStatus.on_hold,
        on_hold_expire_duration=3600,
        on_hold_timeout=dt.now(UTC) - td(minutes=1),
    )
    updated = await start_users_expire(db_session, await get_on_hold_to_active_users(db_session))

    async def _fake_url(user):
        return f"https://example.test/{user.username}"

    monkeypatch.setattr(UserOperation, "generate_subscription_url", staticmethod(_fake_url))
    validated = await UserOperation(OperatorType.SYSTEM).validate_user(updated[0])
    assert validated.lifetime_used_traffic == 109
    assert validated.subscription_url == "https://example.test/hold-validate"


@pytest.mark.asyncio
async def test_existing_hwid_skips_register_when_recently_used():
    op = SubscriptionOperation(OperatorType.API)
    existing = SimpleNamespace(last_used_at=dt.now(UTC) - td(seconds=30))
    settings = HWIDSettings(enabled=True, forced=False, fallback_limit=3)

    with (
        patch("app.operation.subscription.hwid_settings", new_callable=AsyncMock, return_value=settings),
        patch("app.operation.subscription.get_user_hwid_by_value", new_callable=AsyncMock, return_value=existing),
        patch("app.operation.subscription.register_user_hwid", new_callable=AsyncMock) as register,
    ):
        await op.validate_and_register_hwid(AsyncMock(), 1, None, None, "device-1", None, None, None)

    register.assert_not_called()


@pytest.mark.asyncio
async def test_existing_hwid_registers_when_stale():
    op = SubscriptionOperation(OperatorType.API)
    existing = SimpleNamespace(last_used_at=dt.now(UTC) - td(minutes=10))
    settings = HWIDSettings(enabled=True, forced=False, fallback_limit=3)

    with (
        patch("app.operation.subscription.hwid_settings", new_callable=AsyncMock, return_value=settings),
        patch("app.operation.subscription.get_user_hwid_by_value", new_callable=AsyncMock, return_value=existing),
        patch("app.operation.subscription.register_user_hwid", new_callable=AsyncMock) as register,
    ):
        await op.validate_and_register_hwid(AsyncMock(), 1, None, None, "device-1", "iOS", "16", "iPhone")

    register.assert_awaited_once()


async def _seed_on_hold_pair(db_session) -> tuple[int, int]:
    """One on-hold user that connected (timeout still days away) and one whose timeout passed unused."""
    now = dt.now(UTC)
    connected = User(
        username="hold-connected",
        status=UserStatus.on_hold,
        on_hold_expire_duration=30 * 86400,
        on_hold_timeout=now + td(days=7),
    )
    timed_out = User(
        username="hold-timed-out",
        status=UserStatus.on_hold,
        on_hold_expire_duration=30 * 86400,
        on_hold_timeout=now - td(minutes=1),
    )
    db_session.add_all([connected, timed_out])
    await db_session.flush()
    connected.edit_at = now - td(minutes=10)
    connected.online_at = now - td(minutes=1)
    await db_session.commit()
    return connected.id, timed_out.id


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [OnHoldTimeoutAction.disable, OnHoldTimeoutAction.delete])
async def test_on_hold_timeout_action_only_hits_users_whose_timeout_expired(db_session, action):
    connected_id, timed_out_id = await _seed_on_hold_pair(db_session)

    @asynccontextmanager
    async def _get_db():
        yield db_session

    async def _validate(db_user, include_subscription_url=True):
        return SimpleNamespace(id=db_user.id, username=db_user.username)

    with (
        patch.object(review_users, "GetDB", _get_db),
        patch.object(
            review_users,
            "general_settings",
            AsyncMock(return_value=SimpleNamespace(on_hold_timeout_action=action)),
        ),
        patch.object(review_users, "sync_users", AsyncMock()),
        patch.object(review_users, "sync_remove_user_awaited", AsyncMock()) as sync_remove,
        # The post-commit removal re-queue (if present) would serialize the stub users below.
        patch.object(review_users, "sync_remove_user", AsyncMock(), create=True),
        patch.object(review_users.user_operator, "validate_user", side_effect=_validate),
        patch("app.jobs.review_users.notification.bulk_user_status_change", AsyncMock()),
        patch("app.jobs.review_users.notification.bulk_remove_users", AsyncMock()),
    ):
        await review_users.on_hold_to_active_users_job()

    db_session.expire_all()
    rows = {user.id: user for user in (await db_session.execute(select(User))).scalars()}

    # A user who started using the service is activated, whatever the timeout action is.
    assert connected_id in rows
    assert rows[connected_id].status == UserStatus.active
    assert rows[connected_id].expire is not None
    assert rows[connected_id].on_hold_timeout is None

    if action == OnHoldTimeoutAction.delete:
        assert timed_out_id not in rows
        assert [call.args[0].id for call in sync_remove.await_args_list] == [timed_out_id]
    else:
        assert rows[timed_out_id].status == UserStatus.disabled
        sync_remove.assert_not_called()


@pytest.mark.asyncio
async def test_user_put_back_on_hold_by_activate_all_gets_the_timeout_action(db_session):
    from app.db.crud.bulk import activate_all_disabled_users

    now = dt.now(UTC)
    role = AdminRole(name="role-re-hold", is_owner=False, permissions={}, limits={}, features={}, access={})
    db_session.add(role)
    await db_session.flush()
    admin = Admin(username="re-hold-owner", hashed_password="x", role_id=role.id)
    db_session.add(admin)
    await db_session.flush()
    # It connected while on hold and was disabled before the review activated it; its timeout has passed since.
    user = User(
        username="re-held",
        status=UserStatus.disabled,
        admin_id=admin.id,
        on_hold_expire_duration=30 * 86400,
        on_hold_timeout=now - td(minutes=1),
    )
    db_session.add(user)
    await db_session.flush()
    user.created_at = now - td(days=3)
    seen_at = now - td(days=2)
    user.online_at = seen_at
    await db_session.commit()
    user_id = user.id

    await activate_all_disabled_users(db_session, admin)

    @asynccontextmanager
    async def _get_db():
        yield db_session

    async def _validate(db_user, include_subscription_url=True):
        return SimpleNamespace(id=db_user.id, username=db_user.username)

    with (
        patch.object(review_users, "GetDB", _get_db),
        patch.object(
            review_users,
            "general_settings",
            AsyncMock(return_value=SimpleNamespace(on_hold_timeout_action=OnHoldTimeoutAction.disable)),
        ),
        patch.object(review_users, "sync_users", AsyncMock()),
        patch.object(review_users.user_operator, "validate_user", side_effect=_validate),
        patch("app.jobs.review_users.notification.bulk_user_status_change", AsyncMock()),
    ):
        await review_users.on_hold_to_active_users_job()

    db_session.expire_all()
    stored = (await db_session.execute(select(User).where(User.id == user_id))).scalar_one()
    # Traffic from before it was put back on hold does not start its period.
    assert stored.status == UserStatus.disabled
    assert stored.expire is None
    # The last-online time is kept (the inactive-user cleanup reads it).
    assert stored.online_at.replace(tzinfo=UTC) == seen_at


@pytest.mark.asyncio
async def test_bad_next_plan_does_not_stall_other_next_plan_users(db_session):
    # Rows stored before next_plan expire was bounded (SQLite keeps any int) make reset_user_by_next overflow.
    ids = {}
    for name, expire in (("plan-before", 86400), ("plan-bad", 10**13), ("plan-after", 86400)):
        user_id, *_ = await _seed_review_user(
            db_session, username=name, status=UserStatus.active, used_traffic=200, data_limit=100
        )
        db_session.add(NextPlan(user_id=user_id, user_template_id=None, data_limit=1000, expire=expire))
        ids[name] = user_id
    await db_session.commit()

    @asynccontextmanager
    async def _get_db():
        yield db_session

    async def _validate(db_user, include_subscription_url=True):
        # Touches the loaded relations, so a user left expired by a rollback fails here.
        return UserNotificationResponse.model_validate(db_user)

    with (
        patch.object(review_users, "GetDB", _get_db),
        patch.object(review_users, "sync_users", AsyncMock()) as sync,
        patch.object(review_users.user_operator, "validate_user", side_effect=_validate),
        patch("app.jobs.review_users.notification.bulk_user_data_reset_by_next", AsyncMock()),
        patch("app.jobs.review_users.notification.bulk_user_status_change", AsyncMock()),
    ):
        await review_users.limit_users_job()

    assert sorted(user.id for user in sync.await_args.args[0]) == [ids["plan-before"], ids["plan-after"]]
    db_session.expire_all()
    rows = {user.username: user for user in (await db_session.execute(select(User))).scalars()}
    assert rows["plan-before"].data_limit == 1000
    assert rows["plan-after"].data_limit == 1000
    # The bad row is skipped untouched (and retried on the next run), not half-applied.
    assert rows["plan-bad"].data_limit == 100
    assert rows["plan-bad"].used_traffic == 200
    assert rows["plan-bad"].status == UserStatus.active
