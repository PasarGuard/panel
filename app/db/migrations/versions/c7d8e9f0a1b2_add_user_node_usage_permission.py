"""add per-user node usage permission to builtin roles

Revision ID: c7d8e9f0a1b2
Revises: ab41d18ef722
"""

import json

import sqlalchemy as sa
from alembic import op

revision = "c7d8e9f0a1b2"
down_revision = "ab41d18ef722"
branch_labels = None
depends_on = None


def _update_builtin_permissions(add_permission: bool) -> None:
    connection = op.get_bind()
    roles = sa.table(
        "admin_roles",
        sa.column("id", sa.BigInteger),
        sa.column("name", sa.String),
        sa.column("permissions", sa.JSON),
    )
    # Owner/administrator already saw the per-node breakdown through their
    # all-scope user access and node statistics. Custom reseller roles stay
    # opt-in: an owner grants users.read_node_usage (Own or All) explicitly.
    builtin_names = {"owner", "administrator"}
    rows = connection.execute(sa.select(roles.c.id, roles.c.name, roles.c.permissions)).fetchall()

    for role_id, name, raw_permissions in rows:
        if name not in builtin_names:
            continue
        permissions = raw_permissions
        if isinstance(permissions, str):
            permissions = json.loads(permissions)
        permissions = dict(permissions or {})
        users_permissions = dict(permissions.get("users") or {})
        if add_permission:
            users_permissions["read_node_usage"] = {"scope": 2}
        else:
            users_permissions.pop("read_node_usage", None)
        if users_permissions:
            permissions["users"] = users_permissions
        else:
            permissions.pop("users", None)
        connection.execute(roles.update().where(roles.c.id == role_id).values(permissions=permissions))


def upgrade() -> None:
    _update_builtin_permissions(True)


def downgrade() -> None:
    _update_builtin_permissions(False)
