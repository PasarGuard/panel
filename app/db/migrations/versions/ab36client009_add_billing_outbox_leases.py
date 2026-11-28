"""Add a recoverable lease to paid entitlement outbox work.

Revision ID: ab36client009
Revises: ab36client008
Create Date: 2026-11-28
"""

import sqlalchemy as sa
from alembic import op

revision = "ab36client009"
down_revision = "ab36client008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("client_billing_outbox", sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("client_billing_outbox", sa.Column("claim_token", sa.String(36), nullable=True))


def downgrade() -> None:
    op.drop_column("client_billing_outbox", "claim_token")
    op.drop_column("client_billing_outbox", "locked_at")
