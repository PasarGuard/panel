"""index next_plans.user_id and the notification reminder lookup

Revision ID: e4b8a1c6d2f7
Revises: 47b25ecf931d
Create Date: 2026-11-15 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import context, op

revision = "e4b8a1c6d2f7"
down_revision = "47b25ecf931d"
branch_labels = None
depends_on = None

# PostgreSQL and SQLite do not index foreign key columns on their own, so the reminder checks and the
# ON DELETE CASCADE from users read these tables in full. MySQL/MariaDB already have an index under each FK.
_INDEXES = (
    ("ix_next_plans_user_id", "next_plans", ["user_id"]),
    (
        "ix_notification_reminders_user_id_type_threshold",
        "notification_reminders",
        ["user_id", "type", "threshold", "for_chat"],
    ),
)


def _has_index(table_name: str, name: str, *, offline: bool) -> bool:
    """Whether the index is there; with --sql there is no database to look at, so the answer is ``offline``."""
    if context.is_offline_mode():
        return offline
    return any(index["name"] == name for index in sa.inspect(op.get_bind()).get_indexes(table_name))


# MySQL commits every statement on its own, so each step looks at what is already there: a run that stopped halfway
# is finished by running it again.
def upgrade() -> None:
    for name, table_name, columns in _INDEXES:
        if not _has_index(table_name, name, offline=False):
            op.create_index(name, table_name, columns)


def downgrade() -> None:
    for name, table_name, _ in reversed(_INDEXES):
        if op.get_context().dialect.name in ("mysql", "mariadb"):
            # MySQL dropped its own index under the foreign key when ours covered user_id, and it refuses to drop
            # the last index a foreign key needs. Put a plain one back first, so the foreign key stays in place.
            foreign_key_index = f"fk_{table_name}_user_id_users"
            if not _has_index(table_name, foreign_key_index, offline=False):
                op.create_index(foreign_key_index, table_name, ["user_id"])
        if _has_index(table_name, name, offline=True):
            op.drop_index(name, table_name=table_name)
