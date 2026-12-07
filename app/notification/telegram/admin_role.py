from app.models.admin_role import AdminRoleResponse
from app.utils.helpers import escape_tg_html

from . import messages
from .utils import send_notification

ENTITY = "admin_role"


async def _send_admin_role_change(role: AdminRoleResponse, by: str, template: str):
    name, by = escape_tg_html((role.name, by))
    data = template.format(name=name, is_owner=role.is_owner, id=role.id, by=by)
    await send_notification(ENTITY, data)


async def create_admin_role(role: AdminRoleResponse, by: str):
    await _send_admin_role_change(role, by, messages.CREATE_ADMIN_ROLE)


async def modify_admin_role(role: AdminRoleResponse, by: str):
    await _send_admin_role_change(role, by, messages.MODIFY_ADMIN_ROLE)


async def remove_admin_role(role: AdminRoleResponse, by: str):
    name, by = escape_tg_html((role.name, by))
    data = messages.REMOVE_ADMIN_ROLE.format(name=name, id=role.id, by=by)
    await send_notification(ENTITY, data)
