from html import escape

from app.models.host import BaseHost
from app.utils.helpers import escape_tg_html

from . import messages
from .utils import escape_html_host, send_notification

ENTITY = "host"


async def _send_host_change(host: BaseHost, by: str, template: str):
    remark, address, tag, by = escape_html_host(host, by)
    data = template.format(remark=remark, address=address, tag=tag, port=host.port, id=host.id, by=by)
    await send_notification(ENTITY, data)


async def create_host(host: BaseHost, by: str):
    await _send_host_change(host, by, messages.CREATE_HOST)


async def modify_host(host: BaseHost, by: str):
    await _send_host_change(host, by, messages.MODIFY_HOST)


async def remove_host(host: BaseHost, by: str):
    remark, by = escape_tg_html((host.remark, by))
    data = messages.REMOVE_HOST.format(remark=remark, id=host.id, by=by)
    await send_notification(ENTITY, data)


async def modify_hosts(by: str):
    data = messages.MODIFY_HOSTS.format(by=escape(by))
    await send_notification(ENTITY, data)
