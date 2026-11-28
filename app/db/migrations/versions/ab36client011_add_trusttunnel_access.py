"""Add encrypted per-account TrustTunnel access records.

Revision ID: ab36client011
Revises: ab36client010
Create Date: 2026-11-28
"""

import sqlalchemy as sa
from alembic import op

revision = "ab36client011"
down_revision = "ab36client010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "client_trusttunnel_access",
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("encrypted_password", sa.Text(), nullable=False),
        sa.Column("encrypted_deeplink", sa.Text(), nullable=True),
        sa.Column("state", sa.String(16), server_default="pending", nullable=False),
        sa.Column("active_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["client_accounts.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("account_id"),
        sa.UniqueConstraint("username", name="uq_client_trusttunnel_username"),
    )
    op.create_index(
        "ix_client_trusttunnel_access_state_expiry",
        "client_trusttunnel_access",
        ["state", "active_until"],
    )


def downgrade() -> None:
    op.drop_index("ix_client_trusttunnel_access_state_expiry", table_name="client_trusttunnel_access")
    op.drop_table("client_trusttunnel_access")
