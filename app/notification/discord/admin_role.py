from app.models.admin_role import AdminRoleResponse
from app.utils.helpers import escape_ds_markdown_list

from . import colors, messages
from .utils import send_embed

ENTITY = "admin_role"


async def _send_admin_role_change(role: AdminRoleResponse, by: str, template: dict, color: int):
    name, by = escape_ds_markdown_list((role.name, by))
    await send_embed(
        ENTITY,
        template,
        color,
        name=name,
        is_owner=role.is_owner,
        id=role.id,
        by=by,
    )


async def create_admin_role(role: AdminRoleResponse, by: str):
    await _send_admin_role_change(role, by, messages.CREATE_ADMIN_ROLE, colors.GREEN)


async def modify_admin_role(role: AdminRoleResponse, by: str):
    await _send_admin_role_change(role, by, messages.MODIFY_ADMIN_ROLE, colors.YELLOW)


async def remove_admin_role(role: AdminRoleResponse, by: str):
    name, by = escape_ds_markdown_list((role.name, by))
    await send_embed(
        ENTITY,
        messages.REMOVE_ADMIN_ROLE,
        colors.RED,
        name=name,
        id=role.id,
        by=by,
    )
