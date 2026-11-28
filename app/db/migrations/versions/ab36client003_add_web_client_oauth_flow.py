"""allow opt-in web OAuth return flow

Revision ID: ab36client003
Revises: ab36client002
Create Date: 2026-11-25
"""

import sqlalchemy as sa
from alembic import op

revision = "ab36client003"
down_revision = "ab36client002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("client_yandex_transactions") as batch:
        batch.add_column(sa.Column("client_type", sa.String(length=8), server_default="android", nullable=False))
    with op.batch_alter_table("client_telegram_transactions") as batch:
        batch.add_column(sa.Column("client_type", sa.String(length=8), server_default="android", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("client_telegram_transactions") as batch:
        batch.drop_column("client_type")
    with op.batch_alter_table("client_yandex_transactions") as batch:
        batch.drop_column("client_type")
