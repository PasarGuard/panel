from html import escape

from app.models.core import CoreResponse

from . import messages
from .utils import escape_html_core, send_notification

ENTITY = "core"


async def _send_core_change(core: CoreResponse, by: str, template: str):
    name, exclude_tags, fallback_tags, by = escape_html_core(core, by)
    data = template.format(
        name=name, exclude_inbound_tags=exclude_tags, fallbacks_inbound_tags=fallback_tags, id=core.id, by=by
    )
    await send_notification(ENTITY, data)


async def create_core(core: CoreResponse, by: str):
    await _send_core_change(core, by, messages.CREATE_CORE)


async def modify_core(core: CoreResponse, by: str):
    await _send_core_change(core, by, messages.MODIFY_CORE)


async def remove_core(core_id: int, by: str):
    data = messages.REMOVE_CORE.format(id=core_id, by=escape(by))
    await send_notification(ENTITY, data)
