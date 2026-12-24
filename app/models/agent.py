"""API models for the panel assistant, knowledge base, smart connection and shared sub pool."""

from datetime import datetime as dt
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.settings import (
    AgentKnowledgeSettings,
    AgentLandingSettings,
    AgentLimitSettings,
    AgentProvider,
    SmartConnectionSettings,
)
from app.models.validators import URLValidator

# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------


class KnowledgeSourceKind(StrEnum):
    CURATED = "curated"
    BUILTIN_DOCS = "builtin_docs"
    OPENAPI = "openapi"
    PANEL_SNAPSHOT = "panel_snapshot"
    REMOTE_URL = "remote_url"


class KnowledgeSourceCreate(BaseModel):
    name: str = Field(max_length=128)
    kind: KnowledgeSourceKind = KnowledgeSourceKind.REMOTE_URL
    url: str | None = Field(default=None, max_length=1024)
    language: str = Field(default="fa", max_length=8)
    enabled: bool = True
    priority: int = Field(default=100, ge=0, le=10_000)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        return URLValidator.validate_url(value)


class KnowledgeSourceModify(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    url: str | None = Field(default=None, max_length=1024)
    language: str | None = Field(default=None, max_length=8)
    enabled: bool | None = None
    priority: int | None = Field(default=None, ge=0, le=10_000)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        return URLValidator.validate_url(value)


class KnowledgeSourceResponse(BaseModel):
    id: int
    name: str
    kind: str
    url: str | None = None
    language: str
    enabled: bool
    priority: int
    builtin: bool
    last_sync_at: dt | None = None
    last_sync_status: str | None = None
    last_sync_error: str | None = None
    last_sync_documents: int = 0
    documents: int = 0

    model_config = ConfigDict(from_attributes=True)


class KnowledgeDocumentResponse(BaseModel):
    id: int
    source_id: int
    doc_key: str
    title: str
    kind: str
    language: str
    tokens: int
    updated_at: dt

    model_config = ConfigDict(from_attributes=True)


class KnowledgeSearchHit(BaseModel):
    doc_key: str
    title: str
    source: str
    score: float
    snippet: str


class KnowledgeSearchResult(BaseModel):
    query: str
    hits: list[KnowledgeSearchHit]
    took_ms: float


class KnowledgeSyncItem(BaseModel):
    source: str
    status: str
    documents: int = 0
    removed: int = 0
    error: str | None = None


class KnowledgeSyncResponse(BaseModel):
    triggered_by: str
    documents: int
    sources: list[KnowledgeSyncItem]


class AgentStatusResponse(BaseModel):
    enabled: bool
    provider: str
    model: str
    documents: int
    sources: int
    last_sync_at: dt | None = None
    last_sync_error: str | None = None
    stale: bool = False
    telegram_enabled: bool
    smart_connection_enabled: bool
    shared_sub_configs: int
    shared_sub_healthy: int
    landing_slug: str
    instructions_custom: bool = False
    instructions_chars: int = 0


# ---------------------------------------------------------------------------
# Agent settings and operating principles
# ---------------------------------------------------------------------------


class AgentSettingsUpdate(BaseModel):
    """Partial update of the ``settings.agent`` section, safe to call over the API."""

    enable: bool | None = None
    provider: AgentProvider | None = None
    base_url: str | None = Field(default=None, max_length=512)
    api_key: str | None = Field(default=None, max_length=512)
    model: str | None = Field(default=None, max_length=128)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=64, le=8192)
    timeout_seconds: int | None = Field(default=None, ge=3, le=180)
    language: str | None = Field(default=None, max_length=8)
    telegram_enable: bool | None = None
    telegram_allow_clients: bool | None = None
    require_confirmation_for_writes: bool | None = None
    allow_tools: list[str] | None = None
    system_prompt_extra: str | None = Field(default=None, max_length=4000)
    instructions: str | None = None
    knowledge: AgentKnowledgeSettings | None = None
    limits: AgentLimitSettings | None = None
    smart_connection: SmartConnectionSettings | None = None
    landing: AgentLandingSettings | None = None

    model_config = ConfigDict(extra="forbid")


class AgentInstructionsResponse(BaseModel):
    content: str
    is_default: bool
    default_content: str
    max_chars: int
    prompt_chars: int


class AgentInstructionsUpdate(BaseModel):
    content: str = Field(default="", max_length=20_000)

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------


class AgentChannel(StrEnum):
    API = "api"
    TELEGRAM = "telegram"
    LANDING = "landing"


class AgentMessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    SYSTEM = "system"


class AgentActionStatus(StrEnum):
    PROPOSED = "proposed"
    EXECUTED = "executed"
    REJECTED = "rejected"
    FAILED = "failed"


class AgentTier(StrEnum):
    USER = "user"
    RESELLER = "reseller"
    ADMIN = "admin"
    OWNER = "owner"


class PendingAction(BaseModel):
    id: int
    tool: str
    summary: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class AgentActionResponse(BaseModel):
    id: int
    tool: str
    status: str
    summary: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    created_at: dt
    executed_at: dt | None = None

    model_config = ConfigDict(from_attributes=True)


class AgentChatRequest(BaseModel):
    text: str = Field(min_length=1, max_length=8000)
    session_key: str | None = Field(default=None, max_length=128)
    locale: str = Field(default="fa", max_length=8)
    confirm_action_id: int | None = None
    landing_token: str | None = Field(default=None, max_length=128)


class AgentChatResponse(BaseModel):
    session_key: str
    reply: str
    intent: str = "answer"
    provider: str = "offline"
    citations: list[KnowledgeSearchHit] = Field(default_factory=list)
    pending_action: PendingAction | None = None
    executed: list[AgentActionResponse] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


class AgentConversationResponse(BaseModel):
    id: int
    session_key: str
    channel: str
    tier: str
    admin_id: int | None = None
    telegram_id: int | None = None
    message_count: int
    last_message_at: dt | None = None
    created_at: dt

    model_config = ConfigDict(from_attributes=True)


class AgentConversationsResponse(BaseModel):
    conversations: list[AgentConversationResponse]
    total: int


class AgentMessageResponse(BaseModel):
    id: int
    role: str
    content: str
    intent: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    created_at: dt

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Smart connection
# ---------------------------------------------------------------------------


class NetworkInfo(BaseModel):
    isp: str | None = Field(default=None, max_length=128)
    asn: str | None = Field(default=None, max_length=64)
    country: str | None = Field(default=None, max_length=8)
    connection: str | None = Field(default=None, max_length=32)  # mobile | wifi | fixed
    operator: str | None = Field(default=None, max_length=64)


class OperatorRestrictions(BaseModel):
    udp_blocked: bool = False
    tls_blocked: bool = False
    sni_blocked: bool = False
    dns_poisoned: bool = False
    throttling: bool = False
    captcha: bool = False
    blocked_ports: list[int] = Field(default_factory=list)

    @field_validator("blocked_ports")
    @classmethod
    def validate_ports(cls, value: list[int]) -> list[int]:
        ports = sorted({int(port) for port in value if isinstance(port, int) and 0 < int(port) < 65536})
        return ports[:32]


class ProtocolProbe(BaseModel):
    protocol: str = Field(max_length=32)
    transport: str = Field(default="tcp", max_length=32)
    ok: bool = False
    latency_ms: float | None = Field(default=None, ge=0, le=120_000)
    handshake_ms: float | None = Field(default=None, ge=0, le=120_000)
    packet_loss: float | None = Field(default=None, ge=0, le=1)
    throughput_kbps: float | None = Field(default=None, ge=0, le=10_000_000)
    error: str | None = Field(default=None, max_length=200)


class DeviceInfo(BaseModel):
    platform: str | None = Field(default=None, max_length=32)
    app: str | None = Field(default=None, max_length=64)
    app_version: str | None = Field(default=None, max_length=32)


class SmartTestPayload(BaseModel):
    token: str | None = Field(default=None, max_length=128)
    network: NetworkInfo = Field(default_factory=NetworkInfo)
    restrictions: OperatorRestrictions = Field(default_factory=OperatorRestrictions)
    probes: list[ProtocolProbe] = Field(default_factory=list, max_length=24)
    device: DeviceInfo = Field(default_factory=DeviceInfo)
    latency_ms: float | None = Field(default=None, ge=0, le=120_000)
    jitter_ms: float | None = Field(default=None, ge=0, le=120_000)
    packet_loss: float | None = Field(default=None, ge=0, le=1)
    throughput_kbps: float | None = Field(default=None, ge=0, le=10_000_000)
    notes: str | None = Field(default=None, max_length=500)


class RecipeResponse(BaseModel):
    id: int
    fingerprint: str
    name: str
    scenario: str
    protocol: str
    transport: str
    port: int
    alpn: str | None = None
    fragment: dict[str, Any] | None = None
    noise: dict[str, Any] | None = None
    mux: dict[str, Any] | None = None
    extra: dict[str, Any] | None = None
    score: float
    usage_count: int = 0

    model_config = ConfigDict(from_attributes=True)


class SmartTestResponse(BaseModel):
    profile_token: str
    test_id: int
    score: float
    grade: str
    best_transport: str | None = None
    recommended: RecipeResponse
    alternatives: list[RecipeResponse] = Field(default_factory=list)
    explanation: list[str] = Field(default_factory=list)
    client_snippet: dict[str, Any] = Field(default_factory=dict)
    restrictions_detected: list[str] = Field(default_factory=list)


class SmartProfileResponse(BaseModel):
    id: int
    session_token: str
    channel: str
    user_id: int | None = None
    telegram_id: int | None = None
    network: dict[str, Any] | None = None
    restrictions: dict[str, Any] | None = None
    device: dict[str, Any] | None = None
    score: float
    best_transport: str | None = None
    last_test_at: dt | None = None
    created_at: dt

    model_config = ConfigDict(from_attributes=True)


class SmartProfilesResponse(BaseModel):
    profiles: list[SmartProfileResponse]
    total: int


# ---------------------------------------------------------------------------
# Shared sub pool
# ---------------------------------------------------------------------------


class SharedSubSourceCreate(BaseModel):
    name: str = Field(max_length=128)
    url: str = Field(max_length=1024)
    provider: str = Field(default="public", max_length=64)
    enabled: bool = True
    interval_minutes: int = Field(default=360, ge=5, le=43_200)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return URLValidator.validate_url(value)


class SharedSubSourceModify(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    url: str | None = Field(default=None, max_length=1024)
    enabled: bool | None = None
    interval_minutes: int | None = Field(default=None, ge=5, le=43_200)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        return URLValidator.validate_url(value)


class SharedSubSourceResponse(BaseModel):
    id: int
    name: str
    url: str
    provider: str
    enabled: bool
    builtin: bool
    interval_minutes: int
    last_fetch_at: dt | None = None
    last_status: str | None = None
    last_error: str | None = None
    last_fetched: int = 0
    success_count: int = 0
    failure_count: int = 0
    health_score: float = 0.0
    configs: int = 0

    model_config = ConfigDict(from_attributes=True)


class SharedSubSyncItem(BaseModel):
    source: str
    status: str
    fetched: int = 0
    added: int = 0
    refreshed: int = 0
    pruned: int = 0
    error: str | None = None


class SharedSubSyncResponse(BaseModel):
    sources: list[SharedSubSyncItem]
    configs: int
    healthy: int


class SharedSubStatsResponse(BaseModel):
    sources: int
    enabled_sources: int
    configs: int
    healthy: int
    by_protocol: dict[str, int]
    last_sync_at: dt | None = None


# ---------------------------------------------------------------------------
# Landing page
# ---------------------------------------------------------------------------


class LandingPageConfig(BaseModel):
    enabled: bool
    slug: str
    title: str
    subtitle: str
    support_url: str
    theme_color: str
    show_plans: bool
    show_wallet: bool
    show_shared_subs: bool
    show_smart_test: bool
    admin_username: str | None = None
    smart_test_enabled: bool
