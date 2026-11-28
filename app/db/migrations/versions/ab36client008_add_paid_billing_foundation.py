"""Add paid billing records without seeding prices or granting access.

Revision ID: ab36client008
Revises: ab36client007
Create Date: 2026-11-28
"""

import sqlalchemy as sa
from alembic import op

from app.db.compiles_types import SqliteCompatibleBigInteger

revision = "ab36client008"
down_revision = "ab36client007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "client_plans",
        sa.Column("code", sa.String(64), primary_key=True),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("published", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount_minor > 0", name="ck_client_plans_amount_positive"),
        sa.CheckConstraint("duration_days > 0", name="ck_client_plans_duration_positive"),
    )
    op.create_table(
        "client_orders",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("plan_code", sa.String(64), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), server_default="pending", nullable=False),
        sa.Column("checkout_url", sa.Text(), nullable=True),
        sa.Column("checkout_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["client_accounts.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["plan_code"], ["client_plans.code"], ondelete="RESTRICT"),
        sa.CheckConstraint("amount_minor > 0", name="ck_client_orders_amount_positive"),
        sa.CheckConstraint("duration_days > 0", name="ck_client_orders_duration_positive"),
    )
    op.create_index("ix_client_orders_account_id", "client_orders", ["account_id"])
    op.create_index("ix_client_orders_account_created", "client_orders", ["account_id", "created_at"])
    op.create_table(
        "client_payments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("order_id", sa.String(36), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("provider_payment_id", sa.String(160), nullable=True),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", sa.String(16), server_default="pending", nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["order_id"], ["client_orders.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("provider", "provider_payment_id", name="uq_client_payments_provider_payment"),
        sa.UniqueConstraint("order_id", name="uq_client_payments_order"),
    )
    op.create_index("ix_client_payments_status_created", "client_payments", ["status", "created_at"])
    op.create_table(
        "client_entitlements",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("order_id", sa.String(36), nullable=False),
        sa.Column("plan_code", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), server_default="pending", nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pasarguard_user_id", SqliteCompatibleBigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["client_accounts.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["order_id"], ["client_orders.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["plan_code"], ["client_plans.code"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["pasarguard_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("order_id", name="uq_client_entitlements_order"),
    )
    op.create_index("ix_client_entitlements_account_id", "client_entitlements", ["account_id"])
    op.create_index("ix_client_entitlements_account_state", "client_entitlements", ["account_id", "state"])
    op.create_table(
        "client_billing_webhook_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("provider_event_id", sa.String(160), nullable=False),
        sa.Column("provider_payment_id", sa.String(160), nullable=False),
        sa.Column("outcome", sa.String(24), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("provider", "provider_event_id", name="uq_client_billing_events_provider_event"),
    )
    op.create_table(
        "client_billing_outbox",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("order_id", sa.String(36), nullable=False),
        sa.Column("event_type", sa.String(32), server_default="entitlement.activate", nullable=False),
        sa.Column("state", sa.String(16), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["order_id"], ["client_orders.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("order_id", name="uq_client_billing_outbox_order"),
    )
    op.create_index("ix_client_billing_outbox_state_created", "client_billing_outbox", ["state", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_client_billing_outbox_state_created", table_name="client_billing_outbox")
    op.drop_table("client_billing_outbox")
    op.drop_table("client_billing_webhook_events")
    op.drop_index("ix_client_entitlements_account_state", table_name="client_entitlements")
    op.drop_index("ix_client_entitlements_account_id", table_name="client_entitlements")
    op.drop_table("client_entitlements")
    op.drop_index("ix_client_payments_status_created", table_name="client_payments")
    op.drop_table("client_payments")
    op.drop_index("ix_client_orders_account_created", table_name="client_orders")
    op.drop_index("ix_client_orders_account_id", table_name="client_orders")
    op.drop_table("client_orders")
    op.drop_table("client_plans")
