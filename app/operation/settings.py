import asyncio

from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.crud.settings import get_settings, modify_settings
from app.models.admin import AdminDetails
from app.models.settings import HIDDEN_TOKEN, SETTINGS_INPUT_CONTEXT, General, SettingsSchema, Subscription
from app.nats.message import MessageTopic
from app.nats.router import router
from app.notification.client import define_client
from app.settings import refresh_caches
from app.telegram import startup_telegram_bot
from app.utils.single_flight_cache import run_shielded

from . import BaseOperation


def _hide_bot_credentials(settings: SettingsSchema, viewer: AdminDetails) -> SettingsSchema:
    """The bot tokens and the webhook secret are credentials: only the owner may read them."""
    if viewer.is_owner:
        return settings
    notifications = settings.notification_settings
    if notifications and notifications.telegram_api_token:
        notifications = notifications.model_copy(update={"telegram_api_token": HIDDEN_TOKEN})
    return settings.model_copy(update={"telegram": None, "notification_settings": notifications})


class SettingsOperation(BaseOperation):
    @staticmethod
    async def reset_services(old_settings: SettingsSchema, new_settings: SettingsSchema):
        if new_settings.telegram != old_settings.telegram:
            await startup_telegram_bot()
        # When webhooks are disabled, send_notifications() already returns early
        # Pending webhook notifications will be processed when webhooks are re-enabled
        if old_settings.notification_settings.proxy_url != new_settings.notification_settings.proxy_url:
            await define_client()

    @staticmethod
    async def _sync_settings_cache() -> None:
        await refresh_caches()
        # Publish settings update via NATS (all workers will refresh their caches)
        await router.publish(MessageTopic.SETTING, {"action": "refresh"})

    async def get_settings(self, db: AsyncSession, admin: AdminDetails) -> SettingsSchema:
        return _hide_bot_credentials(SettingsSchema.model_validate(await get_settings(db)), admin)

    @staticmethod
    def validate_input(modify: SettingsSchema) -> None:
        """Run the checks that only apply to new input (stored settings are loaded without them)."""
        try:
            SettingsSchema.model_validate(modify.model_dump(exclude_none=True), context=SETTINGS_INPUT_CONTEXT)
        except ValidationError as exc:
            raise RequestValidationError(
                [{**error, "loc": ("body", *error["loc"])} for error in exc.errors(include_url=False)]
            ) from None

    async def modify_settings(self, db: AsyncSession, modify: SettingsSchema, admin: AdminDetails) -> SettingsSchema:
        if modify.telegram is not None and not admin.is_owner:
            await self.raise_error(message="Only the owner can change the Telegram settings", code=403)

        db_settings = await get_settings(db, for_update=True)
        old_settings = SettingsSchema.model_validate(db_settings)
        notifications = modify.notification_settings
        if notifications and notifications.telegram_api_token == HIDDEN_TOKEN:
            notifications.telegram_api_token = old_settings.notification_settings.telegram_api_token
        self.validate_input(modify)

        if modify.general and modify.general.custom_variables is not None:
            subscription = modify.subscription or Subscription.model_validate(db_settings.subscription)
            modify.subscription = subscription.model_copy(update={"custom_variables": modify.general.custom_variables})
            # Rebuilt from the sent fields only, so the stored general section keeps the rest
            modify.general = General.model_validate(
                modify.general.model_dump(exclude_unset=True, exclude={"custom_variables"})
            )

        try:
            db_settings = await modify_settings(db, db_settings, modify)
        except ValidationError as exc:
            await self.raise_error(message=str(exc), code=400, db=db)
        new_settings = SettingsSchema.model_validate(db_settings)
        if new_settings.general and new_settings.subscription:
            new_settings.general.custom_variables = new_settings.subscription.custom_variables

        # The save is committed; end the transaction db.refresh() opened so the reloads below
        # do not wait for a second pooled connection while this request holds one.
        await db.commit()
        await run_shielded(self._sync_settings_cache())
        asyncio.create_task(self.reset_services(old_settings, new_settings))

        return _hide_bot_credentials(new_settings, admin)

    async def get_general_settings(self, db: AsyncSession):
        settings = await get_settings(db)
        general = General.model_validate(settings.general)
        subscription = Subscription.model_validate(settings.subscription)
        return general.model_copy(update={"custom_variables": subscription.custom_variables})
