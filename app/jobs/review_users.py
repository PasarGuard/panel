import asyncio
from datetime import UTC, datetime as dt, timedelta as td

from sqlalchemy.ext.asyncio import AsyncSession

from app import notification, scheduler
from app.db import GetDB
from app.db.crud.user import (
    ON_HOLD_CONNECTED,
    ON_HOLD_READY,
    ON_HOLD_TIMED_OUT,
    REVIEW_CONDITIONS,
    bulk_create_notification_reminders,
    get_active_to_expire_users,
    get_active_to_limited_users,
    get_days_left_reached_users,
    get_on_hold_to_active_users,
    get_usage_percentage_reached_users,
    get_users_by_ids,
    reload_review_users,
    remove_users_matching,
    reset_user_by_next,
    start_users_expire,
    update_users_status,
)
from app.db.models import ReminderType, User, UserStatus
from app.jobs.dependencies import SYSTEM_ADMIN
from app.models.settings import OnHoldTimeoutAction, Webhook
from app.models.user import UserNotificationResponse
from app.node.sync import (
    remove_user as sync_remove_user,
    remove_user_awaited as sync_remove_user_awaited,
    sync_users,
)
from app.notification.user_details import UserEventReason
from app.operation import OperatorType
from app.operation.user import UserOperation
from app.settings import general_settings, notification_enable, notification_settings, webhook_settings
from app.utils.logger import get_logger
from config import job_settings, runtime_settings

logger = get_logger("review-users")
user_operator = UserOperation(operator_type=OperatorType.SYSTEM)


async def _notify_status_change(
    db_users: list[User], status: UserStatus, reason: UserEventReason | None = None
) -> None:
    users = [await user_operator.validate_user(db_user) for db_user in db_users]
    asyncio.create_task(notification.bulk_user_status_change(users, SYSTEM_ADMIN, reason))
    for user in users:
        logger.info(f'User "{user.username}" status changed to {status.value}')


async def _notify_next_plan(db_users: list[User]) -> None:
    users = [await user_operator.validate_user(db_user) for db_user in db_users]
    asyncio.create_task(notification.bulk_user_data_reset_by_next(users, SYSTEM_ADMIN))
    for user in users:
        logger.info(f'User "{user.username}" next plan activated')


async def apply_status_changes(
    db: AsyncSession, users: list[User], status: UserStatus, reason: UserEventReason | None = None
) -> None:
    """Bulk-sync status changes, only walking next-plan users one by one."""
    if not users:
        return

    next_plan_users: list[User] = []
    plain_users: list[User] = []
    for user in users:
        if user.next_plan is not None and status in (UserStatus.expired, UserStatus.limited):
            next_plan_users.append(user)
        else:
            plain_users.append(user)

    if plain_users:
        if status in (UserStatus.expired, UserStatus.limited):
            # A user renewed or reset since the job selected it stays active
            plain_users = await update_users_status(db, plain_users, status, condition=REVIEW_CONDITIONS[status])
        if plain_users:
            await sync_users(plain_users)
            await _notify_status_change(plain_users, status, reason)

    if not next_plan_users:
        return

    # Read these up front: a rollback below expires every loaded user, primary keys included.
    user_ids = [db_user.id for db_user in next_plan_users]
    usernames = [db_user.username for db_user in next_plan_users]
    reset_ids: list[int] = []
    reset_users: list[User] = []
    for index, (db_user, username) in enumerate(zip(next_plan_users, usernames)):
        try:
            reset_user = await reset_user_by_next(
                db,
                db_user,
                clean_chart_data=(await general_settings()).usage.reset_usage_clean_chart_data,
                condition=REVIEW_CONDITIONS[status],
            )
        except Exception:
            # One bad next plan must not stall every user after it: skip it, the next run retries it.
            logger.exception(f'Failed to activate next plan of user "{username}", skipped')
            reset_user = None
        if reset_user is None:
            # Also a user renewed since the job selected it: it keeps its next plan
            await db.rollback()
            await reload_review_users(db, reset_ids + user_ids[index + 1 :])
            continue
        reset_users.append(reset_user)
        reset_ids.append(user_ids[index])
    if not reset_users:
        return
    await sync_users(reset_users)
    await _notify_next_plan(reset_users)


async def expire_users_job():
    async with GetDB() as db:
        if expired_users := await get_active_to_expire_users(db):
            await apply_status_changes(db, expired_users, UserStatus.expired)


async def limit_users_job():
    async with GetDB() as db:
        if limited_users := await get_active_to_limited_users(db):
            await apply_status_changes(db, limited_users, UserStatus.limited)


async def remove_on_hold_users(db: AsyncSession, db_users: list[User]):
    users = [await user_operator.validate_user(db_user, include_subscription_url=False) for db_user in db_users]

    # Await node cleanup for every user before touching the database.
    # If the node update fails (serialization error, NATS publish failure, etc.)
    # an exception is raised here and nothing is deleted, leaving the
    # rows intact so the next job cycle can retry.
    for user in users:
        await sync_remove_user_awaited(user)

    # Node updates confirmed – now commit the database deletions atomically.
    # A user edited since the job selected it is kept, and goes back to the nodes.
    removed_ids = await remove_users_matching(db, [user.id for user in users], ON_HOLD_TIMED_OUT)
    kept_ids = [user.id for user in users if user.id not in removed_ids]
    removed_users = [user for user in users if user.id in removed_ids]

    # A delivery re-reads the database, so one that ran before the commit sent
    # these users as still on hold. Queue the removals again now that they are gone,
    # before the kept users: loading or sending those can fail.
    for user in removed_users:
        await sync_remove_user(user)

    # Notifications and logging run after successful removal, same as before.
    if removed_users:
        asyncio.create_task(
            notification.bulk_remove_users(removed_users, SYSTEM_ADMIN, UserEventReason.on_hold_timeout)
        )
    for user in removed_users:
        logger.info(f'User "{user.username}" removed after on-hold timeout')

    if kept_ids:
        kept_users = await get_users_by_ids(
            db,
            kept_ids,
            load_admin_role=True,
            load_group_inbounds=True,
            load_usage_logs=False,
            populate_existing=True,
        )
        await sync_users(kept_users)


async def on_hold_to_active_users_job():
    async with GetDB() as db:
        if on_hold_users := await get_on_hold_to_active_users(db):
            settings = await general_settings()

            # The selector returns users that came online and users whose on-hold timeout passed with no
            # traffic since their last edit. The timeout action is only for the latter: a user who started
            # using the service is always activated.
            timed_out_users: list[User] = []
            condition = ON_HOLD_READY
            if settings.on_hold_timeout_action != OnHoldTimeoutAction.activate:
                timed_out_users = [user for user in on_hold_users if not user.came_online]
                on_hold_users = [user for user in on_hold_users if user.came_online]
                condition = ON_HOLD_CONNECTED

            if on_hold_users:
                updated_users = await start_users_expire(db, on_hold_users, condition=condition)
                await apply_status_changes(db, updated_users, UserStatus.active)

            if timed_out_users:
                match settings.on_hold_timeout_action:
                    case OnHoldTimeoutAction.disable:
                        updated_users = await update_users_status(
                            db, timed_out_users, UserStatus.disabled, condition=ON_HOLD_TIMED_OUT
                        )
                        await apply_status_changes(
                            db, updated_users, UserStatus.disabled, UserEventReason.on_hold_timeout
                        )
                    case OnHoldTimeoutAction.delete:
                        await remove_on_hold_users(db, timed_out_users)


async def _chat_reminder_thresholds(enabled: bool, thresholds: list[int]) -> list[int]:
    """Returns the thresholds a Telegram/Discord reminder job should check; empty means skip the run."""
    if not (enabled and thresholds):
        return []
    channels = await notification_settings()
    return thresholds if channels.notify_telegram or channels.notify_discord else []


async def _usage_percent_webhooks():
    settings: Webhook = await webhook_settings()
    if not settings.enable:
        return
    async with GetDB() as db:
        for percent in settings.usage_percent:
            users = await get_usage_percentage_reached_users(db, percent)

            webhook_data = []
            reminder_data = []

            for user in users:
                usage_percentage = user.usage_percentage
                user_model = UserNotificationResponse.model_validate(user)

                webhook_data.append(
                    notification.wh.ReachedUsagePercent(
                        username=user_model.username, user=user_model, used_percent=usage_percentage
                    )
                )

                # Prepare reminder data for bulk insert
                reminder_data.append(
                    {
                        "user_id": user.id,
                        "type": ReminderType.data_usage,
                        "threshold": percent,
                        "expires_at": user.expire if user.expire else None,
                    }
                )

            # Bulk create notification reminders
            if reminder_data:
                await bulk_create_notification_reminders(db, reminder_data)

            if webhook_data:
                await notification.wh.bulk_notify(webhook_data)


async def _usage_percent_chat_reminders():
    enable = await notification_enable()
    thresholds = await _chat_reminder_thresholds(enable.percentage_reached, enable.percentage_reached_thresholds)
    if not thresholds:
        return
    users, extras, reminder_data = {}, {}, []
    async with GetDB() as db:
        # Ascending, so a user past several thresholds is listed once with the highest one.
        for percent in sorted(thresholds):
            for user in await get_usage_percentage_reached_users(db, percent, for_chat=True):
                users[user.id] = UserNotificationResponse.model_validate(user)
                extras[user.id] = {"threshold": percent}
                reminder_data.append(
                    {
                        "user_id": user.id,
                        "type": ReminderType.data_usage,
                        "threshold": percent,
                        "expires_at": user.expire if user.expire else None,
                        "for_chat": True,
                    }
                )
        if reminder_data:
            await bulk_create_notification_reminders(db, reminder_data)
    if users:
        asyncio.create_task(notification.user_reminders(list(users.values()), "usage_reminder", extras))


async def usage_percent_notification_job():
    await _usage_percent_webhooks()
    await _usage_percent_chat_reminders()


async def _days_left_webhooks():
    settings: Webhook = await webhook_settings()
    if not settings.enable:
        return
    async with GetDB() as db:
        for days in settings.days_left:
            users = await get_days_left_reached_users(db, days)

            webhook_data = []
            reminder_data = []

            for user in users:
                days_left = user.days_left
                user_model = UserNotificationResponse.model_validate(user)

                webhook_data.append(
                    notification.wh.ReachedDaysLeft(username=user_model.username, user=user_model, days_left=days_left)
                )

                # Prepare reminder data for bulk insert
                reminder_data.append(
                    {
                        "user_id": user.id,
                        "type": ReminderType.expiration_date,
                        "threshold": days,
                        "expires_at": user.expire,
                    }
                )

            # Bulk create notification reminders
            if reminder_data:
                await bulk_create_notification_reminders(db, reminder_data)

            if webhook_data:
                await notification.wh.bulk_notify(webhook_data)


async def _days_left_chat_reminders():
    enable = await notification_enable()
    thresholds = await _chat_reminder_thresholds(enable.days_left, enable.days_left_thresholds)
    if not thresholds:
        return
    users, reminder_data = {}, []
    async with GetDB() as db:
        for days in thresholds:
            for user in await get_days_left_reached_users(db, days, for_chat=True):
                users[user.id] = UserNotificationResponse.model_validate(user)
                reminder_data.append(
                    {
                        "user_id": user.id,
                        "type": ReminderType.expiration_date,
                        "threshold": days,
                        "expires_at": user.expire,
                        "for_chat": True,
                    }
                )
        if reminder_data:
            await bulk_create_notification_reminders(db, reminder_data)
    if users:
        asyncio.create_task(notification.user_reminders(list(users.values()), "expiry_reminder"))


async def days_left_notification_job():
    await _days_left_webhooks()
    await _days_left_chat_reminders()


if runtime_settings.role.runs_scheduler:
    now = dt.now(UTC)
    interval = int(job_settings.review_users_interval / 5)

    # Register each job separately
    scheduler.add_job(
        expire_users_job,
        "interval",
        seconds=job_settings.review_users_interval,
        coalesce=True,
        max_instances=1,
        start_date=now,
        id="expire_users",
        replace_existing=True,
    )
    scheduler.add_job(
        limit_users_job,
        "interval",
        seconds=job_settings.review_users_interval,
        coalesce=True,
        max_instances=1,
        start_date=now + td(seconds=interval),
        id="limit_users",
        replace_existing=True,
    )
    scheduler.add_job(
        on_hold_to_active_users_job,
        "interval",
        seconds=job_settings.review_users_interval,
        coalesce=True,
        max_instances=1,
        start_date=now + td(seconds=interval * 2),
        id="on_hold_to_active_users",
        replace_existing=True,
    )
    scheduler.add_job(
        usage_percent_notification_job,
        "interval",
        seconds=job_settings.review_users_interval,
        coalesce=True,
        max_instances=1,
        start_date=now + td(seconds=interval * 3),
        id="usage_percent_notification",
        replace_existing=True,
    )
    scheduler.add_job(
        days_left_notification_job,
        "interval",
        seconds=job_settings.review_users_interval,
        coalesce=True,
        max_instances=1,
        start_date=now + td(seconds=interval * 4),
        id="days_left_notification",
        replace_existing=True,
    )
