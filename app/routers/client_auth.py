"""End-user authentication and idempotent PasarGuard provisioning for the Plan B client."""

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import smtplib
import ssl
import unicodedata
from datetime import UTC, datetime as dt, timedelta
from email.message import EmailMessage
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request as URLRequest, build_opener

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa, utils
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db import (
    ClientAccount,
    ClientAppSetting,
    ClientAuthRateLimit,
    ClientEmailChallenge,
    ClientEntitlement,
    ClientIdentity,
    ClientOrder,
    ClientPlan,
    ClientSession,
    ClientTelegramTransaction,
    ClientTrustTunnelAccess,
    ClientYandexTransaction,
    get_db,
)
from app.db.base import begin_immediate_if_sqlite
from app.db.crud.admin import build_admin_details, get_admin
from app.db.crud.user import get_user, get_user_by_id
from app.db.models import (
    DataLimitResetStrategy,
    Group,
    ProxyInbound,
    User,
    inbounds_groups_association,
    users_groups_association,
)
from app.models.admin import AdminDetails
from app.models.user import UserCreate
from app.operation import OperatorType
from app.operation.user import UserOperation
from app.utils.logger import get_logger
from config import client_auth_settings as settings, client_billing_settings, cors_settings

from .authentication import require_permission

router = APIRouter(prefix="/api/client", tags=["Client account"])
logger = get_logger("client-auth")
user_operator = UserOperation(operator_type=OperatorType.API)
_EMAIL = re.compile(r"^[^\s@]{1,64}@[^\s@.]{1,253}(?:\.[^\s@.]{1,63})+$")
_PKCE_VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_PKCE_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43}$")


class EmailCodeRequest(BaseModel):
    email: str = Field(max_length=254)
    name: str | None = Field(default=None, max_length=160)
    client_type: Literal["android", "web"] = "android"

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().casefold()
        if not _EMAIL.fullmatch(value):
            raise ValueError("Enter a valid email address")
        return value

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = " ".join(value.split())
        return value or None


class EmailCodeVerify(EmailCodeRequest):
    code: str = Field(pattern=r"^[0-9]{8}$")


class YandexStartRequest(BaseModel):
    app_code_challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    client_type: Literal["android", "web"] = "android"


class TelegramStartRequest(BaseModel):
    app_code_challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    client_type: Literal["android", "web"] = "android"


class BonusSubscriptionUpdate(BaseModel):
    enabled: bool


class BonusSubscriptionAdminUpdate(BaseModel):
    url: str = Field(max_length=2048)
    sharing_enabled: bool


class ClientAccessAdminUpdate(BaseModel):
    web_enabled: bool
    email_enabled: bool
    yandex_enabled: bool
    telegram_enabled: bool
    registration_enabled: bool


class ClientSMTPAdminUpdate(BaseModel):
    host: str = Field(max_length=253)
    port: int = Field(ge=1, le=65535)
    username: str = Field(default="", max_length=254)
    password: str = Field(default="", max_length=512)
    sender: str = Field(max_length=254)
    starttls: bool

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", value):
            raise ValueError("Укажите имя SMTP-сервера без схемы и порта.")
        return value

    @field_validator("sender")
    @classmethod
    def validate_sender(cls, value: str) -> str:
        value = value.strip()
        if not _EMAIL.fullmatch(value):
            raise ValueError("Укажите корректный адрес отправителя.")
        return value


class ClientBillingSwitchUpdate(BaseModel):
    enabled: bool


class YandexTicketExchange(BaseModel):
    ticket: str = Field(min_length=32, max_length=128)
    code_verifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$")
    client_type: Literal["android", "web"] = "android"


def _now() -> dt:
    return dt.now(UTC)


def _aware(value: dt) -> dt:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _digest(label: str, value: str) -> str:
    return hmac.new(settings.hmac_secret.encode("utf-8"), f"{label}:{value}".encode(), hashlib.sha256).hexdigest()


def _require_secret() -> None:
    if not settings.enabled or len(settings.hmac_secret) < 32:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Вход в приложение пока не настроен.")


def _require_provisioning() -> None:
    try:
        ready = settings.provisioning_ready and bool(settings.group_ids or settings.group_names)
    except ValueError:
        ready = False
    if not ready:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Регистрация подписки временно недоступна.")


async def _resolve_group_ids(db: AsyncSession) -> list[int]:
    """Resolve configured numeric IDs and stable group names against current PasarGuard data."""
    _require_provisioning()
    configured_ids = settings.group_ids
    configured_names = settings.group_names
    predicate = []
    if configured_ids:
        predicate.append(Group.id.in_(configured_ids))
    if configured_names:
        predicate.append(Group.name.in_(configured_names))
    rows = (await db.execute(select(Group.id, Group.name, Group.is_disabled).where(or_(*predicate)))).all()
    found_ids = {row.id for row in rows if not row.is_disabled}
    found_names = {row.name for row in rows if not row.is_disabled}
    if not set(configured_ids).issubset(found_ids) or not set(configured_names).issubset(found_names):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Группа подписки отсутствует или отключена.")
    return sorted(found_ids)


async def _enforce_rate_limit(db: AsyncSession, bucket: str, limit: int, window_seconds: int) -> bool:
    now = _now()
    key_hash = _digest("rate-limit", bucket)
    await begin_immediate_if_sqlite(db)
    row = await db.get(ClientAuthRateLimit, key_hash, with_for_update=True)
    if row is None:
        db.add(ClientAuthRateLimit(key_hash=key_hash, window_started_at=now, request_count=1))
        try:
            await db.commit()
            return True
        except IntegrityError:
            await db.rollback()
            return False
    if now - _aware(row.window_started_at) >= timedelta(seconds=window_seconds):
        row.window_started_at = now
        row.request_count = 1
        await db.commit()
        return True
    if row.request_count >= limit:
        await db.rollback()
        return False
    row.request_count += 1
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return False
    return True


def _smtp_config_key() -> bytes:
    return hashlib.sha256((settings.hmac_secret + ":planb-smtp-settings-v1").encode()).digest()


def _encrypt_smtp_config(value: dict[str, object]) -> str:
    nonce = secrets.token_bytes(12)
    plaintext = json.dumps(value, separators=(",", ":")).encode("utf-8")
    encrypted = AESGCM(_smtp_config_key()).encrypt(nonce, plaintext, b"planb-smtp-v1")
    return base64.urlsafe_b64encode(nonce + encrypted).decode("ascii")


def _decrypt_smtp_config(value: str) -> dict[str, object]:
    packed = base64.urlsafe_b64decode(value.encode("ascii"))
    if len(packed) < 29:
        raise ValueError("Invalid encrypted Plan B SMTP settings")
    plaintext = AESGCM(_smtp_config_key()).decrypt(packed[:12], packed[12:], b"planb-smtp-v1")
    data = json.loads(plaintext)
    if not isinstance(data, dict):
        raise TypeError("Invalid encrypted Plan B SMTP settings")
    return data


async def _smtp_config(db: AsyncSession) -> dict[str, object]:
    config: dict[str, object] = {
        "host": settings.smtp_host,
        "port": settings.smtp_port,
        "username": settings.smtp_username,
        "password": settings.smtp_password,
        "sender": settings.smtp_from,
        "starttls": settings.smtp_starttls,
        "verified": False,
    }
    row = await db.get(ClientAppSetting, "client_smtp")
    if row is not None:
        try:
            saved = _decrypt_smtp_config(row.encrypted_value)
            if all(key in saved for key in ("host", "port", "username", "password", "sender", "starttls")):
                config = saved
        except Exception:
            logger.error("Plan B SMTP settings could not be decrypted")
            return {"host": "", "port": 587, "username": "", "password": "", "sender": "", "starttls": True}
    return config


def _smtp_config_ready(config: dict[str, object]) -> bool:
    host = config.get("host")
    sender = config.get("sender")
    username = config.get("username")
    password = config.get("password")
    port = config.get("port")
    starttls = config.get("starttls") is True
    return bool(
        settings.enabled
        and len(settings.hmac_secret) >= 32
        and isinstance(host, str)
        and re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host)
        and isinstance(sender, str)
        and _EMAIL.fullmatch(sender)
        and isinstance(port, int)
        and 1 <= port <= 65535
        and (starttls or port == 465)
        and (not username or (isinstance(username, str) and isinstance(password, str) and bool(password)))
    )


async def _smtp_ready(db: AsyncSession) -> bool:
    config = await _smtp_config(db)
    return _smtp_config_ready(config) and config.get("verified") is True


def _yandex_ready() -> bool:
    try:
        provider_redirect = urlparse(settings.yandex_redirect_uri)
        app_redirect = urlparse(settings.app_callback_uri)
        redirect_valid = (
            provider_redirect.scheme == "https"
            and bool(provider_redirect.hostname)
            and not provider_redirect.username
            and not provider_redirect.password
            and app_redirect.scheme == "ru.ravicom.vpn"
            and app_redirect.netloc == "auth"
            and app_redirect.path == "/callback"
            and not app_redirect.query
            and not app_redirect.fragment
        )
        return settings.yandex_ready and redirect_valid
    except ValueError:
        return False


def _access_key() -> bytes:
    return hashlib.sha256((settings.hmac_secret + ":planb-client-access-v1").encode()).digest()


def _encrypt_access_config(value: dict[str, bool]) -> str:
    nonce = secrets.token_bytes(12)
    plaintext = json.dumps(value, separators=(",", ":")).encode("utf-8")
    encrypted = AESGCM(_access_key()).encrypt(nonce, plaintext, b"planb-access-v1")
    return base64.urlsafe_b64encode(nonce + encrypted).decode("ascii")


def _decrypt_access_config(value: str) -> dict[str, bool]:
    packed = base64.urlsafe_b64decode(value.encode("ascii"))
    plaintext = AESGCM(_access_key()).decrypt(packed[:12], packed[12:], b"planb-access-v1")
    data = json.loads(plaintext)
    if not isinstance(data, dict):
        raise TypeError("Invalid encrypted Plan B access settings")
    return data


async def _access_config(db: AsyncSession) -> dict[str, bool]:
    defaults = {
        "web_enabled": settings.web_client_enabled,
        "email_enabled": settings.email_login_enabled,
        "yandex_enabled": _yandex_ready(),
        "telegram_enabled": settings.telegram_ready,
        "registration_enabled": settings.provisioning_ready,
    }
    row = await db.get(ClientAppSetting, "client_access")
    if row is not None:
        try:
            saved = _decrypt_access_config(row.encrypted_value)
            defaults.update({key: saved[key] for key in defaults if isinstance(saved.get(key), bool)})
        except Exception:
            logger.error("Plan B access settings could not be decrypted")
            defaults = {key: False for key in defaults}
    defaults["email_enabled"] = defaults["email_enabled"] and await _smtp_ready(db)
    defaults["yandex_enabled"] = defaults["yandex_enabled"] and _yandex_ready()
    defaults["telegram_enabled"] = defaults["telegram_enabled"] and settings.telegram_ready
    defaults["web_enabled"] = defaults["web_enabled"] and _web_ready()
    defaults["registration_enabled"] = (
        defaults["registration_enabled"]
        and settings.provisioning_ready
        and any(defaults[key] for key in ("email_enabled", "yandex_enabled", "telegram_enabled"))
    )
    return defaults


async def _email_enabled(db: AsyncSession) -> bool:
    return (await _access_config(db))["email_enabled"]


async def _yandex_enabled(db: AsyncSession) -> bool:
    return (await _access_config(db))["yandex_enabled"]


async def _telegram_enabled(db: AsyncSession) -> bool:
    return (await _access_config(db))["telegram_enabled"]


def _web_ready() -> bool:
    cors_is_restricted = "*" not in cors_settings.allowed_origins
    return (
        settings.web_ready
        and cors_is_restricted
        and "https://planb.ravicom.ru" in cors_settings.allowed_origins
    )


async def _web_enabled(db: AsyncSession) -> bool:
    return _web_ready() and (await _access_config(db))["web_enabled"]


async def _require_web_origin(origin: str | None, db: AsyncSession) -> None:
    if not await _web_enabled(db):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Веб-вход пока не включён.")
    _verify_web_origin(origin)


def _verify_web_origin(origin: str | None) -> None:
    if origin != "https://planb.ravicom.ru":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Веб-вход доступен только на официальном сайте Плана Б.")


def _client_callback_uri(client_type: str, provider: str, **params: str) -> str:
    query = urlencode({"provider": provider, **params})
    if client_type == "web":
        if not _web_ready():
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Веб-вход пока не включён.")
        return settings.web_callback_uri + "#" + query
    separator = "&" if "?" in settings.app_callback_uri else "?"
    return settings.app_callback_uri + separator + query


def _send_email_sync(address: str, code: str, smtp: dict[str, object], *, test_message: bool = False) -> None:
    message = EmailMessage()
    message["Subject"] = "Проверка почты План Б" if test_message else "Код входа в План Б"
    message["From"] = str(smtp["sender"])
    message["To"] = address
    if test_message:
        message.set_content("Тестовое письмо отправлено из настроек План Б. Этот адрес будет использоваться для кодов подтверждения.")
    else:
        message.set_content(
            f"Код подтверждения: {code}\n\nОн действует {settings.email_code_ttl_seconds // 60} минут. "
            "Если вы не запрашивали код, просто проигнорируйте это письмо."
        )
    context = ssl.create_default_context()
    if smtp["port"] == 465:
        with smtplib.SMTP_SSL(str(smtp["host"]), int(smtp["port"]), timeout=12, context=context) as client:
            if smtp["username"]:
                client.login(str(smtp["username"]), str(smtp["password"]))
            client.send_message(message)
        return
    with smtplib.SMTP(str(smtp["host"]), int(smtp["port"]), timeout=12) as client:
        client.ehlo()
        if smtp["starttls"] is True:
            client.starttls(context=context)
            client.ehlo()
        if smtp["username"]:
            client.login(str(smtp["username"]), str(smtp["password"]))
        client.send_message(message)


@router.get("/auth/options")
async def auth_options(db: AsyncSession = Depends(get_db)):
    access = await _access_config(db)
    email_enabled = access["email_enabled"]
    yandex_enabled = access["yandex_enabled"]
    telegram_enabled = access["telegram_enabled"]
    registration_enabled = access["registration_enabled"]
    if registration_enabled:
        try:
            await _resolve_group_ids(db)
        except (HTTPException, ValueError):
            registration_enabled = False
    methods_enabled = email_enabled or yandex_enabled or telegram_enabled
    return {
        "email_enabled": email_enabled,
        "yandex_enabled": yandex_enabled,
        "telegram_enabled": telegram_enabled,
        "registration_enabled": registration_enabled,
        "web_enabled": access["web_enabled"] and methods_enabled,
        "subscription_policy": ({
            "group": "planb_users",
            "data_limit_bytes": settings.data_limit_bytes,
            "expire_days": settings.expire_days,
            "reset_strategy": settings.data_limit_reset_strategy,
        } if registration_enabled else None),
    }


@router.post("/auth/email/request", status_code=status.HTTP_202_ACCEPTED)
async def request_email_code(
    payload: EmailCodeRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    planb_session: str | None = Cookie(default=None),
):
    _require_secret()
    smtp_config = await _smtp_config(db)
    if not (await _access_config(db))["email_enabled"]:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Вход по почте временно недоступен.")
    if payload.client_type == "web":
        await _require_web_origin(request.headers.get("origin"), db)
    current_account = None
    effective_authorization = authorization or (f"Bearer {planb_session}" if planb_session else None)
    if effective_authorization:
        current_account, _ = await _authenticated_account(db, effective_authorization)
        if current_account.email and current_account.email != payload.email:
            raise HTTPException(status.HTTP_409_CONFLICT, "В аккаунте уже указан другой адрес почты.")
        existing_email_identity = (await db.execute(select(ClientIdentity).where(
            ClientIdentity.provider == "email", ClientIdentity.subject == payload.email
        ))).scalar_one_or_none()
        if existing_email_identity and existing_email_identity.account_id != current_account.id:
            raise HTTPException(status.HTTP_409_CONFLICT, "Эта почта уже привязана к другому профилю.")
    link_account_id = current_account.id if current_account else None
    client_ip = request.client.host if request.client is not None else "unknown"
    if not await _enforce_rate_limit(db, "email-request:" + client_ip, 10, 3600):
        return {"message": "Если адрес указан верно, письмо с кодом скоро придёт."}

    now = _now()
    await begin_immediate_if_sqlite(db)
    challenge = await db.get(ClientEmailChallenge, payload.email, with_for_update=True)
    if challenge is not None:
        started = _aware(challenge.daily_window_started_at)
        if now - _aware(challenge.requested_at) < timedelta(seconds=settings.email_code_min_interval_seconds):
            await db.rollback()
            return {"message": "Если адрес указан верно, письмо с кодом скоро придёт."}
        if now - started >= timedelta(hours=24):
            challenge.daily_window_started_at = now
            challenge.daily_request_count = 0
        if challenge.daily_request_count >= settings.email_code_daily_limit:
            await db.rollback()
            return {"message": "Если адрес указан верно, письмо с кодом скоро придёт."}

    code = f"{secrets.randbelow(100_000_000):08d}"
    if challenge is None:
        challenge = ClientEmailChallenge(
            email=payload.email,
            code_hash=_digest("email-code", payload.email + ":" + code),
            expires_at=now + timedelta(seconds=settings.email_code_ttl_seconds),
            requested_at=now,
            daily_window_started_at=now,
            display_name=payload.name,
            link_account_id=link_account_id,
        )
        db.add(challenge)
    else:
        challenge.code_hash = _digest("email-code", payload.email + ":" + code)
        challenge.expires_at = now + timedelta(seconds=settings.email_code_ttl_seconds)
        challenge.requested_at = now
        challenge.display_name = payload.name
        challenge.link_account_id = link_account_id
        challenge.attempts = 0
        challenge.daily_request_count += 1
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {"message": "Если адрес указан верно, письмо с кодом скоро придёт."}

    try:
        await asyncio.to_thread(_send_email_sync, payload.email, code, smtp_config)
    except Exception as error:
        logger.warning("Client email delivery failed (%s)", type(error).__name__)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось отправить письмо. Попробуйте позже.") from None
    return {"message": "Если адрес указан верно, письмо с кодом скоро придёт."}


def _slug(name: str, account_id: str) -> str:
    transliteration = str.maketrans({
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
        "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
        "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
        "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    })
    folded = unicodedata.normalize("NFKD", name.casefold().translate(transliteration))
    ascii_name = folded.encode("ascii", "ignore").decode("ascii")
    base = re.sub(r"[^a-z0-9]+", "_", ascii_name).strip("_")[:22] or "user"
    return f"{base}_{account_id.replace('-', '')[:8]}"


async def _provision_user(
    db: AsyncSession, account: ClientAccount, *, initial_expire: dt | None = None
) -> User:
    if account.pasarguard_user_id is not None:
        user = await get_user_by_id(db, account.pasarguard_user_id)
        if user is not None:
            return user
        raise HTTPException(status.HTTP_409_CONFLICT, "VPN-аккаунт требует проверки поддержки.")

    _require_provisioning()
    username = _slug(account.display_name, account.id)
    email_line = f"Email: {account.email}\n" if account.email else ""
    note = f"{email_line}Plan B account: {account.id}\nName: {account.display_name}"[:500]
    user = await get_user(db, username, load_admin=False, load_groups=False, load_usage_logs=False)
    if user is not None:
        if f"Plan B account: {account.id}" not in (user.note or ""):
            raise HTTPException(status.HTTP_409_CONFLICT, "Не удалось безопасно сопоставить VPN-аккаунт.")
    else:
        admin = await get_admin(db, settings.admin_username, load_users=False, load_usage_logs=False, load_role=True)
        if admin is None:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Регистрация подписки временно недоступна.")
        admin_details: AdminDetails = build_admin_details(admin)
        if not admin_details.is_owner:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Регистрация подписки временно недоступна.")
        user_input = UserCreate(
            username=username,
            note=note,
            group_ids=await _resolve_group_ids(db),
            data_limit=settings.data_limit_bytes,
            data_limit_reset_strategy=DataLimitResetStrategy(settings.data_limit_reset_strategy),
            expire=initial_expire if initial_expire is not None else _now() + timedelta(days=settings.expire_days or 0),
        )
        try:
            created = await user_operator.create_user(db, user_input, admin_details, skip_role_limits=True)
        except HTTPException:
            raise
        except Exception as error:
            logger.error("Client VPN provisioning failed (%s)", type(error).__name__)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось создать подписку. Попробуйте позже.") from None
        user_id = created.id
        account.pasarguard_user_id = user_id
        account.state = "active"
        await db.commit()
        user = await get_user_by_id(db, user_id)
        if user is None:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Подписка создана, но пока недоступна.")
        return user

    account.pasarguard_user_id = user.id
    account.state = "active"
    await db.commit()
    return user


async def _provision_free_access_when_billing_disabled(db: AsyncSession, account: ClientAccount) -> None:
    """Preserve the original free signup flow while the paid-mode switch is off."""
    from app.billing.feature_flag import is_billing_enabled

    if not await is_billing_enabled(db):
        await _provision_user(db, account)


def _note_email(note: str | None) -> str | None:
    if not note:
        return None
    for line in note.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip().casefold() == "email":
            candidate = value.strip().casefold()
            return candidate if _EMAIL.fullmatch(candidate) else None
    return None


async def _reject_unlinked_legacy_email(db: AsyncSession, email: str) -> None:
    # This is a duplicate-prevention guard only. A note match must never link identities.
    stmt = select(User.note).where(func.lower(User.note).contains(email, autoescape=True)).limit(3)
    notes = list((await db.execute(stmt)).scalars().all())
    if any(_note_email(note) == email for note in notes):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Для этого адреса уже найден VPN-аккаунт. Нужна ручная проверка перед привязкой.",
        )


def _safe_provider_avatar(provider: str, value: str | None) -> str | None:
    if not value:
        return None
    if provider == "yandex" and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        return f"https://avatars.yandex.net/get-yapic/{value}/islands-200"
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    trusted_telegram_host = host in {"t.me", "telegram.org", "cdn.telegram.org"} or host.endswith(".telesco.pe")
    trusted_host = host == "avatars.yandex.net" if provider == "yandex" else trusted_telegram_host
    if parsed.scheme == "https" and trusted_host and not parsed.username and not parsed.password:
        return value[:500]
    return None


def _apply_provider_profile(account: ClientAccount, profile: dict) -> None:
    name = profile.get("name")
    if isinstance(name, str) and name.strip():
        account.display_name = " ".join(name.split())[:160]
    email = profile.get("email")
    if isinstance(email, str) and _EMAIL.fullmatch(email):
        account.email = email
    phone = profile.get("phone")
    if isinstance(phone, str) and re.fullmatch(r"\+?[0-9 ()-]{5,32}", phone.strip()):
        account.phone = phone.strip()[:40]
    avatar = _safe_provider_avatar(str(profile.get("provider", "")), profile.get("avatar"))
    if avatar:
        account.avatar_url = avatar


async def _resolve_account(db: AsyncSession, email: str | None, name: str | None, provider: str, subject: str, profile: dict | None = None) -> ClientAccount:
    await begin_immediate_if_sqlite(db)
    identity_stmt = select(ClientIdentity).where(ClientIdentity.provider == provider, ClientIdentity.subject == subject)
    identity = (await db.execute(identity_stmt.with_for_update())).scalar_one_or_none()
    account = await db.get(ClientAccount, identity.account_id) if identity else None
    if identity is not None and account is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Связь аккаунта требует проверки поддержки.")

    if account is None and email:
        account_stmt = select(ClientAccount).where(ClientAccount.email == email).with_for_update()
        existing_email_account = (await db.execute(account_stmt)).scalar_one_or_none()
        if existing_email_account is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Этот адрес уже связан с аккаунтом. Войдите прежним способом и привяжите новый способ входа.",
            )
        await _reject_unlinked_legacy_email(db, email)

    if account is None:
        if not (await _access_config(db))["registration_enabled"]:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Регистрация новых профилей временно выключена.")
        if not name:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Провайдер не передал имя аккаунта.")
        account = ClientAccount(email=email, display_name=name)
        db.add(account)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            identity = (await db.execute(identity_stmt)).scalar_one_or_none()
            account = await db.get(ClientAccount, identity.account_id) if identity else None
            if account is None and email:
                existing_email_account = (
                    await db.execute(select(ClientAccount).where(ClientAccount.email == email))
                ).scalar_one_or_none()
                if existing_email_account is not None:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        "Этот адрес уже связан с аккаунтом. Войдите прежним способом и привяжите новый способ входа.",
                    ) from None
            if account is None:
                raise HTTPException(status.HTTP_409_CONFLICT, "Аккаунт уже создаётся. Повторите вход.") from None

    if identity is None:
        db.add(ClientIdentity(account_id=account.id, provider=provider, subject=subject))
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            identity = (await db.execute(identity_stmt)).scalar_one_or_none()
            account = await db.get(ClientAccount, identity.account_id) if identity else None
            if account is None:
                raise HTTPException(status.HTTP_409_CONFLICT, "Аккаунт уже создаётся. Повторите вход.") from None

    if profile:
        normalized_profile = {**profile, "provider": provider}
        candidate_email = normalized_profile.get("email")
        if candidate_email and candidate_email != account.email:
            owner = (await db.execute(select(ClientAccount.id).where(ClientAccount.email == candidate_email))).scalar_one_or_none()
            if owner is not None and owner != account.id:
                normalized_profile["email"] = None
        _apply_provider_profile(account, normalized_profile)
    if account.state != "active":
        account.state = "active"
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        identity_stmt = select(ClientIdentity).where(ClientIdentity.provider == provider, ClientIdentity.subject == subject)
        identity = (await db.execute(identity_stmt)).scalar_one_or_none()
        if identity is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Аккаунт уже создаётся. Повторите вход.") from None
        account = await db.get(ClientAccount, identity.account_id)
    return account


async def _link_identity(
    db: AsyncSession,
    *,
    account_id: str | None,
    provider: str,
    subject: str,
    email: str | None = None,
) -> ClientAccount:
    if not account_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Связь аккаунта истекла. Начните привязку ещё раз.")
    await begin_immediate_if_sqlite(db)
    account = await db.get(ClientAccount, account_id, with_for_update=True)
    if account is None or account.state != "active":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Сессия аккаунта истекла. Войдите снова.")

    identity_stmt = select(ClientIdentity).where(
        ClientIdentity.provider == provider,
        ClientIdentity.subject == subject,
    )
    identity = (await db.execute(identity_stmt)).scalar_one_or_none()
    if identity is not None and identity.account_id != account.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "Этот способ входа уже привязан к другому аккаунту.")

    if email:
        other_account = (await db.execute(select(ClientAccount).where(ClientAccount.email == email))).scalar_one_or_none()
        if other_account is not None and other_account.id != account.id:
            raise HTTPException(status.HTTP_409_CONFLICT, "Этот Яндекс уже относится к другому аккаунту. Автоматическое объединение запрещено.")
        if account.email and account.email != email:
            raise HTTPException(status.HTTP_409_CONFLICT, "В аккаунте уже подтверждён другой адрес почты.")
        account.email = email
        if account.pasarguard_user_id is not None:
            user = await get_user_by_id(db, account.pasarguard_user_id)
            if user is not None:
                user.note = f"Email: {email}\nPlan B account: {account.id}\nName: {account.display_name}"[:500]

    if identity is None:
        db.add(ClientIdentity(account_id=account.id, provider=provider, subject=subject))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Этот способ входа уже привязывается к аккаунту.") from None
    return account


async def _create_session(db: AsyncSession, account: ClientAccount) -> str:
    token = secrets.token_urlsafe(32)
    db.add(ClientSession(
        token_hash=_sha256_hex(token),
        account_id=account.id,
        expires_at=_now() + timedelta(days=settings.session_ttl_days),
    ))
    await db.commit()
    return token


@router.post("/auth/email/verify")
async def verify_email_code(
    payload: EmailCodeVerify,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    planb_session: str | None = Cookie(default=None),
):
    _require_secret()
    if not await _email_enabled(db):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Вход по почте отключён.")
    if payload.client_type == "web":
        await _require_web_origin(request.headers.get("origin"), db)
    client_ip = request.client.host if request.client is not None else "unknown"
    if not await _enforce_rate_limit(db, "email-verify:" + client_ip, 30, 3600):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Слишком много попыток. Попробуйте позже.")
    now = _now()
    await begin_immediate_if_sqlite(db)
    challenge = await db.get(ClientEmailChallenge, payload.email, with_for_update=True)
    if challenge is None or _aware(challenge.expires_at) <= now or challenge.attempts >= 5:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Код истёк или неверен. Запросите новый.")
    expected = _digest("email-code", payload.email + ":" + payload.code)
    if not hmac.compare_digest(challenge.code_hash, expected):
        challenge.attempts += 1
        await db.commit()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Код истёк или неверен. Запросите новый.")

    name = payload.name or challenge.display_name
    try:
        if challenge.link_account_id:
            effective_authorization = authorization or (f"Bearer {planb_session}" if planb_session else None)
            current_account, _ = await _authenticated_account(db, effective_authorization)
            if current_account.id != challenge.link_account_id:
                raise HTTPException(status.HTTP_409_CONFLICT, "Запрос привязки создан другой сессией. Запросите новый код.")
            account = await _link_identity(
                db, account_id=challenge.link_account_id, provider="email", subject=payload.email, email=payload.email
            )
        else:
            account = await _resolve_account(db, payload.email, name, "email", payload.email)
        challenge.attempts = 5
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    await _provision_free_access_when_billing_disabled(db, account)
    access_token = await _create_session(db, account)
    if payload.client_type == "web":
        response.set_cookie(
            "planb_session", access_token, max_age=settings.session_ttl_days * 86400,
            httponly=True, secure=True, samesite="strict", path="/api/client",
        )
        return {"authenticated": True}
    return {"access_token": access_token, "token_type": "bearer"}


def _encrypt_verifier(verifier: str) -> str:
    key = hashlib.sha256((settings.hmac_secret + ":yandex-verifier").encode()).digest()
    nonce = secrets.token_bytes(12)
    encrypted = AESGCM(key).encrypt(nonce, verifier.encode(), b"client-yandex-pkce")
    return _b64url(nonce + encrypted)


def _decrypt_verifier(value: str) -> str:
    key = hashlib.sha256((settings.hmac_secret + ":yandex-verifier").encode()).digest()
    payload = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    return AESGCM(key).decrypt(payload[:12], payload[12:], b"client-yandex-pkce").decode()


@router.post("/auth/yandex/start")
async def yandex_start(
    payload: YandexStartRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    planb_session: str | None = Cookie(default=None),
):
    _require_secret()
    if payload.client_type == "web":
        await _require_web_origin(request.headers.get("origin"), db)
    if not await _yandex_enabled(db):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Вход через Яндекс пока не настроен.")
    client_ip = request.client.host if request.client is not None else "unknown"
    if not await _enforce_rate_limit(db, "yandex-start:" + client_ip, 20, 3600):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Слишком много попыток входа. Попробуйте позже.")
    state = secrets.token_urlsafe(32)
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    now = _now()
    effective_authorization = authorization or (f"Bearer {planb_session}" if planb_session else None)
    if effective_authorization:
        await _authenticated_account(db, effective_authorization)
        raise HTTPException(status.HTTP_409_CONFLICT, "Войдите выбранным при регистрации способом.")
    db.add(ClientYandexTransaction(
        state_hash=_sha256_hex(state),
        yandex_verifier_ciphertext=_encrypt_verifier(verifier),
        app_code_challenge=payload.app_code_challenge,
        expires_at=now + timedelta(seconds=settings.yandex_transaction_ttl_seconds),
        account_id=None,
        purpose="login",
        client_type=payload.client_type,
    ))
    await db.commit()
    query = urlencode({
        "response_type": "code",
        "client_id": settings.yandex_client_id,
        "redirect_uri": settings.yandex_redirect_uri,
        "scope": "login:info login:email",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "force_confirm": "yes",
    })
    return {"authorization_url": "https://oauth.yandex.ru/authorize?" + query}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _yandex_https_json(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None) -> dict:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in {"oauth.yandex.ru", "login.yandex.ru"}:
        raise ValueError("Unexpected Yandex endpoint")
    request = URLRequest(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    opener = build_opener(_NoRedirect())
    with opener.open(request, timeout=12) as response:
        if response.status != 200:
            raise ValueError("Yandex request failed")
        return json.loads(response.read())


async def _yandex_profile(code: str, verifier: str) -> dict:
    token_data = urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "client_id": settings.yandex_client_id,
        "client_secret": settings.yandex_client_secret,
        "redirect_uri": settings.yandex_redirect_uri,
        "code_verifier": verifier,
    }).encode()
    token_response = await asyncio.to_thread(
        _yandex_https_json,
        "https://oauth.yandex.ru/token",
        data=token_data,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    token = token_response.get("access_token")
    if not isinstance(token, str) or not token:
        raise ValueError("Yandex did not return an access token")
    profile = await asyncio.to_thread(
        _yandex_https_json,
        "https://login.yandex.ru/info?format=json",
        headers={"Authorization": f"OAuth {token}", "Accept": "application/json"},
    )
    email_value = profile.get("default_email")
    email = str(email_value).strip().casefold() if email_value else None
    if email and not _EMAIL.fullmatch(email):
        email = None
    provider_emails = profile.get("emails")
    if email and isinstance(provider_emails, list) and provider_emails:
        normalized_emails = {str(value).strip().casefold() for value in provider_emails}
        if email not in normalized_emails:
            email = None
    subject = str(profile.get("psuid") or profile.get("id") or "").strip()
    if not subject:
        raise ValueError("Yandex did not return a stable account identifier")
    name = str(profile.get("real_name") or "").strip() or " ".join(
        str(profile.get(field, "")).strip() for field in ("first_name", "last_name")
    ).strip()
    phone_data = profile.get("default_phone")
    phone = phone_data.get("number") if isinstance(phone_data, dict) else None
    avatar_id = profile.get("default_avatar_id")
    return {
        "subject": subject, "email": email, "name": name or "Пользователь Яндекса",
        "phone": phone, "avatar": str(avatar_id) if avatar_id else None,
    }


@router.get("/auth/yandex/callback")
async def yandex_callback(
    state: str = Query(min_length=16, max_length=128),
    code: str | None = Query(default=None, max_length=2048),
    error: str | None = Query(default=None, max_length=80),
    db: AsyncSession = Depends(get_db),
):
    _require_secret()
    if not await _yandex_enabled(db):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Вход через Яндекс пока не настроен.")
    await begin_immediate_if_sqlite(db)
    state_hash = _sha256_hex(state)
    tx = await db.get(ClientYandexTransaction, state_hash, with_for_update=True)
    if tx is None or _aware(tx.expires_at) <= _now() or tx.ticket_hash is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Сессия входа истекла. Начните вход заново.")
    if tx.client_type == "web" and not await _web_enabled(db):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Веб-вход отключён.")
    if tx.purpose == "link":
        tx.expires_at = _now()
        await db.commit()
        return RedirectResponse(_client_callback_uri(tx.client_type, "yandex", error="account_conflict"), status_code=302)
    verifier = _decrypt_verifier(tx.yandex_verifier_ciphertext)
    tx.expires_at = _now()
    await db.commit()
    if error or not code:
        return RedirectResponse(_client_callback_uri(tx.client_type, "yandex", error="cancelled"), status_code=302)

    try:
        profile = await _yandex_profile(code, verifier)
    except Exception as failure:
        logger.warning("Yandex authentication failed (%s)", type(failure).__name__)
        return RedirectResponse(_client_callback_uri(tx.client_type, "yandex", error="auth_failed"), status_code=302)

    try:
        if tx.purpose == "link":
            account = await _link_identity(
                db,
                account_id=tx.account_id,
                provider="yandex",
                subject=profile["subject"],
                email=profile["email"],
            )
            _apply_provider_profile(account, {**profile, "provider": "yandex"})
            await db.commit()
            tx = await db.get(ClientYandexTransaction, state_hash)
            if tx is None:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Сессия входа истекла.")
            tx.consumed_at = _now()
            tx.account_id = account.id
            await db.commit()
            return RedirectResponse(
                _client_callback_uri(tx.client_type, "yandex", linked="1"),
                status_code=302,
            )
        account = await _resolve_account(db, profile["email"], profile["name"], "yandex", profile["subject"], profile)
    except HTTPException as failure:
        error_code = "registration_unavailable" if failure.status_code == 503 else "account_review"
        return RedirectResponse(_client_callback_uri(tx.client_type, "yandex", error=error_code), status_code=302)

    ticket = secrets.token_urlsafe(32)
    tx = await db.get(ClientYandexTransaction, state_hash)
    if tx is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Сессия входа истекла. Начните вход заново.")
    tx.ticket_hash = _sha256_hex(ticket)
    tx.ticket_expires_at = _now() + timedelta(seconds=settings.yandex_ticket_ttl_seconds)
    tx.account_id = account.id
    await db.commit()
    return RedirectResponse(_client_callback_uri(tx.client_type, "yandex", ticket=ticket), status_code=302)


@router.post("/auth/yandex/exchange")
async def yandex_exchange(
    payload: YandexTicketExchange,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    _require_secret()
    expected_challenge = _b64url(hashlib.sha256(payload.code_verifier.encode()).digest())
    await begin_immediate_if_sqlite(db)
    ticket_hash = _sha256_hex(payload.ticket)
    tx_stmt = select(ClientYandexTransaction).where(ClientYandexTransaction.ticket_hash == ticket_hash).with_for_update()
    tx = (await db.execute(tx_stmt)).scalar_one_or_none()
    if (
        tx is None
        or tx.consumed_at is not None
        or tx.ticket_expires_at is None
        or _aware(tx.ticket_expires_at) <= _now()
        or not hmac.compare_digest(tx.app_code_challenge, expected_challenge)
        or tx.client_type != payload.client_type
        or tx.account_id is None
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Ссылка входа недействительна или уже использована.")
    if tx.client_type == "web":
        await _require_web_origin(request.headers.get("origin"), db)
    account = await db.get(ClientAccount, tx.account_id)
    if account is None or account.state != "active":
        raise HTTPException(status.HTTP_409_CONFLICT, "Аккаунт пока не готов.")
    await _provision_free_access_when_billing_disabled(db, account)
    token = secrets.token_urlsafe(32)
    tx.consumed_at = _now()
    tx.ticket_hash = None
    db.add(ClientSession(
        token_hash=_sha256_hex(token),
        account_id=account.id,
        expires_at=_now() + timedelta(days=settings.session_ttl_days),
    ))
    await db.commit()
    if tx.client_type == "web":
        response.set_cookie(
            "planb_session", token, max_age=settings.session_ttl_days * 86400,
            httponly=True, secure=True, samesite="strict", path="/api/client",
        )
        return {"authenticated": True}
    return {"access_token": token, "token_type": "bearer"}


def _encrypt_telegram_verifier(verifier: str) -> str:
    key = hashlib.sha256((settings.hmac_secret + ":telegram-verifier").encode()).digest()
    nonce = secrets.token_bytes(12)
    encrypted = AESGCM(key).encrypt(nonce, verifier.encode(), b"client-telegram-pkce")
    return _b64url(nonce + encrypted)


def _decrypt_telegram_verifier(value: str) -> str:
    key = hashlib.sha256((settings.hmac_secret + ":telegram-verifier").encode()).digest()
    payload = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    return AESGCM(key).decrypt(payload[:12], payload[12:], b"client-telegram-pkce").decode()


def _telegram_https_json(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None) -> dict:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != "oauth.telegram.org":
        raise ValueError("Unexpected Telegram endpoint")
    request = URLRequest(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    try:
        response_context = build_opener(_NoRedirect()).open(request, timeout=12)
    except HTTPError as error:
        # Log only the HTTP status and an allowlisted OAuth error code, never the body.
        provider_code = ""
        try:
            payload = json.loads(error.read(4096))
            candidate = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(candidate, str) and candidate in {
                "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client",
                "unsupported_grant_type", "invalid_scope", "server_error", "temporarily_unavailable",
            }:
                provider_code = f" ({candidate})"
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        raise ValueError(f"Telegram request failed with HTTP {error.code}{provider_code}") from None
    with response_context as response:
        if response.status != 200:
            raise ValueError(f"Telegram request failed with HTTP {response.status}")
        try:
            payload = json.loads(response.read())
        except (ValueError, json.JSONDecodeError):
            raise ValueError("Telegram returned an invalid JSON response") from None
        if not isinstance(payload, dict):
            raise TypeError("Telegram returned an invalid JSON response")
        return payload


def _verify_telegram_id_token(token: str, expected_nonce_hash: str) -> dict:
    try:
        encoded_header, encoded_claims, encoded_signature = token.split(".")
        header = json.loads(base64.urlsafe_b64decode(encoded_header + "=" * (-len(encoded_header) % 4)))
        claims = json.loads(base64.urlsafe_b64decode(encoded_claims + "=" * (-len(encoded_claims) % 4)))
        signature = base64.urlsafe_b64decode(encoded_signature + "=" * (-len(encoded_signature) % 4))
    except (ValueError, binascii.Error, json.JSONDecodeError) as error:
        raise ValueError("Telegram returned an invalid ID token") from error
    algorithm = header.get("alg")
    if algorithm not in {"RS256", "ES256", "ES256K", "EdDSA"} or not isinstance(header.get("kid"), str):
        raise ValueError("Telegram ID token uses an unsupported signing key")
    jwks = _telegram_https_json("https://oauth.telegram.org/.well-known/jwks.json")
    key = next((item for item in jwks.get("keys", []) if item.get("kid") == header["kid"]), None)
    if key is None:
        raise ValueError("Telegram signing key was not found")
    if key.get("alg") not in (None, algorithm) or key.get("use") not in (None, "sig"):
        raise ValueError("Telegram signing key does not match the token algorithm")
    signing_input = f"{encoded_header}.{encoded_claims}".encode("ascii")
    def decode(value: str) -> bytes:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

    if algorithm == "RS256" and key.get("kty") == "RSA":
        modulus = int.from_bytes(decode(key["n"]), "big")
        exponent = int.from_bytes(decode(key["e"]), "big")
        public_key = rsa.RSAPublicNumbers(exponent, modulus).public_key()
        public_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    elif algorithm in {"ES256", "ES256K"} and key.get("kty") == "EC":
        expected_curve = "P-256" if algorithm == "ES256" else "secp256k1"
        curve = ec.SECP256R1() if algorithm == "ES256" else ec.SECP256K1()
        if key.get("crv") != expected_curve or len(signature) != 64:
            raise ValueError("Telegram EC signing key is invalid")
        public_key = ec.EllipticCurvePublicNumbers(
            int.from_bytes(decode(key["x"]), "big"),
            int.from_bytes(decode(key["y"]), "big"),
            curve,
        ).public_key()
        der_signature = utils.encode_dss_signature(
            int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
        )
        public_key.verify(der_signature, signing_input, ec.ECDSA(hashes.SHA256()))
    elif algorithm == "EdDSA" and key.get("kty") == "OKP" and key.get("crv") == "Ed25519":
        public_key = ed25519.Ed25519PublicKey.from_public_bytes(decode(key["x"]))
        public_key.verify(signature, signing_input)
    else:
        raise ValueError("Telegram signing key does not match the token algorithm")

    now = int(_now().timestamp())
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if claims.get("iss") != "https://oauth.telegram.org":
        raise ValueError("Telegram ID token has an unexpected issuer")
    if str(settings.telegram_client_id) not in {str(value) for value in audiences}:
        raise ValueError("Telegram ID token has an unexpected audience")
    if isinstance(claims.get("exp"), bool) or not isinstance(claims.get("exp"), (int, float)) or claims["exp"] <= now:
        raise ValueError("Telegram ID token has expired")
    if isinstance(claims.get("iat"), bool) or not isinstance(claims.get("iat"), (int, float)) or claims["iat"] > now + 60:
        raise ValueError("Telegram ID token has an invalid issue time")
    nonce = claims.get("nonce")
    if not isinstance(nonce, str) or not hmac.compare_digest(_sha256_hex(nonce), expected_nonce_hash):
        raise ValueError("Telegram ID token nonce does not match")
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or len(subject) > 254:
        raise ValueError("Telegram ID token has no stable subject")
    display_name = " ".join(str(claims.get("name") or claims.get("preferred_username") or "").split())
    if not display_name:
        display_name = "Пользователь Telegram"
    phone = claims.get("phone_number") if claims.get("phone_number_verified") is True else None
    return {"subject": subject, "name": display_name[:160], "phone": phone, "avatar": claims.get("picture")}


def _exchange_telegram_code(code: str, verifier: str) -> str:
    credentials = base64.b64encode(f"{settings.telegram_client_id}:{settings.telegram_client_secret}".encode()).decode("ascii")
    body = urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.telegram_redirect_uri,
        "client_id": settings.telegram_client_id,
        "code_verifier": verifier,
    }).encode()
    result = _telegram_https_json(
        "https://oauth.telegram.org/token",
        data=body,
        headers={"Authorization": "Basic " + credentials, "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    token = result.get("id_token")
    if not isinstance(token, str) or not token:
        provider_error = result.get("error")
        if provider_error not in {
            "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client",
            "unsupported_grant_type", "invalid_scope", "server_error", "temporarily_unavailable",
        }:
            provider_error = "unknown"
        field_names = sorted(
            key for key in result
            if isinstance(key, str) and re.fullmatch(r"[a-z_]{1,32}", key)
        )
        raise ValueError(
            f"Telegram response missing ID token; fields={','.join(field_names)}; oauth_error={provider_error}"
        )
    return token


@router.post("/auth/telegram/start")
async def telegram_start(
    payload: TelegramStartRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    planb_session: str | None = Cookie(default=None),
):
    _require_secret()
    if payload.client_type == "web":
        await _require_web_origin(request.headers.get("origin"), db)
    if not await _telegram_enabled(db):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Вход через Telegram пока не настроен.")
    client_ip = request.client.host if request.client is not None else "unknown"
    if not await _enforce_rate_limit(db, "telegram-start:" + client_ip, 20, 3600):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Слишком много попыток входа. Попробуйте позже.")
    effective_authorization = authorization or (f"Bearer {planb_session}" if planb_session else None)
    if effective_authorization:
        await _authenticated_account(db, effective_authorization)
        raise HTTPException(status.HTTP_409_CONFLICT, "Войдите выбранным при регистрации способом.")
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    db.add(ClientTelegramTransaction(
        state_hash=_sha256_hex(state),
        verifier_ciphertext=_encrypt_telegram_verifier(verifier),
        nonce_hash=_sha256_hex(nonce),
        app_code_challenge=payload.app_code_challenge,
        expires_at=_now() + timedelta(seconds=settings.yandex_transaction_ttl_seconds),
        account_id=None,
        purpose="login",
        client_type=payload.client_type,
    ))
    await db.commit()
    query = urlencode({
        "client_id": settings.telegram_client_id,
        "redirect_uri": settings.telegram_redirect_uri,
        "response_type": "code",
        "scope": "openid profile phone",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    return {"authorization_url": "https://oauth.telegram.org/auth?" + query}


@router.get("/auth/telegram/callback")
async def telegram_callback(
    state: str = Query(min_length=16, max_length=128),
    code: str | None = Query(default=None, max_length=2048),
    error: str | None = Query(default=None, max_length=80),
    db: AsyncSession = Depends(get_db),
):
    _require_secret()
    if not await _telegram_enabled(db):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Вход через Telegram пока не настроен.")
    await begin_immediate_if_sqlite(db)
    state_hash = _sha256_hex(state)
    tx = await db.get(ClientTelegramTransaction, state_hash, with_for_update=True)
    if tx is None or _aware(tx.expires_at) <= _now() or tx.ticket_hash is not None or tx.consumed_at is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Сессия Telegram-входа истекла. Начните вход заново.")
    if tx.client_type == "web" and not await _web_enabled(db):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Веб-вход отключён.")
    if tx.purpose == "link":
        tx.expires_at = _now()
        tx.consumed_at = _now()
        await db.commit()
        return RedirectResponse(_client_callback_uri(tx.client_type, "telegram", error="account_conflict"), status_code=302)
    verifier = _decrypt_telegram_verifier(tx.verifier_ciphertext)
    tx.expires_at = _now()
    await db.commit()
    if error or not code:
        return RedirectResponse(_client_callback_uri(tx.client_type, "telegram", error="cancelled"), status_code=302)
    stage = "token_exchange"
    try:
        id_token = await asyncio.to_thread(_exchange_telegram_code, code, verifier)
        stage = "id_token_validation"
        claims = await asyncio.to_thread(_verify_telegram_id_token, id_token, tx.nonce_hash)
    except Exception as failure:
        reason = str(failure)[:120] if stage == "token_exchange" else type(failure).__name__
        logger.warning("Telegram authentication failed at %s (%s): %s", stage, type(failure).__name__, reason)
        return RedirectResponse(_client_callback_uri(tx.client_type, "telegram", error="auth_failed"), status_code=302)

    try:
        if tx.purpose == "link":
            account = await _link_identity(
                db,
                account_id=tx.account_id,
                provider="telegram",
                subject=claims["subject"],
            )
            _apply_provider_profile(account, {**claims, "provider": "telegram"})
            await db.commit()
            tx = await db.get(ClientTelegramTransaction, state_hash)
            if tx is None:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Сессия привязки истекла.")
            tx.consumed_at = _now()
            tx.account_id = account.id
            await db.commit()
            return RedirectResponse(_client_callback_uri(tx.client_type, "telegram", linked="1"), status_code=302)
        account = await _resolve_account(db, None, claims["name"], "telegram", claims["subject"], claims)
    except HTTPException as failure:
        error_code = "registration_unavailable" if failure.status_code == 503 else "account_conflict"
        return RedirectResponse(_client_callback_uri(tx.client_type, "telegram", error=error_code), status_code=302)

    ticket = secrets.token_urlsafe(32)
    tx = await db.get(ClientTelegramTransaction, state_hash)
    if tx is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Сессия Telegram-входа истекла.")
    tx.ticket_hash = _sha256_hex(ticket)
    tx.ticket_expires_at = _now() + timedelta(seconds=settings.yandex_ticket_ttl_seconds)
    tx.account_id = account.id
    await db.commit()
    return RedirectResponse(_client_callback_uri(tx.client_type, "telegram", ticket=ticket), status_code=302)


@router.post("/auth/telegram/exchange")
async def telegram_exchange(
    payload: YandexTicketExchange,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    _require_secret()
    expected_challenge = _b64url(hashlib.sha256(payload.code_verifier.encode()).digest())
    await begin_immediate_if_sqlite(db)
    tx_stmt = select(ClientTelegramTransaction).where(
        ClientTelegramTransaction.ticket_hash == _sha256_hex(payload.ticket)
    ).with_for_update()
    tx = (await db.execute(tx_stmt)).scalar_one_or_none()
    if (
        tx is None or tx.consumed_at is not None or tx.ticket_expires_at is None
        or _aware(tx.ticket_expires_at) <= _now()
        or not hmac.compare_digest(tx.app_code_challenge, expected_challenge)
        or tx.client_type != payload.client_type
        or tx.account_id is None
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Ссылка Telegram-входа недействительна или уже использована.")
    if tx.client_type == "web":
        await _require_web_origin(request.headers.get("origin"), db)
    account = await db.get(ClientAccount, tx.account_id)
    if account is None or account.state != "active":
        raise HTTPException(status.HTTP_409_CONFLICT, "Аккаунт пока не готов.")
    await _provision_free_access_when_billing_disabled(db, account)
    token = secrets.token_urlsafe(32)
    tx.consumed_at = _now()
    tx.ticket_hash = None
    db.add(ClientSession(
        token_hash=_sha256_hex(token),
        account_id=account.id,
        expires_at=_now() + timedelta(days=settings.session_ttl_days),
    ))
    await db.commit()
    if tx.client_type == "web":
        response.set_cookie(
            "planb_session", token, max_age=settings.session_ttl_days * 86400,
            httponly=True, secure=True, samesite="strict", path="/api/client",
        )
        return {"authenticated": True}
    return {"access_token": token, "token_type": "bearer"}


async def _authenticated_account(db: AsyncSession, authorization: str | None) -> tuple[ClientAccount, User | None]:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.casefold() != "bearer" or not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Войдите в приложение ещё раз.")
    session = await db.get(ClientSession, _sha256_hex(token))
    if session is None or session.revoked_at is not None or _aware(session.expires_at) <= _now():
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Сессия истекла. Войдите ещё раз.")
    account = await db.get(ClientAccount, session.account_id)
    if account is None or account.state != "active":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Аккаунт недоступен.")
    user = await get_user_by_id(db, account.pasarguard_user_id) if account.pasarguard_user_id is not None else None
    return account, user


async def _client_subscription_nodes(db: AsyncSession, user: User) -> list[dict[str, object]]:
    # Read group membership with explicit SQL. Accessing `user.groups` or
    # `group.inbounds` would lazy-load relationships synchronously and fail in
    # an AsyncSession with MissingGreenlet, which previously made /me return 500.
    tags_stmt = (
        select(ProxyInbound.tag)
        .join(inbounds_groups_association, inbounds_groups_association.c.inbound_id == ProxyInbound.id)
        .join(Group, Group.id == inbounds_groups_association.c.group_id)
        .join(users_groups_association, users_groups_association.c.groups_id == Group.id)
        .where(users_groups_association.c.user_id == user.id, Group.is_disabled.is_(False))
        .distinct()
    )
    inbound_tags = set((await db.execute(tags_stmt)).scalars().all())
    if not inbound_tags:
        return []

    inbounds_stmt = (
        select(ProxyInbound)
        .where(ProxyInbound.tag.in_(inbound_tags))
        .options(selectinload(ProxyInbound.hosts))
    )
    result = await db.execute(inbounds_stmt)
    nodes: dict[tuple[str, str, int | None], dict[str, object]] = {}
    for inbound in result.scalars():
        for host in inbound.hosts:
            for address in sorted(host.address or ()):
                server = address.strip()
                if server:
                    nodes[(inbound.tag, server, host.port)] = {
                        "name": host.remark.strip() or inbound.tag,
                        "server": server,
                        "port": host.port,
                    }
    return list(nodes.values())


@router.get("/me")
async def client_me(
    request: Request,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    planb_session: str | None = Cookie(default=None),
):
    if planb_session:
        await _require_web_origin(request.headers.get("origin"), db)
    account, _ = await _authenticated_account(db, authorization or (f"Bearer {planb_session}" if planb_session else None))
    await _provision_free_access_when_billing_disabled(db, account)
    providers_stmt = select(ClientIdentity.provider).where(ClientIdentity.account_id == account.id)
    providers = sorted(set((await db.execute(providers_stmt)).scalars().all()))
    bonus_url, bonus_sharing_enabled = await _bonus_config(db)
    bonus_available = bonus_sharing_enabled and _valid_bonus_subscription_url(bonus_url)
    entitlement = (await db.execute(
        select(ClientEntitlement)
        .where(
            ClientEntitlement.account_id == account.id,
            ClientEntitlement.state == "active",
            ClientEntitlement.ends_at > _now(),
        )
        .order_by(ClientEntitlement.ends_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    latest_entitlement = (await db.execute(
        select(ClientEntitlement)
        .where(ClientEntitlement.account_id == account.id)
        .order_by(ClientEntitlement.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    latest_order = (await db.execute(
        select(ClientOrder)
        .where(ClientOrder.account_id == account.id)
        .order_by(ClientOrder.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    entitled_user = None
    if entitlement and entitlement.pasarguard_user_id is not None:
        entitled_user = await get_user_by_id(db, entitlement.pasarguard_user_id)
    legacy_user = None
    if entitled_user is None and account.billing_legacy_access and account.pasarguard_user_id is not None:
        legacy_user = await get_user_by_id(db, account.pasarguard_user_id)
    from app.billing.feature_flag import is_billing_enabled

    billing_enabled = await is_billing_enabled(db)
    free_user = None
    if not billing_enabled and account.pasarguard_user_id is not None:
        free_user = await get_user_by_id(db, account.pasarguard_user_id)
    visible_user = entitled_user or legacy_user or free_user

    if entitlement is not None and entitled_user is not None:
        access_status = "active"
    elif legacy_user is not None:
        access_status = "legacy"
    elif free_user is not None:
        access_status = "free"
    elif latest_order is not None and latest_order.status == "pending":
        access_status = "payment_pending"
    elif latest_order is not None and latest_order.status == "paid":
        access_status = "provisioning"
    elif latest_entitlement is not None and latest_entitlement.state == "active":
        access_status = "expired"
    else:
        access_status = "unpaid"

    result = {
        "email": account.email,
        "name": account.display_name,
        "phone": account.phone,
        "avatar_url": account.avatar_url,
        "auth_providers": providers,
        "username": None,
        "status": access_status,
        "access_status": access_status,
        "entitlement_status": latest_entitlement.state if latest_entitlement else ("legacy" if legacy_user else "none"),
        "paid_until": entitlement.ends_at.isoformat() if entitlement and entitlement.ends_at else None,
        "latest_order": ({
            "id": latest_order.id,
            "status": latest_order.status,
            "amount_minor": latest_order.amount_minor,
            "currency": latest_order.currency,
            "created_at": latest_order.created_at.isoformat(),
        } if latest_order else None),
        "expire": entitlement.ends_at.isoformat() if entitlement and entitlement.ends_at else None,
        "used_traffic": 0,
        "data_limit": None,
        "subscription_url": None,
        "trusttunnel_deeplink": None,
        "subscription_nodes": [],
        "bonus_subscription_available": bonus_available,
        "bonus_subscription_enabled": bool(account.bonus_subscription_enabled and bonus_available),
        "bonus_subscription_url": bonus_url if account.bonus_subscription_enabled and bonus_available else None,
    }
    if entitlement is not None and entitlement.ends_at is not None:
        from app.billing.trusttunnel import decrypt_active_deeplink

        tt_access = await db.get(ClientTrustTunnelAccess, account.id)
        result["trusttunnel_deeplink"] = decrypt_active_deeplink(tt_access, account.id, _now())
    # Pre-billing access is explicitly tagged by migration and retained as legacy;
    # newly provisioned paid users require an active entitlement before disclosure.
    if visible_user is not None:
        response = await user_operator.validate_user(visible_user)
        result.update({
            "username": response.username,
            "status": response.status.value,
            "access_status": (
                "free"
                if free_user is not None and response.status.value == "active"
                else "legacy"
                if legacy_user is not None and response.status.value == "active"
                else response.status.value
            ),
            "expire": (entitlement.ends_at.isoformat() if entitlement and entitlement.ends_at
                       else response.expire.isoformat() if response.expire else None),
            "used_traffic": response.used_traffic,
            "data_limit": response.data_limit,
            "subscription_url": (
                response.subscription_url
                if response.status.value == "active"
                else None
            ),
            "subscription_nodes": (
                await _client_subscription_nodes(db, visible_user)
                if response.status.value == "active"
                else []
            ),
        })
    return result


def _valid_bonus_subscription_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        return bool(parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password)
    except ValueError:
        return False


def _bonus_config_key() -> bytes:
    return hashlib.sha256((settings.hmac_secret + ":planb-bonus-subscription-v1").encode()).digest()


def _encrypt_bonus_config(value: dict[str, object]) -> str:
    nonce = secrets.token_bytes(12)
    plaintext = json.dumps(value, separators=(",", ":")).encode("utf-8")
    packed = nonce + AESGCM(_bonus_config_key()).encrypt(nonce, plaintext, b"planb-bonus-v1")
    return base64.urlsafe_b64encode(packed).decode("ascii")


def _decrypt_bonus_config(value: str) -> dict[str, object]:
    packed = base64.urlsafe_b64decode(value.encode("ascii"))
    if len(packed) < 29:
        raise ValueError("Invalid encrypted Plan B owner setting")
    plaintext = AESGCM(_bonus_config_key()).decrypt(packed[:12], packed[12:], b"planb-bonus-v1")
    data = json.loads(plaintext)
    if not isinstance(data, dict):
        raise TypeError("Invalid encrypted Plan B owner setting")
    return data


async def _bonus_config(db: AsyncSession) -> tuple[str, bool]:
    row = await db.get(ClientAppSetting, "bonus_subscription")
    if row is None:
        return settings.bonus_subscription_url.get_secret_value().strip(), settings.bonus_sharing_enabled
    try:
        data = _decrypt_bonus_config(row.encrypted_value)
        url = data.get("url") if isinstance(data.get("url"), str) else ""
        return url.strip(), data.get("sharing_enabled") is True
    except Exception:
        logger.error("Plan B bonus setting could not be decrypted")
        return "", False


@router.get("/admin/access-options")
async def admin_get_access_options(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("settings", "update")),
):
    _require_secret()
    access = await _access_config(db)
    registration_ready = False
    if settings.provisioning_ready:
        try:
            await _resolve_group_ids(db)
            registration_ready = True
        except (HTTPException, ValueError):
            pass
    return {
        **access,
        "email_ready": await _smtp_ready(db),
        "yandex_ready": _yandex_ready(),
        "telegram_ready": settings.telegram_ready,
        "registration_ready": registration_ready,
        "web_ready": _web_ready(),
    }


@router.put("/admin/access-options")
async def admin_set_access_options(
    payload: ClientAccessAdminUpdate,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("settings", "update")),
):
    _require_secret()
    ready = {
        "web_enabled": _web_ready(),
        "email_enabled": await _smtp_ready(db),
        "yandex_enabled": _yandex_ready(),
        "telegram_enabled": settings.telegram_ready,
    }
    requested = {
        "web_enabled": payload.web_enabled,
        "email_enabled": payload.email_enabled,
        "yandex_enabled": payload.yandex_enabled,
        "telegram_enabled": payload.telegram_enabled,
    }
    unavailable = [key for key, enabled in requested.items() if enabled and not ready[key]]
    if unavailable:
        labels = {
            "web_enabled": "настройки веб-кабинета",
            "email_enabled": "SMTP отправитель",
            "yandex_enabled": "настройки Яндекс ID",
            "telegram_enabled": "настройки Telegram",
        }
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Нельзя включить: не настроено — " + ", ".join(labels[key] for key in unavailable) + ".",
        )
    registration_ready = False
    if settings.provisioning_ready:
        try:
            await _resolve_group_ids(db)
            registration_ready = True
        except (HTTPException, ValueError):
            pass
    if payload.registration_enabled and (not registration_ready or not any(requested.values())):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Для регистрации настройте выдачу VPN-профилей и включите хотя бы один способ входа.",
        )
    value = {**requested, "registration_enabled": payload.registration_enabled}
    encrypted = _encrypt_access_config(value)
    setting = await db.get(ClientAppSetting, "client_access")
    if setting is None:
        db.add(ClientAppSetting(key="client_access", encrypted_value=encrypted))
    else:
        setting.encrypted_value = encrypted
        setting.updated_at = _now()
    await db.commit()
    return await admin_get_access_options(db)


@router.get("/admin/smtp-settings")
async def admin_get_smtp_settings(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("settings", "update")),
):
    _require_secret()
    config = await _smtp_config(db)
    return {
        "configured": bool(config.get("host") and config.get("sender")),
        "ready": _smtp_config_ready(config),
        "host": config.get("host", ""),
        "port": config.get("port", 587),
        "username": config.get("username", ""),
        "sender": config.get("sender", ""),
        "starttls": config.get("starttls") is True,
        "has_password": bool(config.get("password")),
    }


@router.put("/admin/smtp-settings")
async def admin_set_smtp_settings(
    payload: ClientSMTPAdminUpdate,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("settings", "update")),
):
    _require_secret()
    old = await _smtp_config(db)
    password = payload.password
    if not password and payload.username and payload.username == old.get("username"):
        password = str(old.get("password", ""))
    config: dict[str, object] = {
        "host": payload.host,
        "port": payload.port,
        "username": payload.username.strip(),
        "password": password,
        "sender": payload.sender,
        "starttls": payload.starttls,
        "verified": False,
    }
    encrypted = _encrypt_smtp_config(config)
    setting = await db.get(ClientAppSetting, "client_smtp")
    if setting is None:
        db.add(ClientAppSetting(key="client_smtp", encrypted_value=encrypted))
    else:
        setting.encrypted_value = encrypted
        setting.updated_at = _now()
    await db.commit()
    return await admin_get_smtp_settings(db)


@router.post("/admin/smtp-settings/test")
async def admin_test_smtp_settings(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("settings", "update")),
):
    _require_secret()
    config = await _smtp_config(db)
    if not _smtp_config_ready(config):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Сначала сохраните полные SMTP-настройки с TLS.")
    client_ip = request.client.host if request.client is not None else "unknown"
    if not await _enforce_rate_limit(db, "smtp-test:" + client_ip, 3, 3600):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Слишком много тестов почты. Попробуйте позже.")
    try:
        await asyncio.to_thread(
            _send_email_sync,
            str(config["sender"]),
            "",
            config,
            test_message=True,
        )
    except Exception as error:
        logger.warning("Client SMTP test failed (%s)", type(error).__name__)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "SMTP-сервер отклонил тестовое письмо.") from None
    config["verified"] = True
    encrypted = _encrypt_smtp_config(config)
    setting = await db.get(ClientAppSetting, "client_smtp")
    if setting is None:
        db.add(ClientAppSetting(key="client_smtp", encrypted_value=encrypted))
    else:
        setting.encrypted_value = encrypted
        setting.updated_at = _now()
    await db.commit()
    return {"sent": True, "recipient": config["sender"]}


@router.get("/admin/client-billing")
async def admin_get_client_billing(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("settings", "update")),
):
    from app.billing.feature_flag import is_billing_enabled
    from app.routers.client_billing import paid_access_configuration_ready

    # Checkout readiness also requires a published tariff, which is queried
    # separately so the admin can see why the switch is unavailable.
    has_plan = (await db.execute(
        select(ClientPlan.code).where(ClientPlan.published.is_(True)).limit(1)
    )).scalar_one_or_none() is not None
    ready = paid_access_configuration_ready() and has_plan
    return {
        "enabled": await is_billing_enabled(db),
        "ready": ready,
        "has_published_plan": has_plan,
    }


@router.put("/admin/client-billing")
async def admin_set_client_billing(
    payload: ClientBillingSwitchUpdate,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("settings", "update")),
):
    from app.billing.feature_flag import is_billing_enabled, set_billing_enabled
    from app.routers.client_billing import paid_access_configuration_ready

    if payload.enabled:
        has_plan = (await db.execute(
            select(ClientPlan.code).where(ClientPlan.published.is_(True)).limit(1)
        )).scalar_one_or_none() is not None
        if not paid_access_configuration_ready() or not has_plan:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Сначала настройте провайдера, TrustTunnel agent и PasarGuard, подтвердите Hysteria2 fallback и опубликуйте тариф.",
            )
    await set_billing_enabled(db, payload.enabled)
    await db.commit()
    return {"enabled": await is_billing_enabled(db)}


@router.get("/admin/bonus-subscription")
async def admin_get_bonus_subscription(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("settings", "update")),
):
    url, sharing_enabled = await _bonus_config(db)
    return {"configured": _valid_bonus_subscription_url(url), "sharing_enabled": sharing_enabled}


@router.put("/admin/bonus-subscription")
async def admin_set_bonus_subscription(
    payload: BonusSubscriptionAdminUpdate,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("settings", "update")),
):
    url = payload.url.strip()
    if url and not _valid_bonus_subscription_url(url):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Укажите корректную HTTPS-ссылку без логина и пароля.")
    sharing_enabled = payload.sharing_enabled and bool(url)
    encrypted = _encrypt_bonus_config({"url": url, "sharing_enabled": sharing_enabled})
    setting = await db.get(ClientAppSetting, "bonus_subscription")
    if setting is None:
        db.add(ClientAppSetting(key="bonus_subscription", encrypted_value=encrypted))
    else:
        setting.encrypted_value = encrypted
        setting.updated_at = _now()
    await db.commit()
    return {"configured": bool(url), "sharing_enabled": sharing_enabled}


@router.post("/me/bonus-subscription")
async def update_bonus_subscription(
    payload: BonusSubscriptionUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    planb_session: str | None = Cookie(default=None),
):
    if planb_session:
        await _require_web_origin(request.headers.get("origin"), db)
    account, _ = await _authenticated_account(
        db, authorization or (f"Bearer {planb_session}" if planb_session else None)
    )
    bonus_url, sharing_enabled = await _bonus_config(db)
    available = sharing_enabled and _valid_bonus_subscription_url(bonus_url)
    if payload.enabled and not available:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Бонусная подписка владельца пока не настроена.")
    account.bonus_subscription_enabled = payload.enabled
    await db.commit()
    return {
        "bonus_subscription_available": available,
        "bonus_subscription_enabled": bool(account.bonus_subscription_enabled and available),
        "bonus_subscription_url": bonus_url if account.bonus_subscription_enabled and available else None,
    }


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
async def client_logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    planb_session: str | None = Cookie(default=None),
):
    if planb_session:
        _verify_web_origin(request.headers.get("origin"))
    scheme, _, token = (authorization or (f"Bearer {planb_session}" if planb_session else "")).partition(" ")
    if scheme.casefold() == "bearer" and token:
        session = await db.get(ClientSession, _sha256_hex(token))
        if session is not None and session.revoked_at is None:
            session.revoked_at = _now()
            await db.commit()
    response.delete_cookie("planb_session", path="/api/client", secure=True, httponly=True, samesite="strict")
