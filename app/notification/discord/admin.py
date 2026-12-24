from app.models.admin import AdminDetails
from app.models.settings import NotificationSettings
from app.notification.client import send_discord_webhook
from app.notification.helpers import mask_password
from app.settings import notification_settings
from app.utils.helpers import escape_ds_markdown_list
from app.utils.system import readable_size

from . import colors, messages
from .utils import send_embed

ENTITY = "admin"


async def _send_admin_change(admin: AdminDetails, by: str, template: dict, color: int):
    username, by = escape_ds_markdown_list((admin.username, by))
    await send_embed(
        ENTITY,
        template,
        color,
        username=username,
        role=admin.role.name if admin.role else "unknown",
        status=admin.status.value,
        used_traffic=admin.used_traffic,
        by=by,
    )


async def create_admin(admin: AdminDetails, by: str):
    await _send_admin_change(admin, by, messages.CREATE_ADMIN, colors.GREEN)


async def modify_admin(admin: AdminDetails, by: str):
    await _send_admin_change(admin, by, messages.MODIFY_ADMIN, colors.YELLOW)


async def remove_admin(username: str, by: str):
    username, by = escape_ds_markdown_list((username, by))
    await send_embed(
        ENTITY,
        messages.REMOVE_ADMIN,
        colors.RED,
        username=username,
        by=by,
    )


async def admin_reset_usage(admin: AdminDetails, by: str):
    username, by = escape_ds_markdown_list((admin.username, by))
    await send_embed(
        ENTITY,
        messages.ADMIN_RESET_USAGE,
        colors.CYAN,
        username=username,
        by=by,
    )


async def admin_usage_limit_reached(admin: AdminDetails, usage_percentage: int, threshold: int):
    username = escape_ds_markdown_list((admin.username,))[0]
    message = {**messages.ADMIN_USAGE_LIMIT_REACHED}
    message["description"] = message["description"].format(
        username=username,
        used_traffic=readable_size(admin.used_traffic),
        data_limit=readable_size(admin.data_limit) if admin.data_limit else "Unlimited",
        usage_percentage=usage_percentage,
        threshold=threshold,
    )
    data = {
        "content": "",
        "embeds": [message],
    }
    data["embeds"][0]["color"] = colors.YELLOW
    settings: NotificationSettings = await notification_settings()
    if settings.notify_discord and admin.discord_webhook:
        await send_discord_webhook(data, admin.discord_webhook)


async def admin_login(username: str, password: str, client_ip: str, success: bool):
    username, password = escape_ds_markdown_list((username, mask_password(password)))
    await send_embed(
        ENTITY,
        messages.ADMIN_LOGIN,
        colors.GREEN if success else colors.RED,
        include_content=False,
        username=username,
        password="🔒" if success else password,
        client_ip=client_ip,
        status="Successful" if success else "Failed",
    )
