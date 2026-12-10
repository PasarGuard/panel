from html import escape

from app.models.group import GroupResponse
from app.utils.helpers import escape_tg_html

from . import messages
from .utils import send_notification

ENTITY = "group"


async def _send_group_change(group: GroupResponse, by: str, template: str):
    name, by = escape_tg_html((group.name, by))
    data = template.format(
        name=name,
        inbound_tags=", ".join(escape_tg_html(tuple(group.inbound_tags or ()))),
        host_ids=", ".join(str(host_id) for host_id in group.host_ids or ()),
        is_disabled=group.is_disabled,
        status="Disabled" if group.is_disabled else "Enabled",
        id=group.id,
        by=by,
    )
    await send_notification(ENTITY, data)


async def create_group(group: GroupResponse, by: str):
    await _send_group_change(group, by, messages.CREATE_GROUP)


async def modify_group(group: GroupResponse, by: str):
    await _send_group_change(group, by, messages.MODIFY_GROUP)


async def remove_group(group_id: int, by: str):
    data = messages.REMOVE_GROUP.format(id=group_id, by=escape(by))
    await send_notification(ENTITY, data)
