from app.models.user_template import UserTemplateResponse
from app.utils.helpers import escape_tg_html

from . import messages
from .utils import escape_html_template, send_notification

ENTITY = "user_template"


async def _send_user_template_change(user_template: UserTemplateResponse, by: str, template: str):
    name, prefix, suffix, by = escape_html_template(user_template, by)
    data = template.format(
        name=name,
        data_limit=user_template.data_limit,
        expire_duration=user_template.expire_duration,
        username_prefix=prefix,
        username_suffix=suffix,
        by=by,
    )
    await send_notification(ENTITY, data)


async def create_user_template(user_template: UserTemplateResponse, by: str):
    await _send_user_template_change(user_template, by, messages.CREATE_USER_TEMPLATE)


async def modify_user_template(user_template: UserTemplateResponse, by: str):
    await _send_user_template_change(user_template, by, messages.MODIFY_USER_TEMPLATE)


async def remove_user_template(name: str, by: str):
    name, by = escape_tg_html((name, by))
    data = messages.REMOVE_USER_TEMPLATE.format(name=name, by=by)
    await send_notification(ENTITY, data)
