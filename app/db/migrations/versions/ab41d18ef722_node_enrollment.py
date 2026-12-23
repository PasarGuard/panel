"""One-time node invitations and the initial maintenance check."""

import sqlalchemy as sa
from alembic import op

from app.db.compiles_types import SqliteCompatibleBigInteger

revision = "ab41d18ef722"
down_revision = "47b25ecf931d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("nodes", sa.Column("verify_maintenance", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "node_enrollments",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("admin_id", SqliteCompatibleBigInteger(), nullable=True),
        sa.Column("username", sa.String(34), nullable=False),
        sa.Column("settings", sa.JSON(), nullable=False),
        sa.Column("claim_hash", sa.String(160), nullable=False),
        sa.Column("progress_hash", sa.String(160), nullable=False),
        sa.Column("expires", sa.BigInteger(), nullable=False),
        sa.Column("stage", sa.Integer(), nullable=False),
        sa.Column("updated", sa.BigInteger(), nullable=False),
        sa.Column("reservation", sa.String(64), unique=True),
        sa.Column("node_id", SqliteCompatibleBigInteger(), sa.ForeignKey("nodes.id", ondelete="CASCADE")),
        sa.Column("receipt", sa.String(64)),
    )


def downgrade() -> None:
    op.drop_table("node_enrollments")
    op.drop_column("nodes", "verify_maintenance")
