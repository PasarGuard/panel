"""agent, shop, smart connection and shared subscription pool

Revision ID: 9c4d2b7a1f60
Revises: 1a2b3c4d5e6f
Create Date: 2026-12-24 00:00:00.000000

Adds the ``agent`` and ``shop`` settings sections, every table behind the panel assistant
(knowledge base, conversations, audited actions, smart-connection profiles/recipes, shared
subscription pool) and the built-in shop (plans, wallets, ledger, orders, payments, discounts,
fraud signals). It also grants the two new permission resources to the three built-in roles;
roles that already define ``agent``/``shop`` are left untouched.
"""

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

import app.db.compiles_types

revision = "9c4d2b7a1f60"
down_revision = "1a2b3c4d5e6f"
branch_labels = None
depends_on = None

BIGINT = app.db.compiles_types.SqliteCompatibleBigInteger
NOW = datetime.now(UTC).replace(tzinfo=None)

KNOWLEDGE_SOURCES = (
    ("curated-guides", "curated", 10, "fa"),
    ("repository-docs", "builtin_docs", 20, "fa"),
    ("panel-api", "openapi", 30, "en"),
    ("panel-snapshot", "panel_snapshot", 40, "fa"),
)

SHARED_SUB_SOURCES = (
    (
        "barry-far/v2ray-configs",
        "https://raw.githubusercontent.com/barry-far/V2ray-Configs/main/All_Configs_Sub.txt",
    ),
    (
        "Epodonios/v2ray-configs",
        "https://raw.githubusercontent.com/Epodonios/v2ray-configs/main/All_Configs_Sub.txt",
    ),
    (
        "ALIILAPRO/v2rayNG-Config",
        "https://raw.githubusercontent.com/ALIILAPRO/v2rayNG-Config/main/sub.txt",
    ),
    (
        "mahdibland/ShadowsocksAggregator",
        "https://raw.githubusercontent.com/mahdibland/ShadowsocksAggregator/master/Eternity",
    ),
    ("mfuu/v2ray", "https://raw.githubusercontent.com/mfuu/v2ray/master/v2ray"),
)

ROLE_GRANTS = {
    "owner": {
        "agent": {"read": True, "chat": True, "execute": True, "configure": True},
        "shop": {
            "read": True,
            "create": True,
            "update": True,
            "delete": True,
            "buy": True,
            "approve": True,
            "wallet": True,
        },
    },
    "administrator": {
        "agent": {"read": True, "chat": True, "execute": True},
        "shop": {"read": True, "buy": True, "approve": True, "wallet": True},
    },
    "operator": {
        "agent": {"read": True, "chat": True},
        "shop": {"read": True, "buy": True, "wallet": True},
    },
}


def _json() -> sa.types.TypeEngine:
    return sa.JSON()


def upgrade() -> None:
    with op.batch_alter_table("settings", schema=None) as batch_op:
        batch_op.add_column(sa.Column("agent", _json(), nullable=True))
        batch_op.add_column(sa.Column("shop", _json(), nullable=True))
    settings_table = sa.table("settings", sa.column("agent", _json()), sa.column("shop", _json()))
    op.execute(settings_table.update().values(agent={}, shop={}))
    with op.batch_alter_table("settings", schema=None) as batch_op:
        batch_op.alter_column("agent", existing_type=_json(), nullable=False)
        batch_op.alter_column("shop", existing_type=_json(), nullable=False)

    # --- knowledge base -----------------------------------------------------
    op.create_table(
        "agent_knowledge_sources",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("url", sa.String(length=1024), nullable=True),
        sa.Column("language", sa.String(length=8), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("builtin", sa.Boolean(), nullable=False),
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_status", sa.String(length=16), nullable=True),
        sa.Column("last_sync_error", sa.String(length=500), nullable=True),
        sa.Column("last_sync_documents", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", name="uq_agent_knowledge_sources_name"),
    )
    op.create_table(
        "agent_knowledge_documents",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("source_id", BIGINT(), nullable=False),
        sa.Column("doc_key", sa.String(length=256), nullable=False),
        sa.Column("title", sa.String(length=256), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("language", sa.String(length=8), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("checksum", sa.String(length=64), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=False),
        sa.Column("doc_metadata", _json(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["source_id"], ["agent_knowledge_sources.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("doc_key", name="uq_agent_knowledge_documents_doc_key"),
    )
    op.create_index("ix_agent_knowledge_documents_source_id", "agent_knowledge_documents", ["source_id"], unique=False)

    sources_table = sa.table(
        "agent_knowledge_sources",
        sa.column("name", sa.String),
        sa.column("kind", sa.String),
        sa.column("url", sa.String),
        sa.column("language", sa.String),
        sa.column("enabled", sa.Boolean),
        sa.column("priority", sa.Integer),
        sa.column("builtin", sa.Boolean),
        sa.column("last_sync_documents", sa.Integer),
        sa.column("created_at", sa.DateTime),
    )
    op.bulk_insert(
        sources_table,
        [
            {
                "name": name,
                "kind": kind,
                "url": None,
                "language": language,
                "enabled": True,
                "priority": priority,
                "builtin": True,
                "last_sync_documents": 0,
                "created_at": NOW,
            }
            for name, kind, priority, language in KNOWLEDGE_SOURCES
        ],
    )

    # --- conversations & audited actions ------------------------------------
    op.create_table(
        "agent_conversations",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("session_key", sa.String(length=128), nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("locale", sa.String(length=8), nullable=False),
        sa.Column("tier", sa.String(length=16), nullable=False),
        sa.Column("admin_id", BIGINT(), nullable=True),
        sa.Column("user_id", BIGINT(), nullable=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=True),
        sa.Column("message_count", sa.Integer(), nullable=False),
        sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("state", _json(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["admin_id"], ["admins.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_key", name="uq_agent_conversations_session_key"),
    )
    op.create_table(
        "agent_messages",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("conversation_id", BIGINT(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("intent", sa.String(length=32), nullable=True),
        sa.Column("citations", _json(), nullable=True),
        sa.Column("tool_calls", _json(), nullable=True),
        sa.Column("tokens", sa.Integer(), nullable=False),
        sa.Column("redacted", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["conversation_id"], ["agent_conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_agent_messages_conversation_created", "agent_messages", ["conversation_id", "created_at"], unique=False
    )
    op.create_table(
        "agent_actions",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("conversation_id", BIGINT(), nullable=True),
        sa.Column("admin_id", BIGINT(), nullable=True),
        sa.Column("tool", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("summary", sa.String(length=500), nullable=False),
        sa.Column("arguments", _json(), nullable=True),
        sa.Column("result", _json(), nullable=True),
        sa.Column("error", sa.String(length=500), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("approved_by", BIGINT(), nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["conversation_id"], ["agent_conversations.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["admin_id"], ["admins.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["approved_by"], ["admins.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key", name="uq_agent_actions_idempotency_key"),
    )
    op.create_index("ix_agent_actions_conversation_id", "agent_actions", ["conversation_id"], unique=False)

    # --- smart connection ---------------------------------------------------
    op.create_table(
        "config_recipes",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("scenario", sa.String(length=64), nullable=False),
        sa.Column("protocol", sa.String(length=32), nullable=False),
        sa.Column("transport", sa.String(length=32), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("alpn", sa.String(length=32), nullable=True),
        sa.Column("fragment", _json(), nullable=True),
        sa.Column("noise", _json(), nullable=True),
        sa.Column("mux", _json(), nullable=True),
        sa.Column("extra", _json(), nullable=True),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("usage_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("fingerprint", name="uq_config_recipes_fingerprint"),
    )
    op.create_table(
        "smart_connection_profiles",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("session_token", sa.String(length=64), nullable=False),
        sa.Column("user_id", BIGINT(), nullable=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=True),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("network", _json(), nullable=True),
        sa.Column("restrictions", _json(), nullable=True),
        sa.Column("device", _json(), nullable=True),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("best_transport", sa.String(length=32), nullable=True),
        sa.Column("last_test_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recommended_recipe_id", BIGINT(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["recommended_recipe_id"], ["config_recipes.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_token", name="uq_smart_connection_profiles_session_token"),
    )
    op.create_table(
        "smart_connection_tests",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("profile_id", BIGINT(), nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("latency_ms", sa.Float(), nullable=True),
        sa.Column("jitter_ms", sa.Float(), nullable=True),
        sa.Column("packet_loss", sa.Float(), nullable=True),
        sa.Column("throughput_kbps", sa.Float(), nullable=True),
        sa.Column("probes", _json(), nullable=True),
        sa.Column("ip_hash", sa.String(length=64), nullable=True),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["profile_id"], ["smart_connection_profiles.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_smart_connection_tests_profile_created",
        "smart_connection_tests",
        ["profile_id", "created_at"],
        unique=False,
    )

    # --- shared subscription pool ------------------------------------------
    op.create_table(
        "shared_sub_sources",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        # Unique + 512 chars keeps the index under MySQL/InnoDB's 3072-byte limit with utf8mb4.
        sa.Column("url", sa.String(length=512), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("builtin", sa.Boolean(), nullable=False),
        sa.Column("interval_minutes", sa.Integer(), nullable=False),
        sa.Column("last_fetch_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status", sa.String(length=16), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("last_fetched", sa.Integer(), nullable=False),
        sa.Column("success_count", sa.Integer(), nullable=False),
        sa.Column("failure_count", sa.Integer(), nullable=False),
        sa.Column("health_score", sa.Float(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("url", name="uq_shared_sub_sources_url"),
    )
    op.create_table(
        "shared_sub_configs",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("protocol", sa.String(length=32), nullable=False),
        sa.Column("host", sa.String(length=256), nullable=False),
        sa.Column("port", sa.Integer(), nullable=True),
        sa.Column("remark", sa.String(length=128), nullable=False),
        sa.Column("link", sa.Text(), nullable=False),
        sa.Column("healthy", sa.Boolean(), nullable=False),
        sa.Column("seen_count", sa.Integer(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("fingerprint", name="uq_shared_sub_configs_fingerprint"),
    )
    op.create_index(
        "ix_shared_sub_configs_protocol_healthy", "shared_sub_configs", ["protocol", "healthy"], unique=False
    )
    op.create_table(
        "shared_sub_snapshots",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("source_id", BIGINT(), nullable=False),
        sa.Column("config_id", BIGINT(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["source_id"], ["shared_sub_sources.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["config_id"], ["shared_sub_configs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source_id", "config_id", name="uq_shared_sub_snapshots_source_config"),
    )
    op.create_index("ix_shared_sub_snapshots_config_id", "shared_sub_snapshots", ["config_id"], unique=False)

    shared_sources_table = sa.table(
        "shared_sub_sources",
        sa.column("name", sa.String),
        sa.column("url", sa.String),
        sa.column("provider", sa.String),
        sa.column("enabled", sa.Boolean),
        sa.column("builtin", sa.Boolean),
        sa.column("interval_minutes", sa.Integer),
        sa.column("last_fetched", sa.Integer),
        sa.column("success_count", sa.Integer),
        sa.column("failure_count", sa.Integer),
        sa.column("health_score", sa.Float),
        sa.column("created_at", sa.DateTime),
    )
    op.bulk_insert(
        shared_sources_table,
        [
            {
                "name": name,
                "url": url,
                "provider": "public",
                "enabled": False,
                "builtin": True,
                "interval_minutes": 360,
                "last_fetched": 0,
                "success_count": 0,
                "failure_count": 0,
                "health_score": 0.0,
                "created_at": NOW,
            }
            for name, url in SHARED_SUB_SOURCES
        ],
    )

    # --- shop ---------------------------------------------------------------
    op.create_table(
        "shop_plans",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.String(length=1000), nullable=True),
        sa.Column("price", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=16), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("data_limit", sa.BigInteger(), nullable=True),
        sa.Column("hwid_limit", sa.BigInteger(), nullable=True),
        sa.Column("group_ids", _json(), nullable=True),
        sa.Column("user_template_id", BIGINT(), nullable=True),
        sa.Column("owner_admin_id", BIGINT(), nullable=True),
        sa.Column("min_tier", sa.String(length=16), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_template_id"], ["user_templates.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["owner_admin_id"], ["admins.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", name="uq_shop_plans_name"),
    )
    op.create_table(
        "shop_wallets",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("owner_key", sa.String(length=128), nullable=False),
        sa.Column("admin_id", BIGINT(), nullable=True),
        sa.Column("user_id", BIGINT(), nullable=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=True),
        sa.Column("tier", sa.String(length=16), nullable=False),
        sa.Column("balance", sa.BigInteger(), nullable=False),
        sa.Column("held", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=16), nullable=False),
        sa.Column("blocked", sa.Boolean(), nullable=False),
        sa.Column("total_spent", sa.BigInteger(), nullable=False),
        sa.Column("total_topup", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["admin_id"], ["admins.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("owner_key", name="uq_shop_wallets_owner_key"),
    )
    op.create_table(
        "shop_wallet_transactions",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("wallet_id", BIGINT(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("balance_after", sa.BigInteger(), nullable=False),
        sa.Column("reference", sa.String(length=128), nullable=True),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["wallet_id"], ["shop_wallets.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_shop_wallet_transactions_wallet_created",
        "shop_wallet_transactions",
        ["wallet_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "shop_orders",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("order_no", sa.String(length=32), nullable=False),
        sa.Column("wallet_id", BIGINT(), nullable=False),
        sa.Column("plan_id", BIGINT(), nullable=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=True),
        sa.Column("username", sa.String(length=128), nullable=True),
        sa.Column("plan_snapshot", _json(), nullable=True),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("discount_code", sa.String(length=64), nullable=True),
        sa.Column("discount_amount", sa.BigInteger(), nullable=False),
        sa.Column("final_amount", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("fraud_score", sa.Integer(), nullable=False),
        sa.Column("review_reason", sa.String(length=500), nullable=True),
        sa.Column("fulfilled_user_id", BIGINT(), nullable=True),
        sa.Column("approved_by", BIGINT(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["wallet_id"], ["shop_wallets.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["plan_id"], ["shop_plans.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["fulfilled_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["approved_by"], ["admins.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("order_no", name="uq_shop_orders_order_no"),
        sa.UniqueConstraint("idempotency_key", name="uq_shop_orders_idempotency_key"),
    )
    op.create_index("ix_shop_orders_wallet_created", "shop_orders", ["wallet_id", "created_at"], unique=False)
    op.create_table(
        "shop_payments",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("order_id", BIGINT(), nullable=True),
        sa.Column("wallet_id", BIGINT(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("method", sa.String(length=24), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("reference", sa.String(length=128), nullable=True),
        sa.Column("note", sa.String(length=500), nullable=True),
        sa.Column("receipt_hash", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reviewed_by", BIGINT(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reject_reason", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["order_id"], ["shop_orders.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["wallet_id"], ["shop_wallets.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["reviewed_by"], ["admins.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("receipt_hash", name="uq_shop_payments_receipt_hash"),
    )
    op.create_index("ix_shop_payments_order_id", "shop_payments", ["order_id"], unique=False)
    op.create_table(
        "shop_discount_codes",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("percent", sa.Integer(), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("max_uses", sa.Integer(), nullable=True),
        sa.Column("uses", sa.Integer(), nullable=False),
        sa.Column("per_wallet_limit", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code", name="uq_shop_discount_codes_code"),
    )
    op.create_table(
        "shop_fraud_signals",
        sa.Column("id", BIGINT(), autoincrement=True, nullable=False),
        sa.Column("subject_key", sa.String(length=128), nullable=False),
        sa.Column("order_id", BIGINT(), nullable=True),
        sa.Column("payment_id", BIGINT(), nullable=True),
        sa.Column("signal", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.Integer(), nullable=False),
        sa.Column("details", _json(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["order_id"], ["shop_orders.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["payment_id"], ["shop_payments.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_shop_fraud_signals_subject_created", "shop_fraud_signals", ["subject_key", "created_at"], unique=False
    )

    _grant_role_permissions()


def _grant_role_permissions() -> None:
    """Add the agent/shop resources to roles that do not define them yet."""
    connection = op.get_bind()
    admin_roles = sa.table(
        "admin_roles",
        sa.column("id", BIGINT),
        sa.column("name", sa.String),
        sa.column("permissions", _json()),
    )
    rows = connection.execute(sa.select(admin_roles.c.id, admin_roles.c.name, admin_roles.c.permissions)).fetchall()
    for role_id, name, permissions in rows:
        grants = ROLE_GRANTS.get((name or "").lower())
        if not grants:
            continue
        permissions = dict(permissions or {})
        changed = False
        for resource, actions in grants.items():
            if resource in permissions:
                continue
            permissions[resource] = actions
            changed = True
        if changed:
            connection.execute(admin_roles.update().where(admin_roles.c.id == role_id).values(permissions=permissions))


def downgrade() -> None:
    op.drop_index("ix_shop_fraud_signals_subject_created", table_name="shop_fraud_signals")
    op.drop_table("shop_fraud_signals")
    op.drop_table("shop_discount_codes")
    op.drop_index("ix_shop_payments_order_id", table_name="shop_payments")
    op.drop_table("shop_payments")
    op.drop_index("ix_shop_orders_wallet_created", table_name="shop_orders")
    op.drop_table("shop_orders")
    op.drop_index("ix_shop_wallet_transactions_wallet_created", table_name="shop_wallet_transactions")
    op.drop_table("shop_wallet_transactions")
    op.drop_table("shop_wallets")
    op.drop_table("shop_plans")

    op.drop_index("ix_shared_sub_snapshots_config_id", table_name="shared_sub_snapshots")
    op.drop_table("shared_sub_snapshots")
    op.drop_index("ix_shared_sub_configs_protocol_healthy", table_name="shared_sub_configs")
    op.drop_table("shared_sub_configs")
    op.drop_table("shared_sub_sources")

    op.drop_index("ix_smart_connection_tests_profile_created", table_name="smart_connection_tests")
    op.drop_table("smart_connection_tests")
    op.drop_table("smart_connection_profiles")
    op.drop_table("config_recipes")

    op.drop_index("ix_agent_actions_conversation_id", table_name="agent_actions")
    op.drop_table("agent_actions")
    op.drop_index("ix_agent_messages_conversation_created", table_name="agent_messages")
    op.drop_table("agent_messages")
    op.drop_table("agent_conversations")

    op.drop_index("ix_agent_knowledge_documents_source_id", table_name="agent_knowledge_documents")
    op.drop_table("agent_knowledge_documents")
    op.drop_table("agent_knowledge_sources")

    with op.batch_alter_table("settings", schema=None) as batch_op:
        batch_op.drop_column("shop")
        batch_op.drop_column("agent")
