from app.models.core import CoreResponse
from app.utils.helpers import escape_ds_markdown

from . import colors, messages
from .utils import escape_md_core, send_embed

ENTITY = "core"


async def _send_core_change(core: CoreResponse, by: str, template: dict, color: int):
    name, exclude_inbound_tags, fallbacks_inbound_tags, by = escape_md_core(core, by)
    await send_embed(
        ENTITY,
        template,
        color,
        name=name,
        exclude_inbound_tags=exclude_inbound_tags,
        fallbacks_inbound_tags=fallbacks_inbound_tags,
        id=core.id,
        by=by,
    )


async def create_core(core: CoreResponse, by: str):
    await _send_core_change(core, by, messages.CREATE_CORE, colors.GREEN)


async def modify_core(core: CoreResponse, by: str):
    await _send_core_change(core, by, messages.MODIFY_CORE, colors.YELLOW)


async def remove_core(core_id: int, by: str):
    by = escape_ds_markdown(by)
    await send_embed(
        ENTITY,
        messages.REMOVE_CORE,
        colors.RED,
        id=core_id,
        by=by,
    )
