"""Find case variants of pinned usernames without scanning all substring matches."""

from alembic import op

from app.db.migrations.user_search import postgres_indexes

RANK_INDEX = {"ix_users_lower_username": "(lower(username))"}

revision = "47b25ecf931d"
down_revision = "8d64ef21b90a"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        postgres_indexes(RANK_INDEX)
    elif op.get_bind().dialect.name == "sqlite":
        op.execute("CREATE INDEX ix_users_lower_username ON users (lower(username))")


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        postgres_indexes(RANK_INDEX, drop=True)
    elif op.get_bind().dialect.name == "sqlite":
        op.execute("DROP INDEX ix_users_lower_username")
