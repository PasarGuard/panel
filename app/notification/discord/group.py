from app.models.group import GroupResponse
from app.utils.helpers import escape_ds_markdown, escape_ds_markdown_list

from . import colors, messages
from .utils import send_embed

ENTITY = "group"


async def _send_group_change(group: GroupResponse, by: str, template: dict, color: int):
    name, by = escape_ds_markdown_list((group.name, by))
    await send_embed(
        ENTITY,
        template,
        color,
        name=name,
        inbound_tags=group.inbound_tags,
        host_ids=group.host_ids,
        is_disabled=group.is_disabled,
        status="Disabled" if group.is_disabled else "Enabled",
        id=group.id,
        by=by,
    )


async def create_group(group: GroupResponse, by: str):
    await _send_group_change(group, by, messages.CREATE_GROUP, colors.GREEN)


async def modify_group(group: GroupResponse, by: str):
    await _send_group_change(group, by, messages.MODIFY_GROUP, colors.YELLOW)


async def remove_group(group_id: int, by: str):
    by = escape_ds_markdown(by)
    await send_embed(
        ENTITY,
        messages.REMOVE_GROUP,
        colors.RED,
        id=group_id,
        by=by,
    )
