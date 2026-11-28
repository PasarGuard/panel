from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from role import Role


class EnvSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        secrets_dir="/run/secrets" if Path("/run/secrets").is_dir() else None,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        return init_settings, file_secret_settings, env_settings, dotenv_settings


class RuntimeSettings(EnvSettings):
    testing: bool = Field(default=False, validation_alias="TESTING")
    debug: bool = Field(default=False, validation_alias="DEBUG")
    docs: bool = Field(default=False, validation_alias="DOCS")
    role: Role = Field(default=Role.ALL_IN_ONE, validation_alias="ROLE")

    @field_validator("role", mode="before")
    @classmethod
    def parse_role(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip().lower()
        return value


runtime_settings = RuntimeSettings()


class DatabaseSettings(EnvSettings):
    url: str = Field(default="sqlite+aiosqlite:///db.sqlite3", validation_alias="SQLALCHEMY_DATABASE_URL")
    pool_size: int = Field(default=5, ge=1, validation_alias="SQLALCHEMY_POOL_SIZE")
    max_overflow: int = Field(default=5, ge=0, validation_alias="SQLALCHEMY_MAX_OVERFLOW")
    pool_recycle: int = Field(default=300, ge=-1, validation_alias="SQLALCHEMY_POOL_RECYCLE")
    pool_timeout: int = Field(default=5, gt=0, validation_alias="SQLALCHEMY_POOL_TIMEOUT")
    connect_timeout: int = Field(default=5, gt=0, validation_alias="SQLALCHEMY_CONNECT_TIMEOUT")
    echo_queries: bool = Field(default=False, validation_alias="ECHO_SQL_QUERIES")

    @cached_property
    def is_postgresql(self) -> bool:
        return self.url.startswith("postgresql")

    @cached_property
    def is_mysql(self) -> bool:
        return self.url.startswith(("mysql", "mariadb"))

    @cached_property
    def is_sqlite(self) -> bool:
        return self.url.startswith("sqlite")

    def connection_ceiling(self, process_count: int = 1) -> int:
        """Return the configured QueuePool connection ceiling across processes."""
        if process_count < 1:
            raise ValueError("process_count must be at least 1")
        if self.is_sqlite:
            return 0
        return (self.pool_size + self.max_overflow) * process_count


class ServerSettings(EnvSettings):
    host: str = Field(default="0.0.0.0", validation_alias="UVICORN_HOST")
    port: int = Field(default=8000, validation_alias="UVICORN_PORT")
    uds: str | None = Field(default=None, validation_alias="UVICORN_UDS")
    ssl_certfile: str | None = Field(default=None, validation_alias="UVICORN_SSL_CERTFILE")
    ssl_keyfile: str | None = Field(default=None, validation_alias="UVICORN_SSL_KEYFILE")
    ssl_ca_type: str = Field(default="public", validation_alias="UVICORN_SSL_CA_TYPE")
    workers: int = Field(default=1, validation_alias="UVICORN_WORKERS")
    loop: str = Field(default="auto", validation_alias="UVICORN_LOOP")
    proxy_headers: bool = Field(default=False, validation_alias="UVICORN_PROXY_HEADERS")
    forwarded_allow_ips: str | list[str] = Field(default="127.0.0.1", validation_alias="UVICORN_FORWARDED_ALLOW_IPS")
    gzip_enabled: bool = Field(default=True, validation_alias="GZIP_ENABLED")
    gzip_minimum_size: int = Field(default=1000, ge=1, validation_alias="GZIP_MINIMUM_SIZE")

    @field_validator("ssl_ca_type")
    @classmethod
    def normalize_ssl_ca_type(cls, value: str) -> str:
        return value.lower()

    @cached_property
    def has_ssl(self) -> bool:
        return bool(self.ssl_certfile and self.ssl_keyfile)


class DashboardSettings(EnvSettings):
    path: str = Field(default="/dashboard/", validation_alias="DASHBOARD_PATH")
    vite_base_api: str = Field(default="/", validation_alias="VITE_BASE_API")


class NatsSettings(EnvSettings):
    enabled: bool = Field(default=False, validation_alias="NATS_ENABLED")
    url: str = Field(default="nats://localhost:4222", validation_alias="NATS_URL")
    worker_sync_subject: str = Field(default="pasarguard.worker_sync", validation_alias="NATS_WORKER_SYNC_SUBJECT")
    node_command_subject: str = Field(default="pasarguard.node.command", validation_alias="NATS_NODE_COMMAND_SUBJECT")
    node_rpc_subject: str = Field(default="pasarguard.node.rpc", validation_alias="NATS_NODE_RPC_SUBJECT")
    scheduler_rpc_subject: str = Field(
        default="pasarguard.scheduler.rpc", validation_alias="NATS_SCHEDULER_RPC_SUBJECT"
    )
    node_log_subject: str = Field(default="pasarguard.node.logs", validation_alias="NATS_NODE_LOG_SUBJECT")
    node_rpc_timeout: float = Field(default=30.0, validation_alias="NATS_NODE_RPC_TIMEOUT")
    scheduler_rpc_timeout: float = Field(default=5.0, validation_alias="NATS_SCHEDULER_RPC_TIMEOUT")
    node_command_max_payload_bytes: int = Field(default=900000, validation_alias="NATS_NODE_COMMAND_MAX_PAYLOAD_BYTES")
    node_update_users_batch_size: int = Field(default=100, validation_alias="NATS_NODE_UPDATE_USERS_BATCH_SIZE")
    core_pubsub_channel: str = Field(default="core_hosts_updates", validation_alias="CORE_PUBSUB_CHANNEL")
    host_pubsub_channel: str = Field(default="host_manager_updates", validation_alias="HOST_PUBSUB_CHANNEL")
    telegram_kv_bucket: str = Field(default="pasarguard_telegram", validation_alias="NATS_TELEGRAM_KV_BUCKET")
    node_user_sync_kv_bucket: str = Field(
        default="pasarguard_node_user_sync", validation_alias="NATS_NODE_USER_SYNC_KV_BUCKET"
    )
    node_lifecycle_kv_bucket: str = Field(
        default="pasarguard_node_lifecycle", validation_alias="NATS_NODE_LIFECYCLE_KV_BUCKET"
    )
    scheduler_leader_kv_bucket: str = Field(
        default="pasarguard_scheduler_leader", validation_alias="NATS_SCHEDULER_LEADER_KV_BUCKET"
    )
    notification_stream: str = Field(default="NOTIFICATIONS", validation_alias="NATS_NOTIFICATION_STREAM")
    notification_subject: str = Field(default="notifications.queue", validation_alias="NATS_NOTIFICATION_SUBJECT")
    notification_consumer: str = Field(default="notification_workers", validation_alias="NATS_NOTIFICATION_CONSUMER")
    webhook_stream: str = Field(default="WEBHOOK_NOTIFICATIONS", validation_alias="NATS_WEBHOOK_STREAM")
    webhook_subject: str = Field(default="notifications.webhook", validation_alias="NATS_WEBHOOK_SUBJECT")
    webhook_consumer: str = Field(default="webhook_workers", validation_alias="NATS_WEBHOOK_CONSUMER")


class CorsSettings(EnvSettings):
    allowed_origins_raw: str = Field(default="*", validation_alias="ALLOWED_ORIGINS")

    @cached_property
    def allowed_origins(self) -> list[str]:
        return [origin.strip() for origin in self.allowed_origins_raw.split(",") if origin.strip()]


class SubscriptionEnvSettings(EnvSettings):
    xray_path: str = Field(default="", validation_alias="XRAY_SUBSCRIPTION_PATH")
    fallback_path: str = Field(default="sub", validation_alias="SUBSCRIPTION_PATH")
    external_config: str = Field(default="", validation_alias="EXTERNAL_CONFIG")

    @cached_property
    def path(self) -> str:
        return (self.xray_path or self.fallback_path).strip("/")


class JwtSettings(EnvSettings):
    access_token_expire_minutes: int = Field(default=1440, validation_alias="JWT_ACCESS_TOKEN_EXPIRE_MINUTES")


class TemplateSettings(EnvSettings):
    custom_templates_directory: str | None = Field(default=None, validation_alias="CUSTOM_TEMPLATES_DIRECTORY")
    subscription_page_template: str = Field(
        default="subscription/index.html", validation_alias="SUBSCRIPTION_PAGE_TEMPLATE"
    )
    home_page_template: str = Field(default="home/index.html", validation_alias="HOME_PAGE_TEMPLATE")


class TelegramEnvSettings(EnvSettings):
    do_not_log_bot: bool = Field(default=True, validation_alias="DO_NOT_LOG_TELEGRAM_BOT")


class LoggingSettings(EnvSettings):
    save_to_file: bool = Field(default=False, validation_alias="SAVE_LOGS_TO_FILE")
    file_path: str = Field(default="pasarguard.log", validation_alias="LOG_FILE_PATH")
    backup_count: int = Field(default=72, validation_alias="LOG_BACKUP_COUNT")
    rotation_enabled: bool = Field(default=False, validation_alias="LOG_ROTATION_ENABLED")
    rotation_interval: int = Field(default=1, validation_alias="LOG_ROTATION_INTERVAL")
    rotation_unit: str = Field(default="H", validation_alias="LOG_ROTATION_UNIT")
    max_bytes: int = Field(default=10485760, validation_alias="LOG_MAX_BYTES")
    level: str = Field(default="INFO", validation_alias="LOG_LEVEL")

    @field_validator("level")
    @classmethod
    def normalize_level(cls, value: str) -> str:
        value = value.upper()
        return value if value in ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG") else "INFO"


class AuthSettings(EnvSettings):
    sudo_username: str = Field(default="", validation_alias="SUDO_USERNAME")
    sudo_password: str = Field(default="", validation_alias="SUDO_PASSWORD")
    passkey_rp_id: str = Field(default="", validation_alias="PASSKEY_RP_ID")
    passkey_origin: str = Field(default="", validation_alias="PASSKEY_ORIGIN")
    sudoers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def build_sudoers(self) -> AuthSettings:
        if self.sudo_username and self.sudo_password and not self.sudoers:
            self.sudoers[self.sudo_username] = self.sudo_password
        return self


class ClientAuthSettings(EnvSettings):
    """Configuration for the optional end-user mobile account API."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        secrets_dir="/run/secrets" if Path("/run/secrets").is_dir() else None,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        # Mounted credentials take precedence over legacy environment/.env secrets.
        return init_settings, file_secret_settings, env_settings, dotenv_settings

    enabled: bool = Field(default=False, validation_alias="CLIENT_AUTH_ENABLED")
    email_login_enabled: bool = Field(default=False, validation_alias="CLIENT_AUTH_EMAIL_LOGIN_ENABLED")
    hmac_secret: str = Field(default="", validation_alias="CLIENT_AUTH_HMAC_SECRET")
    smtp_host: str = Field(default="", validation_alias="CLIENT_AUTH_SMTP_HOST")
    smtp_port: int = Field(default=587, ge=1, le=65535, validation_alias="CLIENT_AUTH_SMTP_PORT")
    smtp_username: str = Field(default="", validation_alias="CLIENT_AUTH_SMTP_USERNAME")
    smtp_password: str = Field(default="", validation_alias="CLIENT_AUTH_SMTP_PASSWORD")
    smtp_from: str = Field(default="planb@ravicom.ru", validation_alias="CLIENT_AUTH_SMTP_FROM")
    smtp_starttls: bool = Field(default=True, validation_alias="CLIENT_AUTH_SMTP_STARTTLS")
    yandex_client_id: str = Field(default="", validation_alias="CLIENT_AUTH_YANDEX_CLIENT_ID")
    yandex_client_secret: str = Field(default="", validation_alias="CLIENT_AUTH_YANDEX_CLIENT_SECRET")
    yandex_redirect_uri: str = Field(default="", validation_alias="CLIENT_AUTH_YANDEX_REDIRECT_URI")
    telegram_client_id: str = Field(default="", validation_alias="CLIENT_AUTH_TELEGRAM_CLIENT_ID")
    telegram_client_secret: str = Field(default="", validation_alias="CLIENT_AUTH_TELEGRAM_CLIENT_SECRET")
    telegram_redirect_uri: str = Field(default="", validation_alias="CLIENT_AUTH_TELEGRAM_REDIRECT_URI")
    app_callback_uri: str = Field(
        default="ru.ravicom.vpn://auth/callback", validation_alias="CLIENT_AUTH_APP_CALLBACK_URI"
    )
    web_client_enabled: bool = Field(default=False, validation_alias="CLIENT_AUTH_WEB_ENABLED")
    web_callback_uri: str = Field(
        default="https://planb.ravicom.ru/auth/callback/", validation_alias="CLIENT_AUTH_WEB_CALLBACK_URI"
    )
    bonus_subscription_url: SecretStr = Field(
        default=SecretStr(""), validation_alias="CLIENT_AUTH_BONUS_SUBSCRIPTION_URL"
    )
    bonus_sharing_enabled: bool = Field(default=False, validation_alias="CLIENT_AUTH_BONUS_SHARING_ENABLED")
    admin_username: str = Field(default="", validation_alias="CLIENT_AUTH_ADMIN_USERNAME")
    group_ids_raw: str = Field(default="", validation_alias="CLIENT_AUTH_GROUP_IDS")
    group_names_raw: str = Field(default="", validation_alias="CLIENT_AUTH_GROUP_NAMES")
    data_limit_bytes: int | None = Field(default=None, ge=1, validation_alias="CLIENT_AUTH_DATA_LIMIT_BYTES")
    expire_days: int | None = Field(default=None, ge=1, validation_alias="CLIENT_AUTH_EXPIRE_DAYS")
    data_limit_reset_strategy: str = Field(
        default="month", validation_alias="CLIENT_AUTH_DATA_LIMIT_RESET_STRATEGY"
    )
    email_code_ttl_seconds: int = Field(default=600, ge=60, le=1800, validation_alias="CLIENT_AUTH_EMAIL_CODE_TTL")
    email_code_min_interval_seconds: int = Field(
        default=60, ge=1, validation_alias="CLIENT_AUTH_EMAIL_CODE_MIN_INTERVAL"
    )
    email_code_daily_limit: int = Field(default=5, ge=1, validation_alias="CLIENT_AUTH_EMAIL_CODE_DAILY_LIMIT")
    session_ttl_days: int = Field(default=30, ge=1, le=365, validation_alias="CLIENT_AUTH_SESSION_TTL_DAYS")
    yandex_transaction_ttl_seconds: int = Field(
        default=600, ge=60, le=900, validation_alias="CLIENT_AUTH_YANDEX_TX_TTL"
    )
    yandex_ticket_ttl_seconds: int = Field(default=90, ge=30, le=300, validation_alias="CLIENT_AUTH_YANDEX_TICKET_TTL")

    @cached_property
    def group_ids(self) -> list[int]:
        values = [part.strip() for part in self.group_ids_raw.split(",") if part.strip()]
        return [int(value) for value in values]

    @cached_property
    def group_names(self) -> list[str]:
        return [part.strip() for part in self.group_names_raw.split(",") if part.strip()]

    @cached_property
    def email_ready(self) -> bool:
        return self.enabled and bool(
            self.hmac_secret and self.smtp_host and self.smtp_username and self.smtp_password and self.smtp_from
        )

    @cached_property
    def yandex_ready(self) -> bool:
        return self.enabled and bool(
            self.hmac_secret
            and self.yandex_client_id
            and self.yandex_client_secret
            and self.yandex_redirect_uri
            and self.app_callback_uri
        )

    @cached_property
    def telegram_ready(self) -> bool:
        try:
            redirect = urlparse(self.telegram_redirect_uri)
            return bool(
                self.enabled
                and self.hmac_secret
                and self.telegram_client_id
                and self.telegram_client_secret
                and redirect.scheme == "https"
                and redirect.hostname
                and redirect.path == "/api/client/auth/telegram/callback"
                and not redirect.username
                and not redirect.password
                and not redirect.query
                and not redirect.fragment
            )
        except ValueError:
            return False

    @cached_property
    def web_ready(self) -> bool:
        try:
            callback = urlparse(self.web_callback_uri)
            return bool(
                self.web_client_enabled
                and callback.scheme == "https"
                and callback.hostname == "planb.ravicom.ru"
                and callback.path == "/auth/callback/"
                and not callback.username
                and not callback.password
                and not callback.query
                and not callback.fragment
            )
        except ValueError:
            return False

    @cached_property
    def provisioning_ready(self) -> bool:
        # App-created accounts belong only to the approved Plan B group and quota.
        # Manual group1 users must never be provisioned by app registration.
        approved_policy = (
            not self.group_ids
            and self.group_names == ["planb_users"]
            and self.data_limit_bytes == 50 * 1024**3
            and self.expire_days == 30
            and self.data_limit_reset_strategy == "month"
        )
        return bool(
            self.admin_username
            and approved_policy
        )


class ClientBillingSettings(EnvSettings):
    """Paid checkout stays unavailable until a real provider adapter is configured."""

    enabled: bool = Field(default=False, validation_alias="CLIENT_BILLING_ENABLED")
    hysteria2_fallback_ready: bool = Field(
        default=False, validation_alias="CLIENT_BILLING_HYSTERIA2_READY"
    )
    provider: str = Field(default="", validation_alias="CLIENT_BILLING_PROVIDER")
    merchant_id: str = Field(default="", validation_alias="CLIENT_BILLING_MERCHANT_ID")
    api_secret: SecretStr = Field(default=SecretStr(""), validation_alias="CLIENT_BILLING_API_SECRET")
    webhook_secret: SecretStr = Field(default=SecretStr(""), validation_alias="CLIENT_BILLING_WEBHOOK_SECRET")
    public_base_url: str = Field(default="", validation_alias="CLIENT_BILLING_PUBLIC_BASE_URL")
    trusttunnel_agent_url: str = Field(default="", validation_alias="TRUSTTUNNEL_AGENT_URL")
    trusttunnel_agent_token: SecretStr = Field(
        default=SecretStr(""), validation_alias="TRUSTTUNNEL_AGENT_TOKEN"
    )

    @cached_property
    def provider_configured(self) -> bool:
        try:
            parsed = urlparse(self.public_base_url)
            return bool(
                self.provider.strip()
                and self.merchant_id.strip()
                and len(self.api_secret.get_secret_value()) >= 16
                and parsed.scheme == "https"
                and parsed.hostname
                and not parsed.username
                and not parsed.password
                and not parsed.query
                and not parsed.fragment
            )
        except ValueError:
            return False

    @cached_property
    def checkout_ready(self) -> bool:
        return self.enabled and self.provider_configured

    @cached_property
    def trusttunnel_ready(self) -> bool:
        try:
            parsed = urlparse(self.trusttunnel_agent_url)
            return bool(
                parsed.scheme == "https"
                and parsed.hostname
                and not parsed.username
                and not parsed.password
                and not parsed.query
                and not parsed.fragment
                and len(self.trusttunnel_agent_token.get_secret_value()) >= 32
            )
        except ValueError:
            return False


class UsageSettings(EnvSettings):
    user_usage_history_flush_interval: int = Field(
        default=60,
        ge=1,
        validation_alias="USER_USAGE_HISTORY_FLUSH_INTERVAL",
    )


class JobSettings(EnvSettings):
    core_health_check_interval: int = Field(default=10, validation_alias="JOB_CORE_HEALTH_CHECK_INTERVAL")
    record_node_usages_interval: int = Field(default=30, validation_alias="JOB_RECORD_NODE_USAGES_INTERVAL")
    record_user_usages_interval: int = Field(default=10, validation_alias="JOB_RECORD_USER_USAGES_INTERVAL")
    review_users_interval: int = Field(default=30, validation_alias="JOB_REVIEW_USERS_INTERVAL")
    review_admin_limits_interval: int = Field(default=10, validation_alias="JOB_REVIEW_ADMIN_LIMITS_INTERVAL")
    send_notifications_interval: int = Field(default=30, validation_alias="JOB_SEND_NOTIFICATIONS_INTERVAL")
    gather_nodes_stats_interval: int = Field(default=25, validation_alias="JOB_GATHER_NODES_STATS_INTERVAL")
    remove_old_inbounds_interval: int = Field(default=600, validation_alias="JOB_REMOVE_OLD_INBOUNDS_INTERVAL")
    remove_expired_users_interval: int = Field(default=3600, validation_alias="JOB_REMOVE_EXPIRED_USERS_INTERVAL")
    reset_user_data_usage_interval: int = Field(default=600, validation_alias="JOB_RESET_USER_DATA_USAGE_INTERVAL")
    reset_node_usage_interval: int = Field(default=60, validation_alias="JOB_RESET_NODE_USAGE_INTERVAL")
    check_node_limits_interval: int = Field(default=60, validation_alias="JOB_CHECK_NODE_LIMITS_INTERVAL")
    cleanup_subscription_updates_interval: int = Field(
        default=600, validation_alias="JOB_CLEANUP_SUBSCRIPTION_UPDATES_INTERVAL"
    )


database_settings = DatabaseSettings()
server_settings = ServerSettings()
dashboard_settings = DashboardSettings()
nats_settings = NatsSettings()
cors_settings = CorsSettings()
subscription_env_settings = SubscriptionEnvSettings()
jwt_settings = JwtSettings()
template_settings = TemplateSettings()
telegram_env_settings = TelegramEnvSettings()
logging_settings = LoggingSettings()
auth_settings = AuthSettings()
client_auth_settings = ClientAuthSettings()
client_billing_settings = ClientBillingSettings()
usage_settings = UsageSettings()
job_settings = JobSettings()

if runtime_settings.debug and dashboard_settings.vite_base_api == "/":
    scheme = "https" if server_settings.has_ssl else "http"
    dashboard_settings.vite_base_api = f"{scheme}://127.0.0.1:{server_settings.port}/"
