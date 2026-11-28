"""Mark pre-billing accounts that already own a PasarGuard user as legacy.

Revision ID: ab36client010
Revises: ab36client009
Create Date: 2026-11-28
"""

import sqlalchemy as sa
from alembic import op

revision = "ab36client010"
down_revision = "ab36client009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "client_accounts",
        sa.Column("billing_legacy_access", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.execute(
        sa.text(
            "UPDATE client_accounts SET billing_legacy_access = TRUE "
            "WHERE pasarguard_user_id IS NOT NULL"
        )
    )


def downgrade() -> None:
    op.drop_column("client_accounts", "billing_legacy_access")
