"""Add optional admin account expiration."""

import sqlalchemy as sa
from alembic import op

revision = "9f41ab7c6d22"
down_revision = "f3a91b62d408"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("admins", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("admins", "expires_at")
