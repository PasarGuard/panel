"""admin parent and finer admin permissions

Revision ID: c3e9f1a7b2d4
Revises: ab41d18ef722
Create Date: 2026-12-29 00:00:00.000000

"""

import json

import sqlalchemy as sa
from alembic import op

from app.db.compiles_types import SqliteCompatibleBigInteger

revision = "c3e9f1a7b2d4"
down_revision = "ab41d18ef722"
branch_labels = None
depends_on = None

# These actions used to be part of the action on the right: whoever holds that one keeps them.
_NEW_ACTIONS = {"set_status": "update", "set_users_status": "update", "delete_users": "delete"}


def _update_admins_permissions(change) -> None:
    """Apply `change` to the `admins` permissions of every role and custom API key that has them."""
    connection = op.get_bind()
    for table_name in ("admin_roles", "api_keys"):
        table = sa.table(table_name, sa.column("id", sa.BigInteger), sa.column("permissions", sa.JSON))
        for row_id, permissions in connection.execute(sa.select(table.c.id, table.c.permissions)).fetchall():
            if isinstance(permissions, str):
                permissions = json.loads(permissions)
            admins = (permissions or {}).get("admins")
            if not admins:
                continue
            permissions = {**permissions, "admins": change(admins)}
            connection.execute(table.update().where(table.c.id == row_id).values(permissions=permissions))


def _add_actions(admins: dict) -> dict:
    added = {action: admins[source] for action, source in _NEW_ACTIONS.items() if admins.get(source) is not None}
    return {**added, **admins}


def _remove_actions(admins: dict) -> dict:
    # Without scopes on admins, {"scope": 1} (own) would give access to all of them: deny it instead.
    return {
        action: False if value == {"scope": 1} else value
        for action, value in admins.items()
        if action not in _NEW_ACTIONS
    }


# MySQL commits every schema change on its own, so the permissions, which can be updated twice, go first.
def upgrade() -> None:
    _update_admins_permissions(_add_actions)
    with op.batch_alter_table("admins", schema=None) as batch_op:
        batch_op.add_column(sa.Column("parent_id", SqliteCompatibleBigInteger(), nullable=True))
        batch_op.create_index(batch_op.f("ix_admins_parent_id"), ["parent_id"])
        batch_op.create_foreign_key(
            batch_op.f("fk_admins_parent_id_admins"), "admins", ["parent_id"], ["id"], ondelete="SET NULL"
        )


def downgrade() -> None:
    _update_admins_permissions(_remove_actions)
    with op.batch_alter_table("admins", schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f("fk_admins_parent_id_admins"), type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_admins_parent_id"))
        batch_op.drop_column("parent_id")
