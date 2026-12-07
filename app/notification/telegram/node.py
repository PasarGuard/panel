from html import escape

from app.models.node import NodeNotification, NodeResponse
from app.utils.helpers import escape_tg_html
from app.utils.system import readable_size

from . import messages
from .utils import send_notification

ENTITY = "node"


async def _send_node_change(node: NodeResponse, by: str, template: str):
    name, address, by = escape_tg_html((node.name, node.address, by))
    data = template.format(id=node.id, name=name, address=address, port=node.port, by=by)
    await send_notification(ENTITY, data)


async def create_node(node: NodeResponse, by: str):
    await _send_node_change(node, by, messages.CREATE_NODE)


async def modify_node(node: NodeResponse, by: str):
    await _send_node_change(node, by, messages.MODIFY_NODE)


async def remove_node(node: NodeResponse, by: str):
    name, by = escape_tg_html((node.name, by))
    data = messages.REMOVE_NODE.format(id=node.id, name=name, by=by)
    await send_notification(ENTITY, data)


async def _send_node_connection(node: NodeNotification, template: str):
    name, node_version, core_version = escape_tg_html((node.name, str(node.node_version), str(node.core_version)))
    data = template.format(name=name, node_version=node_version, core_version=core_version, id=node.id)
    await send_notification(ENTITY, data)


async def connect_node(node: NodeNotification):
    await _send_node_connection(node, messages.CONNECT_NODE)


async def recovered_node(node: NodeNotification):
    await _send_node_connection(node, messages.RECOVERED_NODE)


async def error_node(node: NodeNotification):
    name, message = escape_tg_html((node.name, node.message))
    data = messages.ERROR_NODE.format(name=name, error=message, id=node.id)
    await send_notification(ENTITY, data)


async def limited_node(node: NodeNotification, data_limit: int, used_traffic: int):
    data = messages.LIMITED_NODE.format(
        name=escape(node.name),
        data_limit=readable_size(data_limit),
        used_traffic=readable_size(used_traffic),
        id=node.id,
    )
    await send_notification(ENTITY, data)


async def reset_node_usage(node: NodeResponse, by: str, uplink: int, downlink: int):
    name, by_escaped = escape_tg_html((node.name, by))
    data = messages.RESET_NODE_USAGE.format(
        name=name,
        uplink=readable_size(uplink),
        downlink=readable_size(downlink),
        id=node.id,
        by=by_escaped,
    )
    await send_notification(ENTITY, data)
