from app.models.user_template import UserTemplateResponse
from app.utils.helpers import escape_ds_markdown_list

from . import colors, messages
from .utils import escape_md_template, send_embed

ENTITY = "user_template"


async def _send_user_template_change(user_template: UserTemplateResponse, by: str, template: dict, color: int):
    name, username_prefix, username_suffix, by = escape_md_template(user_template, by)
    await send_embed(
        ENTITY,
        template,
        color,
        name=name,
        data_limit=user_template.data_limit,
        expire_duration=user_template.expire_duration,
        username_prefix=username_prefix,
        username_suffix=username_suffix,
        by=by,
    )


async def create_user_template(user_tempelate: UserTemplateResponse, by: str):
    await _send_user_template_change(user_tempelate, by, messages.CREATE_USER_TEMPLATE, colors.GREEN)


async def modify_user_template(user_template: UserTemplateResponse, by: str):
    await _send_user_template_change(user_template, by, messages.MODIFY_USER_TEMPLATE, colors.YELLOW)


async def remove_user_template(name: str, by: str):
    name, by = escape_ds_markdown_list((name, by))
    await send_embed(
        ENTITY,
        messages.REMOVE_USER_TEMPLATE,
        colors.RED,
        name=name,
        by=by,
    )
