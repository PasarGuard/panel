"""Store encrypted owner-managed Plan B settings.

Revision ID: ab36client006
Revises: ab36client005
Create Date: 2026-11-26
"""

import sqlalchemy as sa
from alembic import op

revision = "ab36client006"
down_revision = "ab36client005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "client_app_settings",
        sa.Column("key", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("encrypted_value", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("client_app_settings")
