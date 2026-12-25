from app.models.host import BaseHost
from app.utils.helpers import escape_ds_markdown, escape_ds_markdown_list

from . import colors, messages
from .utils import escape_md_host, send_embed

ENTITY = "host"


async def _send_host_change(host: BaseHost, by: str, template: dict, color: int):
    remark, address, inbound_tag, by = escape_md_host(host, by)
    await send_embed(
        ENTITY,
        template,
        color,
        remark=remark,
        address=address,
        inbound_tag=inbound_tag,
        port=host.port,
        id=host.id,
        by=by,
    )


async def create_host(host: BaseHost, by: str):
    await _send_host_change(host, by, messages.CREATE_HOST, colors.GREEN)


async def modify_host(host: BaseHost, by: str):
    await _send_host_change(host, by, messages.MODIFY_HOST, colors.YELLOW)


async def remove_host(host: BaseHost, by: str):
    remark, by = escape_ds_markdown_list((host.remark, by))
    await send_embed(
        ENTITY,
        messages.REMOVE_HOST,
        colors.RED,
        remark=remark,
        id=host.id,
        by=by,
    )


async def modify_hosts(by: str):
    by = escape_ds_markdown(by)
    await send_embed(
        ENTITY,
        messages.MODIFY_HOSTS,
        colors.CYAN,
        by=by,
    )
