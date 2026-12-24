from app.models.core import CoreResponse
from app.models.host import BaseHost
from app.models.user import UserNotificationResponse
from app.models.user_template import UserTemplateResponse
from app.notification.client import send_telegram_message
from app.notification.helpers import get_telegram_channel
from app.notification.user_details import MODIFY_CURRENT, MODIFY_DIFF, change_rows, user_rows
from app.settings import notification_settings
from app.utils.helpers import escape_tg_html


def escape_html_user(user: UserNotificationResponse, by: str) -> tuple[str, str, str]:
    """Escapes HTML special characters in user and by strings."""
    return escape_tg_html((user.username, user.admin.username if user.admin else "None", by))


def escape_html_host(host: BaseHost, by: str) -> tuple[str, str, str, str]:
    """Escapes HTML special characters in host and by strings."""
    return escape_tg_html((host.remark, host.address_str, host.inbound_tag, by))


def escape_html_template(template: UserTemplateResponse, by: str) -> tuple[str, str, str, str]:
    """Escapes HTML special characters in template and by strings."""
    return escape_tg_html(
        (
            template.name,
            template.username_prefix if template.username_prefix else "",
            template.username_suffix if template.username_suffix else "",
            by,
        )
    )


def escape_html_core(core: CoreResponse, by: str) -> tuple[str, str, str, str]:
    """Escapes HTML special characters in core and by strings."""
    return escape_tg_html((core.name, core.exclude_tags, core.fallback_tags, by))


def user_details_html(user: UserNotificationResponse, fields: tuple[str, ...], **extra) -> str:
    """Renders the user detail rows, each on its own line, ready to follow the username line."""
    return "".join(
        f"\n<b>{label}:</b> <code>{value}</code>"
        for label, value in (escape_tg_html(row) for row in user_rows(user, fields, **extra))
    )


def user_changes_html(user: UserNotificationResponse, previous: UserNotificationResponse) -> str:
    """Renders what a modify changed, then the current fields that did not change."""
    changes = change_rows(previous, user, MODIFY_DIFF)
    changed = {name for name, *_ in changes}
    lines = "".join(
        f"\n<b>{label}:</b> <code>{old}</code> → <code>{new}</code>"
        for label, old, new in (escape_tg_html(change[1:]) for change in changes)
    )
    return lines + user_details_html(user, tuple(name for name in MODIFY_CURRENT if name not in changed))


async def send_notification(entity: str, data: str) -> None:
    settings = await notification_settings()
    if settings.notify_telegram:
        chat_id, topic_id = get_telegram_channel(settings, entity)
        await send_telegram_message(data, chat_id, topic_id)
