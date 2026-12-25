from app import scheduler
from app.core.manager import core_manager
from app.db import GetDB
from app.db.crud.host import get_inbounds_not_in_tags, remove_inbounds
from app.utils.logger import get_logger
from config import job_settings, runtime_settings

logger = get_logger("jobs")


async def remove_old_inbounds():
    await core_manager.reload_from_db()
    if core_manager.broken_core_ids:
        # Their inbounds are unknown: removing them would take them out of the groups and hosts for good
        logger.warning(f"Old inbounds are kept, these cores cannot be loaded: {sorted(core_manager.broken_core_ids)}")
        return
    in_use_inbounds = await core_manager.get_inbounds()

    async with GetDB() as db:
        old_inbounds = await get_inbounds_not_in_tags(db, in_use_inbounds)

        await remove_inbounds(db, old_inbounds)

        for inbound in old_inbounds:
            logger.info(f"inbound {inbound.tag} removed.")


if runtime_settings.role.runs_scheduler:
    scheduler.add_job(
        remove_old_inbounds,
        "interval",
        seconds=job_settings.remove_old_inbounds_interval,
        coalesce=True,
        max_instances=1,
        id="remove_old_inbounds",
        replace_existing=True,
    )
