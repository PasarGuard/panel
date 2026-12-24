from sqlalchemy import bindparam, delete, func, select

from app import scheduler
from app.db import GetDB
from app.db.models import UserSubscriptionUpdate
from app.settings import subscription_settings
from app.subscription.sub_update_buffer import flush_user_sub_updates
from app.utils.logger import get_logger
from config import job_settings, runtime_settings

logger = get_logger("jobs")

USERS_PER_DELETE = 1000


async def cleanup_user_subscription_updates():
    """Clean up excess user subscription updates."""

    clients_limit = (await subscription_settings()).clients_limit
    # 0 or less keeps every update
    if clients_limit <= 0:
        return

    await flush_user_sub_updates()

    async with GetDB() as db:
        if db.bind.dialect.name in ("mysql", "mariadb"):
            # Under REPEATABLE READ the delete also locks the gaps between the rows it reads, and the buffered
            # subscription-update inserts deadlock on them. READ COMMITTED takes no gap locks here.
            await db.connection(execution_options={"isolation_level": "READ COMMITTED"})

        # Find the users over the limit first: usually there are few or none, and then no DELETE runs at all.
        over_limit = (
            await db.scalars(
                select(UserSubscriptionUpdate.user_id)
                .group_by(UserSubscriptionUpdate.user_id)
                .having(func.count(UserSubscriptionUpdate.id) > clients_limit)
            )
        ).all()

        deleted = 0
        for start in range(0, len(over_limit), USERS_PER_DELETE):
            # The ids are rendered into the statement: asyncpg rejects more than 32767 bind parameters.
            user_ids = bindparam(
                None, list(over_limit[start : start + USERS_PER_DELETE]), expanding=True, literal_execute=True
            )
            # Rank these users' updates newest first and delete everything past the limit. Window functions need
            # SQLite 3.25+, MySQL 8.0+ or MariaDB 10.2+. Reading from the derived table also lets MySQL delete from
            # the table the subquery reads.
            ranked = (
                select(
                    UserSubscriptionUpdate.id,
                    func.row_number()
                    .over(
                        partition_by=UserSubscriptionUpdate.user_id,
                        order_by=(UserSubscriptionUpdate.created_at.desc(), UserSubscriptionUpdate.id.desc()),
                    )
                    .label("rn"),
                )
                .where(UserSubscriptionUpdate.user_id.in_(user_ids))
                .subquery()
            )
            result = await db.execute(
                delete(UserSubscriptionUpdate)
                .where(UserSubscriptionUpdate.id.in_(select(ranked.c.id).where(ranked.c.rn > clients_limit)))
                .execution_options(synchronize_session=False)
            )
            deleted += result.rowcount
        await db.commit()

        if deleted:
            logger.info(f"Cleaned up {deleted} old subscription updates")
        else:
            logger.info("No users with excess subscription updates")


if runtime_settings.role.runs_scheduler:
    # Schedule the cleanup job to run every few minutes
    scheduler.add_job(
        cleanup_user_subscription_updates,
        "interval",
        seconds=job_settings.cleanup_subscription_updates_interval,
        max_instances=1,
        id="cleanup_user_subscription_updates",
        replace_existing=True,
    )
