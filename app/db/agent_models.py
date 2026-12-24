"""Tables for the panel AI agent, the smart-connection engine and the built-in shop.

Every status column is a plain string column: the accepted values live in the pydantic models
(``app.models.agent`` / ``app.models.shop``) so adding a value never needs an enum migration on
SQLite, MySQL and PostgreSQL alike.
"""

from datetime import UTC, datetime as dt
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.models import CreatedAtUTCMixin, IdMixin, fk_id_column

PostgresJSONB = JSON().with_variant(JSONB(none_as_null=True), "postgresql")


def _utcnow() -> dt:
    return dt.now(UTC)


# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------


class AgentKnowledgeSource(Base, CreatedAtUTCMixin):
    """A place the agent knowledge base is filled from."""

    __tablename__ = "agent_knowledge_sources"
    __table_args__ = (UniqueConstraint("name", name="uq_agent_knowledge_sources_name"),)

    name: Mapped[str] = mapped_column(String(128))
    # curated | builtin_docs | openapi | panel_snapshot | remote_url
    kind: Mapped[str] = mapped_column(String(32), default="remote_url")
    url: Mapped[str | None] = mapped_column(String(1024), default=None)
    language: Mapped[str] = mapped_column(String(8), default="fa")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    last_sync_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)
    last_sync_status: Mapped[str | None] = mapped_column(String(16), default=None)
    last_sync_error: Mapped[str | None] = mapped_column(String(500), default=None)
    last_sync_documents: Mapped[int] = mapped_column(Integer, default=0)
    documents: Mapped[list[AgentKnowledgeDocument]] = relationship(
        back_populates="source", init=False, cascade="all, delete-orphan"
    )


class AgentKnowledgeDocument(Base, IdMixin):
    """One retrievable chunk of knowledge."""

    __tablename__ = "agent_knowledge_documents"
    __table_args__ = (
        UniqueConstraint("doc_key", name="uq_agent_knowledge_documents_doc_key"),
        Index("ix_agent_knowledge_documents_source_id", "source_id"),
    )

    source_id: Mapped[int] = fk_id_column("agent_knowledge_sources.id", ondelete="CASCADE")
    doc_key: Mapped[str] = mapped_column(String(256))
    title: Mapped[str] = mapped_column(String(256), default="")
    kind: Mapped[str] = mapped_column(String(32), default="doc")
    language: Mapped[str] = mapped_column(String(8), default="fa")
    content: Mapped[str] = mapped_column(Text, default="")
    checksum: Mapped[str] = mapped_column(String(64), default="")
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    doc_metadata: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    updated_at: Mapped[dt] = mapped_column(
        DateTime(timezone=True), default_factory=_utcnow, onupdate=_utcnow, init=False
    )
    source: Mapped[AgentKnowledgeSource] = relationship(back_populates="documents", init=False)


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------


class AgentConversation(Base, CreatedAtUTCMixin):
    __tablename__ = "agent_conversations"
    __table_args__ = (UniqueConstraint("session_key", name="uq_agent_conversations_session_key"),)

    session_key: Mapped[str] = mapped_column(String(128))
    channel: Mapped[str] = mapped_column(String(16), default="api")
    locale: Mapped[str] = mapped_column(String(8), default="fa")
    tier: Mapped[str] = mapped_column(String(16), default="user")
    admin_id: Mapped[int | None] = fk_id_column("admins.id", ondelete="SET NULL", default=None)
    user_id: Mapped[int | None] = fk_id_column("users.id", ondelete="SET NULL", default=None)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    last_message_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)
    state: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    messages: Mapped[list[AgentMessage]] = relationship(
        back_populates="conversation", init=False, cascade="all, delete-orphan"
    )


class AgentMessage(Base, IdMixin):
    __tablename__ = "agent_messages"
    __table_args__ = (Index("ix_agent_messages_conversation_created", "conversation_id", "created_at"),)

    conversation_id: Mapped[int] = fk_id_column("agent_conversations.id", ondelete="CASCADE")
    role: Mapped[str] = mapped_column(String(16), default="user")
    content: Mapped[str] = mapped_column(Text, default="")
    intent: Mapped[str | None] = mapped_column(String(32), default=None)
    citations: Mapped[list[dict[str, Any]] | None] = mapped_column(PostgresJSONB, default=None)
    tool_calls: Mapped[list[dict[str, Any]] | None] = mapped_column(PostgresJSONB, default=None)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    redacted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_utcnow, init=False)
    conversation: Mapped[AgentConversation] = relationship(back_populates="messages", init=False)


class AgentActionLog(Base, CreatedAtUTCMixin):
    """Audit trail for every tool the agent proposed, executed or refused."""

    __tablename__ = "agent_actions"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_agent_actions_idempotency_key"),
        Index("ix_agent_actions_conversation_id", "conversation_id"),
    )

    # Required fields stay first: SQLAlchemy's dataclass mapping rejects a default before them.
    tool: Mapped[str] = mapped_column(String(64))
    conversation_id: Mapped[int | None] = fk_id_column("agent_conversations.id", ondelete="SET NULL", default=None)
    admin_id: Mapped[int | None] = fk_id_column("admins.id", ondelete="SET NULL", default=None)
    status: Mapped[str] = mapped_column(String(16), default="proposed")
    summary: Mapped[str] = mapped_column(String(500), default="")
    arguments: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    result: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    error: Mapped[str | None] = mapped_column(String(500), default=None)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), default=None)
    approved_by: Mapped[int | None] = fk_id_column("admins.id", ondelete="SET NULL", default=None)
    executed_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)


# ---------------------------------------------------------------------------
# Smart connection
# ---------------------------------------------------------------------------


class SmartConnectionProfile(Base, CreatedAtUTCMixin):
    """What the agent knows about one user's device, network and operator restrictions."""

    __tablename__ = "smart_connection_profiles"
    __table_args__ = (UniqueConstraint("session_token", name="uq_smart_connection_profiles_session_token"),)

    session_token: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[int | None] = fk_id_column("users.id", ondelete="SET NULL", default=None)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    channel: Mapped[str] = mapped_column(String(16), default="web")
    network: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    restrictions: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    device: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    best_transport: Mapped[str | None] = mapped_column(String(32), default=None)
    last_test_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)
    recommended_recipe_id: Mapped[int | None] = fk_id_column("config_recipes.id", ondelete="SET NULL", default=None)


class SmartConnectionTest(Base, IdMixin):
    __tablename__ = "smart_connection_tests"
    __table_args__ = (Index("ix_smart_connection_tests_profile_created", "profile_id", "created_at"),)

    profile_id: Mapped[int] = fk_id_column("smart_connection_profiles.id", ondelete="CASCADE")
    score: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[float | None] = mapped_column(Float, default=None)
    jitter_ms: Mapped[float | None] = mapped_column(Float, default=None)
    packet_loss: Mapped[float | None] = mapped_column(Float, default=None)
    throughput_kbps: Mapped[float | None] = mapped_column(Float, default=None)
    probes: Mapped[list[dict[str, Any]] | None] = mapped_column(PostgresJSONB, default=None)
    ip_hash: Mapped[str | None] = mapped_column(String(64), default=None)
    notes: Mapped[str | None] = mapped_column(String(500), default=None)
    created_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_utcnow, init=False)


class ConfigRecipe(Base, CreatedAtUTCMixin):
    """A ready-to-use client tuning recipe, unique per user and scenario."""

    __tablename__ = "config_recipes"
    __table_args__ = (UniqueConstraint("fingerprint", name="uq_config_recipes_fingerprint"),)

    fingerprint: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(128), default="")
    scenario: Mapped[str] = mapped_column(String(64), default="general")
    protocol: Mapped[str] = mapped_column(String(32), default="vless")
    transport: Mapped[str] = mapped_column(String(32), default="tcp")
    port: Mapped[int] = mapped_column(Integer, default=443)
    alpn: Mapped[str | None] = mapped_column(String(32), default=None)
    fragment: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    noise: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    mux: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    extra: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    usage_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[dt] = mapped_column(
        DateTime(timezone=True), default_factory=_utcnow, onupdate=_utcnow, init=False
    )


# ---------------------------------------------------------------------------
# Shared subscription pool (free, always updated public sources)
# ---------------------------------------------------------------------------


class SharedSubSource(Base, CreatedAtUTCMixin):
    __tablename__ = "shared_sub_sources"
    __table_args__ = (UniqueConstraint("url", name="uq_shared_sub_sources_url"),)

    name: Mapped[str] = mapped_column(String(128))
    # 512 chars keeps the unique index under MySQL/InnoDB's 3072-byte limit (utf8mb4 = 4 bytes/char).
    url: Mapped[str] = mapped_column(String(512))
    provider: Mapped[str] = mapped_column(String(64), default="public")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    interval_minutes: Mapped[int] = mapped_column(Integer, default=360)
    last_fetch_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)
    last_status: Mapped[str | None] = mapped_column(String(16), default=None)
    last_error: Mapped[str | None] = mapped_column(String(500), default=None)
    last_fetched: Mapped[int] = mapped_column(Integer, default=0)
    success_count: Mapped[int] = mapped_column(Integer, default=0)
    failure_count: Mapped[int] = mapped_column(Integer, default=0)
    health_score: Mapped[float] = mapped_column(Float, default=0.0)
    snapshots: Mapped[list[SharedSubSnapshot]] = relationship(
        back_populates="source", init=False, cascade="all, delete-orphan"
    )


class SharedSubConfig(Base, IdMixin):
    """One deduplicated config from the shared pool."""

    __tablename__ = "shared_sub_configs"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="uq_shared_sub_configs_fingerprint"),
        Index("ix_shared_sub_configs_protocol_healthy", "protocol", "healthy"),
    )

    fingerprint: Mapped[str] = mapped_column(String(64))
    protocol: Mapped[str] = mapped_column(String(32), default="vless")
    host: Mapped[str] = mapped_column(String(256), default="")
    port: Mapped[int | None] = mapped_column(Integer, default=None)
    remark: Mapped[str] = mapped_column(String(128), default="")
    link: Mapped[str] = mapped_column(Text, default="")
    healthy: Mapped[bool] = mapped_column(Boolean, default=True)
    seen_count: Mapped[int] = mapped_column(Integer, default=0)
    last_seen_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)
    snapshots: Mapped[list[SharedSubSnapshot]] = relationship(
        back_populates="config", init=False, cascade="all, delete-orphan"
    )


class SharedSubSnapshot(Base, IdMixin):
    """Which shared source currently carries which config."""

    __tablename__ = "shared_sub_snapshots"
    __table_args__ = (
        UniqueConstraint("source_id", "config_id", name="uq_shared_sub_snapshots_source_config"),
        Index("ix_shared_sub_snapshots_config_id", "config_id"),
    )

    source_id: Mapped[int] = fk_id_column("shared_sub_sources.id", ondelete="CASCADE")
    config_id: Mapped[int] = fk_id_column("shared_sub_configs.id", ondelete="CASCADE")
    last_seen_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_utcnow, init=False)
    source: Mapped[SharedSubSource] = relationship(back_populates="snapshots", init=False)
    config: Mapped[SharedSubConfig] = relationship(back_populates="snapshots", init=False)


# ---------------------------------------------------------------------------
# Shop: plans, wallets, orders, payments, discounts, fraud
# ---------------------------------------------------------------------------


class ShopPlan(Base, CreatedAtUTCMixin):
    __tablename__ = "shop_plans"
    __table_args__ = (UniqueConstraint("name", name="uq_shop_plans_name"),)

    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str | None] = mapped_column(String(1000), default=None)
    price: Mapped[int] = mapped_column(BigInteger, default=0)
    currency: Mapped[str] = mapped_column(String(16), default="IRT")
    duration_days: Mapped[int] = mapped_column(Integer, default=30)
    data_limit: Mapped[int | None] = mapped_column(BigInteger, default=None)
    hwid_limit: Mapped[int | None] = mapped_column(BigInteger, default=None)
    group_ids: Mapped[list[int] | None] = mapped_column(PostgresJSONB, default=None)
    user_template_id: Mapped[int | None] = fk_id_column("user_templates.id", ondelete="SET NULL", default=None)
    owner_admin_id: Mapped[int | None] = fk_id_column("admins.id", ondelete="SET NULL", default=None)
    min_tier: Mapped[str] = mapped_column(String(16), default="user")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=100)
    updated_at: Mapped[dt] = mapped_column(
        DateTime(timezone=True), default_factory=_utcnow, onupdate=_utcnow, init=False
    )


class ShopWallet(Base, CreatedAtUTCMixin):
    """Balance for one Telegram account or one panel user."""

    __tablename__ = "shop_wallets"
    __table_args__ = (UniqueConstraint("owner_key", name="uq_shop_wallets_owner_key"),)

    owner_key: Mapped[str] = mapped_column(String(128))
    admin_id: Mapped[int | None] = fk_id_column("admins.id", ondelete="SET NULL", default=None)
    user_id: Mapped[int | None] = fk_id_column("users.id", ondelete="SET NULL", default=None)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    tier: Mapped[str] = mapped_column(String(16), default="user")
    balance: Mapped[int] = mapped_column(BigInteger, default=0)
    held: Mapped[int] = mapped_column(BigInteger, default=0)
    currency: Mapped[str] = mapped_column(String(16), default="IRT")
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    total_spent: Mapped[int] = mapped_column(BigInteger, default=0)
    total_topup: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[dt] = mapped_column(
        DateTime(timezone=True), default_factory=_utcnow, onupdate=_utcnow, init=False
    )


class ShopWalletTransaction(Base, IdMixin):
    __tablename__ = "shop_wallet_transactions"
    __table_args__ = (Index("ix_shop_wallet_transactions_wallet_created", "wallet_id", "created_at"),)

    wallet_id: Mapped[int] = fk_id_column("shop_wallets.id", ondelete="CASCADE")
    kind: Mapped[str] = mapped_column(String(24), default="topup")
    amount: Mapped[int] = mapped_column(BigInteger, default=0)
    balance_after: Mapped[int] = mapped_column(BigInteger, default=0)
    reference: Mapped[str | None] = mapped_column(String(128), default=None)
    description: Mapped[str | None] = mapped_column(String(500), default=None)
    created_by: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_utcnow, init=False)


class ShopOrder(Base, CreatedAtUTCMixin):
    __tablename__ = "shop_orders"
    __table_args__ = (
        UniqueConstraint("order_no", name="uq_shop_orders_order_no"),
        UniqueConstraint("idempotency_key", name="uq_shop_orders_idempotency_key"),
        Index("ix_shop_orders_wallet_created", "wallet_id", "created_at"),
    )

    order_no: Mapped[str] = mapped_column(String(32))
    wallet_id: Mapped[int] = fk_id_column("shop_wallets.id", ondelete="CASCADE")
    plan_id: Mapped[int | None] = fk_id_column("shop_plans.id", ondelete="SET NULL", default=None)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    username: Mapped[str | None] = mapped_column(String(128), default=None)
    plan_snapshot: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    amount: Mapped[int] = mapped_column(BigInteger, default=0)
    discount_code: Mapped[str | None] = mapped_column(String(64), default=None)
    discount_amount: Mapped[int] = mapped_column(BigInteger, default=0)
    final_amount: Mapped[int] = mapped_column(BigInteger, default=0)
    # pending_approval | paid | fulfilled | cancelled | refunded | failed
    status: Mapped[str] = mapped_column(String(24), default="pending_approval")
    idempotency_key: Mapped[str | None] = mapped_column(String(128), default=None)
    fraud_score: Mapped[int] = mapped_column(Integer, default=0)
    review_reason: Mapped[str | None] = mapped_column(String(500), default=None)
    fulfilled_user_id: Mapped[int | None] = fk_id_column("users.id", ondelete="SET NULL", default=None)
    approved_by: Mapped[int | None] = fk_id_column("admins.id", ondelete="SET NULL", default=None)
    updated_at: Mapped[dt] = mapped_column(
        DateTime(timezone=True), default_factory=_utcnow, onupdate=_utcnow, init=False
    )


class ShopPayment(Base, IdMixin):
    """A manual payment (card-to-card receipt, crypto hash) waiting for an admin decision."""

    __tablename__ = "shop_payments"
    __table_args__ = (
        UniqueConstraint("receipt_hash", name="uq_shop_payments_receipt_hash"),
        Index("ix_shop_payments_order_id", "order_id"),
    )

    order_id: Mapped[int | None] = fk_id_column("shop_orders.id", ondelete="SET NULL", default=None)
    wallet_id: Mapped[int | None] = fk_id_column("shop_wallets.id", ondelete="CASCADE", default=None)
    kind: Mapped[str] = mapped_column(String(16), default="topup")
    method: Mapped[str] = mapped_column(String(24), default="card")
    amount: Mapped[int] = mapped_column(BigInteger, default=0)
    reference: Mapped[str | None] = mapped_column(String(128), default=None)
    note: Mapped[str | None] = mapped_column(String(500), default=None)
    receipt_hash: Mapped[str | None] = mapped_column(String(64), default=None)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    reviewed_by: Mapped[int | None] = fk_id_column("admins.id", ondelete="SET NULL", default=None)
    reviewed_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)
    reject_reason: Mapped[str | None] = mapped_column(String(500), default=None)
    created_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_utcnow, init=False)


class ShopDiscountCode(Base, IdMixin):
    __tablename__ = "shop_discount_codes"
    __table_args__ = (UniqueConstraint("code", name="uq_shop_discount_codes_code"),)

    code: Mapped[str] = mapped_column(String(64))
    percent: Mapped[int] = mapped_column(Integer, default=0)
    amount: Mapped[int] = mapped_column(BigInteger, default=0)
    max_uses: Mapped[int | None] = mapped_column(Integer, default=None)
    uses: Mapped[int] = mapped_column(Integer, default=0)
    per_wallet_limit: Mapped[int] = mapped_column(Integer, default=1)
    expires_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_utcnow, init=False)


class ShopFraudSignal(Base, IdMixin):
    __tablename__ = "shop_fraud_signals"
    __table_args__ = (Index("ix_shop_fraud_signals_subject_created", "subject_key", "created_at"),)

    subject_key: Mapped[str] = mapped_column(String(128))
    signal: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[int | None] = fk_id_column("shop_orders.id", ondelete="SET NULL", default=None)
    payment_id: Mapped[int | None] = fk_id_column("shop_payments.id", ondelete="SET NULL", default=None)
    severity: Mapped[int] = mapped_column(Integer, default=0)
    details: Mapped[dict[str, Any] | None] = mapped_column(PostgresJSONB, default=None)
    created_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_utcnow, init=False)
