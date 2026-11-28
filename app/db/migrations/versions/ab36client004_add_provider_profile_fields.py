"""store provider-confirmed profile details for client accounts

Revision ID: ab36client004
Revises: ab36client003
Create Date: 2026-11-26
"""

import sqlalchemy as sa
from alembic import op

revision = "ab36client004"
down_revision = "ab36client003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("client_accounts") as batch:
        batch.add_column(sa.Column("phone", sa.String(length=40), nullable=True))
        batch.add_column(sa.Column("avatar_url", sa.String(length=500), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("client_accounts") as batch:
        batch.drop_column("avatar_url")
        batch.drop_column("phone")
