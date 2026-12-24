import re
from enum import Enum, StrEnum
from itertools import pairwise
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.proxy import ShadowsocksMethods

from .notification_enable import NotificationEnable
from .validators import DiscordValidator, ProxyValidator, URLValidator

TELEGRAM_TOKEN_PATTERN = r"^\d{8,12}:[A-Za-z0-9_-]{35}$"
BUILTIN_FORMAT_VARIABLES = {
    "SERVER_IP",
    "SERVER_IPV6",
    "USERNAME",
    "DATA_USAGE",
    "DATA_LIMIT",
    "DATA_LEFT",
    "DAYS_LEFT",
    "EXPIRE_DATE",
    "JALALI_EXPIRE_DATE",
    "TIME_LEFT",
    "STATUS_EMOJI",
    "USAGE_PERCENTAGE",
    "ADMIN_USERNAME",
    "PROFILE_TITLE",
    "PROTOCOL",
    "TRANSPORT",
    "url",
    "format",
}
BUILTIN_CUSTOM_VARIABLE_KEYS = {variable.upper() for variable in BUILTIN_FORMAT_VARIABLES}


class RunMethod(StrEnum):
    WEBHOOK = "webhook"
    LONGPOLLING = "long-polling"


class Telegram(BaseModel):
    enable: bool = Field(default=False)
    token: str | None = Field(default=None)
    webhook_url: str | None = Field(default=None)
    webhook_secret: str | None = Field(default=None)
    proxy_url: str | None = Field(default=None)
    method: RunMethod = Field(default=RunMethod.WEBHOOK)

    mini_app_login: bool = Field(default=True)
    mini_app_web_url: str | None = Field(default="")

    for_admins_only: bool = Field(default=True)

    @field_validator("mini_app_web_url")
    @classmethod
    def validate_mini_app_web_url(cls, v):
        return URLValidator.validate_url(v)

    @field_validator("webhook_url")
    def validate_webhook_url(cls, v, values):
        method = values.data.get("method", "webhook")
        if method == "webhook":
            return URLValidator.validate_url(v)

    @field_validator("proxy_url")
    @classmethod
    def validate_proxy_url(cls, v):
        return ProxyValidator.validate_proxy_url(v)

    @field_validator("token")
    @classmethod
    def token_validation(cls, v):
        if not v:
            return v
        if not re.match(TELEGRAM_TOKEN_PATTERN, v):
            raise ValueError("Invalid telegram token format")
        return v

    @model_validator(mode="after")
    def check_enable_requires_token_and_url(self):
        if self.enable and (
            (self.method == RunMethod.WEBHOOK and (not self.token or not self.webhook_url or not self.webhook_secret))
            or (self.method == RunMethod.LONGPOLLING and not self.token)
        ):
            if self.method == RunMethod.WEBHOOK:
                raise ValueError("Telegram bot cannot be enabled without token, webhook_url and webhook_secret.")
            elif self.method == RunMethod.LONGPOLLING:
                raise ValueError("Telegram bot cannot be enabled without token.")
        return self


class WebhookInfo(BaseModel):
    url: str
    secret: str


class Webhook(BaseModel):
    enable: bool = Field(default=False)
    webhooks: list[WebhookInfo] = Field(default=[])
    days_left: list[int] = Field(default=[])
    usage_percent: list[int] = Field(default=[])
    timeout: int = Field(gt=0)
    recurrent: int = Field(gt=0)
    proxy_url: str | None = Field(default=None)

    @field_validator("proxy_url", mode="before")
    @classmethod
    def validate_proxy_url(cls, v):
        return ProxyValidator.validate_proxy_url(v)

    @model_validator(mode="after")
    def check_enable_requires_webhookinfo(self):
        if self.enable and (not self.webhooks or len(self.webhooks) == 0):
            raise ValueError("Webhook cannot be enabled without at least one WebhookInfo.")
        return self


class NotificationChannel(BaseModel):
    """Channel configuration for sending notifications to a specific entity"""

    telegram_chat_id: int | None = Field(default=None)
    telegram_topic_id: int | None = Field(default=None)
    discord_webhook_url: str | None = Field(default=None)

    @field_validator("discord_webhook_url", mode="before")
    @classmethod
    def validate_discord_webhook(cls, value):
        return DiscordValidator.validate_webhook(value)


class NotificationChannels(BaseModel):
    """Per-object notification channels"""

    admin: NotificationChannel = Field(default_factory=NotificationChannel)
    admin_role: NotificationChannel = Field(default_factory=NotificationChannel)
    core: NotificationChannel = Field(default_factory=NotificationChannel)
    group: NotificationChannel = Field(default_factory=NotificationChannel)
    host: NotificationChannel = Field(default_factory=NotificationChannel)
    node: NotificationChannel = Field(default_factory=NotificationChannel)
    user: NotificationChannel = Field(default_factory=NotificationChannel)
    user_template: NotificationChannel = Field(default_factory=NotificationChannel)
    api_key: NotificationChannel = Field(default_factory=NotificationChannel)


class NotificationSettings(BaseModel):
    # Define Which Notfication System Work's
    notify_telegram: bool = Field(default=False)
    notify_discord: bool = Field(default=False)

    # Telegram Settings
    telegram_api_token: str | None = Field(default=None)

    # Fallback Telegram Channel
    telegram_chat_id: int | None = Field(default=None)
    telegram_topic_id: int | None = Field(default=None)

    # Fallback Discord Settings
    discord_webhook_url: str | None = Field(default=None)

    # Per-object notification channels
    channels: NotificationChannels = Field(default_factory=NotificationChannels)

    # Proxy Settings
    proxy_url: str | None = Field(default=None)

    max_retries: int = Field(gt=1)

    @field_validator("proxy_url", mode="before")
    @classmethod
    def validate_proxy_url(cls, v):
        return ProxyValidator.validate_proxy_url(v)

    @field_validator("discord_webhook_url", mode="before")
    @classmethod
    def validate_discord_webhook(cls, value):
        return DiscordValidator.validate_webhook(value)

    @model_validator(mode="after")
    def check_notify_discord_requires_url(self):
        if self.notify_discord and not self.discord_webhook_url:
            raise ValueError("Discord notification cannot be enabled without webhook url.")
        return self

    @model_validator(mode="after")
    def check_notify_telegram_requires_token_and_id(self):
        if self.notify_telegram and not self.telegram_api_token:
            raise ValueError("Telegram notification cannot be enabled without token.")
        if self.notify_telegram and not self.telegram_chat_id:
            raise ValueError("Telegram notification cannot be enabled without chat id.")
        return self


class ConfigFormat(str, Enum):
    links = "links"
    links_base64 = "links_base64"
    xray = "xray"
    wireguard = "wireguard"
    sing_box = "sing_box"
    clash = "clash"
    clash_meta = "clash_meta"
    outline = "outline"
    block = "block"


class HeaderPlacement(StrEnum):
    header = "header"
    body_start = "body_start"
    body_end = "body_end"


class SubRule(BaseModel):
    pattern: str
    target: ConfigFormat
    response_headers: dict[str, Any] = Field(default_factory=dict)


class SubFormatEnable(BaseModel):
    links: bool = Field(default=True)
    links_base64: bool = Field(default=True)
    xray: bool = Field(default=True)
    wireguard: bool = Field(default=True)
    sing_box: bool = Field(default=True)
    clash: bool = Field(default=True)
    clash_meta: bool = Field(default=True)
    outline: bool = Field(default=True)


class Platform(StrEnum):
    ANDROID = "android"
    IOS = "ios"
    WINDOWS = "windows"
    MACOS = "macos"
    LINUX = "linux"
    APPLETV = "appletv"
    ANDROIDTV = "androidtv"


class Language(StrEnum):
    FA = "fa"
    EN = "en"
    RU = "ru"
    ZH = "zh"


class DownloadLink(BaseModel):
    name: str = Field(max_length=64)
    url: str
    language: Language


class Application(BaseModel):
    name: str = Field(max_length=32)
    icon_url: str = Field(default="", max_length=512)
    import_url: str = Field(default="", max_length=256)
    description: dict[Language, str] = Field(default_factory=dict)
    recommended: bool = Field(False)
    show_when_hwid_enabled: bool = Field(False)
    platform: Platform
    download_links: list[DownloadLink]

    @field_validator("import_url")
    @classmethod
    def validate_import_url(cls, v: str) -> str:
        """Validate import_url contains {url} if not empty."""
        if v and "{url}" not in v:
            raise ValueError("import_url must contain {url} placeholder for URL replacement")
        return v


class CustomVariable(BaseModel):
    key: str = Field(max_length=64)
    value: str = Field(default="", max_length=512)

    @field_validator("key", mode="before")
    @classmethod
    def normalize_key(cls, value):
        if not isinstance(value, str):
            raise TypeError("Variable key must be a string")
        value = value.strip()
        if value.startswith("{") and value.endswith("}"):
            value = value[1:-1].strip()
        return value.upper()

    @field_validator("key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", value):
            raise ValueError("Variable key must use uppercase letters, numbers, and underscores")
        return value

    @field_validator("value")
    @classmethod
    def validate_value_format(cls, value: str) -> str:
        try:
            value.format_map({key: "" for key in BUILTIN_FORMAT_VARIABLES})
        except ValueError:
            raise ValueError("Invalid formatting variables")
        except KeyError:
            pass
        return value


def validate_custom_variables(value: list[CustomVariable]) -> list[CustomVariable]:
    seen: set[str] = set()
    for variable in value:
        if variable.key.upper() in BUILTIN_CUSTOM_VARIABLE_KEYS:
            raise ValueError(f"Custom variable {variable.key} conflicts with a built-in variable")
        if variable.key in seen:
            raise ValueError(f"Duplicate custom variable {variable.key}")
        seen.add(variable.key)
    return value


class Subscription(BaseModel):
    url_prefix: str = Field(default="")
    update_interval: int = Field(default=12)
    support_url: str = Field(default="https://t.me/")
    profile_title: str = Field(default="Subscription")
    # only supported by v2RayTun and Happ apps
    announce: str = Field(default="", max_length=128)
    announce_url: str = Field(default="")
    response_headers: dict[str, Any] = Field(default_factory=dict)
    header_placement: HeaderPlacement = Field(default=HeaderPlacement.header)
    # Rules To Seperate Clients And Send Config As Needed
    rules: list[SubRule]
    manual_sub_request: SubFormatEnable = Field(default_factory=SubFormatEnable)
    applications: list[Application] = Field(default_factory=list)
    allow_browser_config: bool = Field(default=True)
    disable_sub_template: bool = Field(default=False)
    randomize_order: bool = Field(default=False)
    custom_variables: list[CustomVariable] = Field(default_factory=list)
    # Subscription updates (client user agents) kept per user, 0 or less keeps all
    clients_limit: int = Field(default=10)

    @field_validator("url_prefix")
    @classmethod
    def validate_url_prefix(cls, v: str) -> str:
        return v.strip("/")

    @field_validator("custom_variables")
    @classmethod
    def validate_custom_variables(cls, value: list[CustomVariable]) -> list[CustomVariable]:
        return validate_custom_variables(value)

    @field_validator("applications")
    @classmethod
    def validate_recommended_apps(cls, v: list[Application]) -> list[Application]:
        """Validate that each platform has at most one recommended app per subscription type."""
        platform_recommended = {}

        for app in v:
            if app.recommended:
                recommendation_key = (app.platform, app.show_when_hwid_enabled)
                if recommendation_key in platform_recommended:
                    subscription_type = "device-bound" if app.show_when_hwid_enabled else "standard"
                    raise ValueError(
                        f"Multiple recommended {subscription_type} applications found for platform '{app.platform}'."
                    )
                platform_recommended[recommendation_key] = app.name

        return v


class HWIDSettings(BaseModel):
    enabled: bool = Field(default=True)
    forced: bool = Field(default=False)
    require_hwid_for_manual_sub: bool = Field(default=False)
    fallback_limit: int | None = Field(default=None, ge=0)
    min_limit: int | None = Field(default=None, ge=0)
    max_limit: int | None = Field(default=None, ge=0)


class OnHoldTimeoutAction(StrEnum):
    activate = "activate"
    disable = "disable"
    delete = "delete"


class UsageSettings(BaseModel):
    record_node_usage: bool = Field(default=True)
    # PostgreSQL only
    record_node_stats: bool = Field(default=False)
    reset_usage_clean_chart_data: bool = Field(default=False)
    # Store usage per outbound tag per node; adds rows to node_outbound_usages
    record_outbound_usage: bool = Field(default=False)


class NodeHealthSettings(BaseModel):
    # Consecutive failed checks before a node is reported as error
    fail_threshold: int = Field(default=3, ge=1)
    # Consecutive good checks before a node is reported as healthy again
    recover_threshold: int = Field(default=2, ge=1)
    # Seconds a health probe waits for the node
    probe_timeout: int = Field(default=5, ge=1)
    # Upper bound in seconds between probes of a node in error, 0 probes on every run
    max_backoff: int = Field(default=60, ge=0)


class General(BaseModel):
    default_method: ShadowsocksMethods = Field(default=ShadowsocksMethods.CHACHA20_POLY1305)
    on_hold_timeout_action: OnHoldTimeoutAction = Field(default=OnHoldTimeoutAction.activate)
    custom_variables: list[CustomVariable] | None = Field(default=None)
    usage: UsageSettings = Field(default_factory=UsageSettings)
    node_health: NodeHealthSettings = Field(default_factory=NodeHealthSettings)
    stop_nodes_on_shutdown: bool = Field(default=True)

    @field_validator("custom_variables")
    @classmethod
    def validate_custom_variables(cls, value: list[CustomVariable] | None) -> list[CustomVariable] | None:
        if value is None:
            return None
        return validate_custom_variables(value)


class CleanupSettings(BaseModel):
    """Automatic retention periods. ``None`` keeps the corresponding data indefinitely."""

    expired_users_retention_days: int | None = Field(default=None, ge=0, le=36_500)
    # Also delete limited users after the same period
    include_limited_users: bool = Field(default=False)
    usage_history_retention_days: int | None = Field(default=None, ge=1, le=36_500)
    node_stats_retention_days: int | None = Field(default=None, ge=1, le=36_500)
    # Usage rows older than these are merged into hourly, 12-hour and daily buckets
    usage_rollup_hourly_after_days: int | None = Field(default=None, ge=1, le=36_500)
    usage_rollup_half_day_after_days: int | None = Field(default=None, ge=1, le=36_500)
    usage_rollup_daily_after_days: int | None = Field(default=None, ge=1, le=36_500)

    @model_validator(mode="after")
    def check_rollup_order(self):
        enabled = [
            days
            for days in (
                self.usage_rollup_hourly_after_days,
                self.usage_rollup_half_day_after_days,
                self.usage_rollup_daily_after_days,
            )
            if days is not None
        ]
        if any(finer >= coarser for finer, coarser in pairwise(enabled)):
            raise ValueError("Usage rollup days must increase from hourly to 12-hour to daily.")
        return self


class AgentProvider(StrEnum):
    """LLM backend. ``offline`` uses the deterministic planner that ships with the panel."""

    OFFLINE = "offline"
    OPENAI = "openai"  # any OpenAI-compatible /chat/completions endpoint


class AgentRemoteSource(BaseModel):
    name: str = Field(max_length=128)
    url: str = Field(max_length=1024)
    language: str = Field(default="fa", max_length=8)
    enabled: bool = Field(default=True)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return URLValidator.validate_url(value)


class AgentKnowledgeSettings(BaseModel):
    include_curated: bool = Field(default=True)
    include_builtin_docs: bool = Field(default=True)
    include_openapi: bool = Field(default=True)
    include_panel_snapshot: bool = Field(default=True)
    # 0 disables automatic refresh; admins can always trigger a sync by hand
    auto_sync_minutes: int = Field(default=360, ge=0, le=43_200)
    remote_sources: list[AgentRemoteSource] = Field(default_factory=list)
    max_documents: int = Field(default=4000, ge=50, le=50_000)
    chunk_chars: int = Field(default=1200, ge=300, le=8000)
    top_k: int = Field(default=6, ge=1, le=20)
    max_source_bytes: int = Field(default=2_000_000, ge=10_000, le=20_000_000)


class AgentLimitSettings(BaseModel):
    max_message_chars: int = Field(default=2000, ge=100, le=8000)
    max_tool_calls: int = Field(default=3, ge=0, le=10)
    messages_per_hour: int = Field(default=60, ge=1, le=10_000)
    conversations_per_day: int = Field(default=200, ge=1, le=100_000)


class SmartConnectionSettings(BaseModel):
    enabled: bool = Field(default=True)
    require_token: bool = Field(default=True)
    min_score: int = Field(default=0, ge=0, le=100)
    # Empty keeps the per-install secret used for fingerprints
    uniqueness_salt: str = Field(default="", max_length=128)
    # How long one client tuning recipe stays valid before a new test is expected
    recipe_ttl_hours: int = Field(default=168, ge=1, le=8760)
    max_tests_per_day: int = Field(default=24, ge=1, le=10_000)
    apply_to_subscription: bool = Field(default=False)


class AgentLandingSettings(BaseModel):
    enabled: bool = Field(default=True)
    slug: str = Field(default="share", max_length=64)
    title: str = Field(default="اشتراک اختصاصی", max_length=128)
    subtitle: str = Field(default="پلن، کیف پول و اتصال هوشمند", max_length=256)
    support_url: str = Field(default="", max_length=512)
    theme_color: str = Field(default="#6366f1", max_length=16)
    show_plans: bool = Field(default=True)
    show_wallet: bool = Field(default=True)
    show_shared_subs: bool = Field(default=True)
    show_smart_test: bool = Field(default=True)

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, value: str) -> str:
        value = value.strip().strip("/")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value or ""):
            raise ValueError("slug may only contain letters, digits, dash and underscore")
        return value


class AgentSettings(BaseModel):
    enable: bool = Field(default=True)
    provider: AgentProvider = Field(default=AgentProvider.OFFLINE)
    base_url: str = Field(default="https://api.openai.com/v1")
    api_key: str | None = Field(default=None)
    model: str = Field(default="gpt-4o-mini", max_length=128)
    temperature: float = Field(default=0.2, ge=0, le=2)
    max_tokens: int = Field(default=800, ge=64, le=8192)
    timeout_seconds: int = Field(default=30, ge=3, le=180)
    language: str = Field(default="fa", max_length=8)
    telegram_enable: bool = Field(default=True)
    telegram_allow_clients: bool = Field(default=True)
    require_confirmation_for_writes: bool = Field(default=True)
    allow_tools: list[str] = Field(default_factory=list)
    system_prompt_extra: str = Field(default="", max_length=4000)
    # Markdown "operating principles" for every agent channel. Empty means: use the bundled file.
    instructions: str = Field(default="", max_length=20_000)
    knowledge: AgentKnowledgeSettings = Field(default_factory=AgentKnowledgeSettings)
    limits: AgentLimitSettings = Field(default_factory=AgentLimitSettings)
    smart_connection: SmartConnectionSettings = Field(default_factory=SmartConnectionSettings)
    landing: AgentLandingSettings = Field(default_factory=AgentLandingSettings)

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return URLValidator.validate_url(value.strip().rstrip("/"))

    @model_validator(mode="after")
    def check_provider_credentials(self):
        if self.enable and self.provider == AgentProvider.OPENAI and not self.api_key:
            raise ValueError("Agent provider openai needs an api_key")
        return self

    def for_display(self) -> AgentSettings:
        """Copy safe to return over the API: the provider key never leaves the panel."""
        data = self.model_dump()
        if data.get("api_key"):
            data["api_key"] = "***"
        return AgentSettings.model_validate(data)


class ShopPaymentSettings(BaseModel):
    card_number: str | None = Field(default=None, max_length=32)
    card_holder: str | None = Field(default=None, max_length=128)
    crypto_addresses: dict[str, str] = Field(default_factory=dict)
    instructions: str = Field(default="", max_length=2000)


class ShopFraudSettings(BaseModel):
    enabled: bool = Field(default=True)
    # Orders whose fraud score reaches this value wait for an admin decision
    approval_threshold: int = Field(default=60, ge=1, le=100)
    max_orders_per_hour: int = Field(default=5, ge=1, le=1000)
    max_topups_per_day: int = Field(default=5, ge=1, le=1000)
    block_duplicate_receipt: bool = Field(default=True)
    block_wallet_on_high_risk: bool = Field(default=False)


class ShopSettings(BaseModel):
    enable: bool = Field(default=False)
    currency: str = Field(default="IRT", max_length=16)
    min_topup: int = Field(default=10_000, ge=0)
    max_topup: int = Field(default=50_000_000, ge=1)
    require_admin_approval: bool = Field(default=True)
    auto_fulfill: bool = Field(default=True)
    reseller_discount_percent: int = Field(default=0, ge=0, le=100)
    support_url: str = Field(default="", max_length=512)
    payment: ShopPaymentSettings = Field(default_factory=ShopPaymentSettings)
    fraud: ShopFraudSettings = Field(default_factory=ShopFraudSettings)

    @model_validator(mode="after")
    def check_topup_range(self):
        if self.max_topup < self.min_topup:
            raise ValueError("max_topup must be greater than or equal to min_topup")
        return self


class SettingsSchema(BaseModel):
    telegram: Telegram | None = Field(default=None)
    webhook: Webhook | None = Field(default=None)
    notification_settings: NotificationSettings | None = Field(default=None)
    notification_enable: NotificationEnable | None = Field(default=None)
    subscription: Subscription | None = Field(default=None)
    hwid: HWIDSettings | None = Field(default=None)
    general: General | None = Field(default=None)
    cleanup: CleanupSettings | None = Field(default=None)
    agent: AgentSettings | None = Field(default=None)
    shop: ShopSettings | None = Field(default=None)

    model_config = ConfigDict(from_attributes=True)
