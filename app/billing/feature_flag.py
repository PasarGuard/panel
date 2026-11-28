"""Encrypted database switch layered under the environment kill switch."""

import base64
import hashlib
import secrets

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import ClientAppSetting
from config import client_auth_settings, client_billing_settings

SETTING_KEY = "client_billing_switch"
_AAD = b"planb-client-billing-switch-v1"


def _key() -> bytes:
    return hashlib.sha256((client_auth_settings.hmac_secret + ":billing-switch-v1").encode()).digest()


def _encode(enabled: bool) -> str:
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(_key()).encrypt(nonce, b"1" if enabled else b"0", _AAD)
    return base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def _decode(value: str) -> bool:
    packed = base64.urlsafe_b64decode(value.encode("ascii"))
    if len(packed) < 29:
        raise ValueError("Invalid billing switch")
    plaintext = AESGCM(_key()).decrypt(packed[:12], packed[12:], _AAD)
    if plaintext not in (b"0", b"1"):
        raise ValueError("Invalid billing switch")
    return plaintext == b"1"


async def is_billing_enabled(db: AsyncSession) -> bool:
    """Environment OFF always wins; the persisted switch defaults to OFF."""
    if not client_billing_settings.enabled:
        return False
    setting = await db.get(ClientAppSetting, SETTING_KEY)
    if setting is None:
        return False
    try:
        return _decode(setting.encrypted_value)
    except Exception:
        return False


async def set_billing_enabled(db: AsyncSession, enabled: bool) -> None:
    setting = await db.get(ClientAppSetting, SETTING_KEY)
    encrypted = _encode(enabled)
    if setting is None:
        db.add(ClientAppSetting(key=SETTING_KEY, encrypted_value=encrypted))
    else:
        setting.encrypted_value = encrypted
