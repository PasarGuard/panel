"""index next_plans.user_id and the notification reminder lookup

Revision ID: e4b8a1c6d2f7
Revises: 47b25ecf931d
Create Date: 2026-11-15 00:00:00.000000

"""

from alembic import op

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


def upgrade() -> None:
    for name, table_name, columns in _INDEXES:
        op.create_index(name, table_name, columns)


def downgrade() -> None:
    for name, table_name, _ in reversed(_INDEXES):
        if op.get_context().dialect.name in ("mysql", "mariadb"):
            # MySQL dropped its own index under the foreign key when ours covered user_id, and it refuses to drop
            # the last index a foreign key needs. Put a plain one back first, so the foreign key stays in place.
            op.create_index(f"fk_{table_name}_user_id_users", table_name, ["user_id"])
        op.drop_index(name, table_name=table_name)
