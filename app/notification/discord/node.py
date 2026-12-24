from app.models.node import NodeNotification, NodeResponse
from app.utils.helpers import escape_ds_markdown, escape_ds_markdown_list
from app.utils.system import readable_size

from . import colors, messages
from .utils import send_embed

ENTITY = "node"


async def _send_node_change(node: NodeResponse, by: str, template: dict, color: int):
    name, by = escape_ds_markdown_list((node.name, by))
    await send_embed(
        ENTITY,
        template,
        color,
        name=name,
        address=node.address,
        port=node.port,
        id=node.id,
        by=by,
    )


async def create_node(node: NodeResponse, by: str):
    await _send_node_change(node, by, messages.CREATE_NODE, colors.GREEN)


async def modify_node(node: NodeResponse, by: str):
    await _send_node_change(node, by, messages.MODIFY_NODE, colors.YELLOW)


async def remove_node(node: NodeResponse, by: str):
    await _send_node_change(node, by, messages.REMOVE_NODE, colors.RED)


async def _send_node_connection(node: NodeNotification, template: dict):
    name = escape_ds_markdown(node.name)
    await send_embed(
        ENTITY,
        template,
        colors.GREEN,
        name=name,
        node_version=node.node_version,
        core_version=node.core_version,
        id=node.id,
    )


async def connect_node(node: NodeNotification):
    await _send_node_connection(node, messages.CONNECT_NODE)


async def recovered_node(node: NodeNotification):
    await _send_node_connection(node, messages.RECOVERED_NODE)


async def error_node(node: NodeNotification):
    name, node_message = escape_ds_markdown_list((node.name, node.message))
    await send_embed(
        ENTITY,
        messages.ERROR_NODE,
        colors.RED,
        name=name,
        error=node_message,
        id=node.id,
    )


async def limited_node(node: NodeNotification, data_limit: int, used_traffic: int):
    name = escape_ds_markdown(node.name)
    await send_embed(
        ENTITY,
        messages.LIMITED_NODE,
        colors.YELLOW,
        name=name,
        data_limit=readable_size(data_limit),
        used_traffic=readable_size(used_traffic),
        id=node.id,
    )


async def reset_node_usage(node: NodeResponse, by: str, uplink: int, downlink: int):
    name, by_escaped = escape_ds_markdown_list((node.name, by))
    await send_embed(
        ENTITY,
        messages.RESET_NODE_USAGE,
        colors.BLUE,
        name=name,
        uplink=readable_size(uplink),
        downlink=readable_size(downlink),
        id=node.id,
        by=by_escaped,
    )
