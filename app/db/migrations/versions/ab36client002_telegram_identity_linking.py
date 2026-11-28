"""support Telegram identities and account linking

Revision ID: ab36client002
Revises: ab36client001
Create Date: 2026-11-24
"""

import sqlalchemy as sa
from alembic import op

revision = "ab36client002"
down_revision = "ab36client001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("client_accounts") as batch:
        batch.alter_column("email", existing_type=sa.String(length=254), nullable=True)

    with op.batch_alter_table("client_yandex_transactions") as batch:
        batch.add_column(sa.Column("purpose", sa.String(length=8), server_default="login", nullable=False))

    op.create_table(
        "client_telegram_transactions",
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("verifier_ciphertext", sa.String(length=256), nullable=False),
        sa.Column("nonce_hash", sa.String(length=64), nullable=False),
        sa.Column("app_code_challenge", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ticket_hash", sa.String(length=64), nullable=True),
        sa.Column("ticket_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("account_id", sa.String(length=36), nullable=True),
        sa.Column("purpose", sa.String(length=8), server_default="login", nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["account_id"], ["client_accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("state_hash"),
        sa.UniqueConstraint("ticket_hash"),
    )
    op.create_index(
        "ix_client_telegram_transactions_expires_at",
        "client_telegram_transactions",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_client_telegram_transactions_expires_at", table_name="client_telegram_transactions")
    op.drop_table("client_telegram_transactions")
    with op.batch_alter_table("client_yandex_transactions") as batch:
        batch.drop_column("purpose")
    # Preserve Telegram-only client records: do not make nullable email mandatory again.
