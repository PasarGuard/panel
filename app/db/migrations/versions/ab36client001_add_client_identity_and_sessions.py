"""add client identities, email challenges and sessions

Revision ID: ab36client001
Revises: 1a2b3c4d5e6f
Create Date: 2026-11-23
"""

import sqlalchemy as sa
from alembic import op

from app.db.compiles_types import SqliteCompatibleBigInteger

revision = "ab36client001"
down_revision = "1a2b3c4d5e6f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "client_accounts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("display_name", sa.String(length=160), nullable=False),
        sa.Column("pasarguard_user_id", SqliteCompatibleBigInteger(), nullable=True),
        sa.Column("state", sa.String(length=16), server_default="provisioning", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["pasarguard_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("pasarguard_user_id"),
    )
    op.create_index("ix_client_accounts_email", "client_accounts", ["email"], unique=True)

    op.create_table(
        "client_identities",
        sa.Column("id", SqliteCompatibleBigInteger(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("subject", sa.String(length=254), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["client_accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "subject"),
    )
    op.create_index("ix_client_identities_account_id", "client_identities", ["account_id"])

    op.create_table(
        "client_email_challenges",
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("daily_window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("display_name", sa.String(length=160), nullable=True),
        sa.Column("daily_request_count", sa.Integer(), server_default="1", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("email"),
    )

    op.create_table(
        "client_auth_rate_limits",
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_count", sa.Integer(), server_default="1", nullable=False),
        sa.PrimaryKeyConstraint("key_hash"),
    )

    op.create_table(
        "client_sessions",
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["account_id"], ["client_accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("token_hash"),
    )
    op.create_index("ix_client_sessions_account_id", "client_sessions", ["account_id"])

    op.create_table(
        "client_yandex_transactions",
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("yandex_verifier_ciphertext", sa.String(length=256), nullable=False),
        sa.Column("app_code_challenge", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ticket_hash", sa.String(length=64), nullable=True),
        sa.Column("ticket_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("account_id", sa.String(length=36), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["account_id"], ["client_accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("state_hash"),
        sa.UniqueConstraint("ticket_hash"),
    )
    op.create_index("ix_client_yandex_transactions_expires_at", "client_yandex_transactions", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_client_yandex_transactions_expires_at", table_name="client_yandex_transactions")
    op.drop_table("client_yandex_transactions")
    op.drop_index("ix_client_sessions_account_id", table_name="client_sessions")
    op.drop_table("client_sessions")
    op.drop_table("client_auth_rate_limits")
    op.drop_table("client_email_challenges")
    op.drop_index("ix_client_identities_account_id", table_name="client_identities")
    op.drop_table("client_identities")
    op.drop_index("ix_client_accounts_email", table_name="client_accounts")
    op.drop_table("client_accounts")
