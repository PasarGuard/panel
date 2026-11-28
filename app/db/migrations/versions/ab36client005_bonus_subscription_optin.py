"""store per-account consent for owner-provided bonus subscription

Revision ID: ab36client005
Revises: ab36client004
Create Date: 2026-11-26
"""

import sqlalchemy as sa
from alembic import op

revision = "ab36client005"
down_revision = "ab36client004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("client_accounts") as batch:
        batch.add_column(sa.Column("bonus_subscription_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("client_accounts") as batch:
        batch.drop_column("bonus_subscription_enabled")
