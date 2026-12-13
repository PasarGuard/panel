"""Find case variants of pinned usernames without scanning all substring matches."""

from alembic import op

revision = "47b25ecf931d"
down_revision = "8d64ef21b90a"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name in ("sqlite", "postgresql"):
        op.execute("CREATE INDEX ix_users_lower_username ON users (lower(username))")


def downgrade():
    if op.get_bind().dialect.name in ("sqlite", "postgresql"):
        op.execute("DROP INDEX ix_users_lower_username")
