"""Private authenticated client for the isolated TrustTunnel access agent."""

import base64
import hashlib
import secrets
from datetime import UTC, datetime as dt
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select

from app.db import ClientTrustTunnelAccess, GetDB
from config import client_auth_settings, client_billing_settings

AGENT_TIMEOUT_SECONDS = 12


def _aware(value: dt) -> dt:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _secret_key() -> bytes:
    return hashlib.sha256((client_auth_settings.hmac_secret + ":trusttunnel-access-v1").encode()).digest()


def _encrypt(value: str, account_id: str, purpose: str) -> str:
    nonce = secrets.token_bytes(12)
    aad = f"{account_id}:{purpose}:v1".encode()
    payload = nonce + AESGCM(_secret_key()).encrypt(nonce, value.encode(), aad)
    return base64.urlsafe_b64encode(payload).decode("ascii")


def _decrypt(value: str, account_id: str, purpose: str) -> str:
    payload = base64.urlsafe_b64decode(value.encode("ascii"))
    if len(payload) < 29:
        raise ValueError("Encrypted TrustTunnel access record is invalid")
    aad = f"{account_id}:{purpose}:v1".encode()
    return AESGCM(_secret_key()).decrypt(payload[:12], payload[12:], aad).decode()


class TrustTunnelAgent:
    async def _call(self, method: str, path: str, payload: dict | None = None) -> dict:
        if not client_billing_settings.trusttunnel_ready:
            raise RuntimeError("TrustTunnel access agent is not configured")
        base_url = client_billing_settings.trusttunnel_agent_url.rstrip("/")
        token = client_billing_settings.trusttunnel_agent_token.get_secret_value()
        try:
            async with httpx.AsyncClient(timeout=AGENT_TIMEOUT_SECONDS, trust_env=False, follow_redirects=False) as client:
                response = await client.request(
                    method,
                    base_url + path,
                    json=payload,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
        except httpx.HTTPError:
            raise RuntimeError("TrustTunnel access agent is unreachable") from None
        if response.status_code >= 300:
            raise RuntimeError(f"TrustTunnel access agent rejected request ({response.status_code})")
        try:
            result = response.json()
        except ValueError:
            raise RuntimeError("TrustTunnel access agent returned invalid JSON") from None
        if not isinstance(result, dict):
            raise RuntimeError("TrustTunnel access agent returned invalid data")
        return result

    async def upsert(self, username: str, password: str) -> str:
        result = await self._call(
            "POST", "/v1/credentials", {"username": username, "password": password}
        )
        deeplink = result.get("deeplink")
        if not isinstance(deeplink, str) or not deeplink.startswith("tt://") or len(deeplink) > 8192:
            raise RuntimeError("TrustTunnel access agent returned an invalid import link")
        if any(char.isspace() for char in deeplink):
            raise RuntimeError("TrustTunnel access agent returned an invalid import link")
        return deeplink

    async def revoke(self, username: str) -> None:
        await self._call("DELETE", f"/v1/credentials/{username}")


agent = TrustTunnelAgent()


async def provision_trusttunnel_access(account_id: str, *, active_until: dt) -> str:
    """Create or refresh one idempotent endpoint identity and return its secret deep link."""
    now = dt.now(UTC)
    if active_until.tzinfo is None:
        active_until = active_until.replace(tzinfo=UTC)
    async with GetDB() as session:
        access = (await session.execute(
            select(ClientTrustTunnelAccess)
            .where(ClientTrustTunnelAccess.account_id == account_id)
            .with_for_update()
        )).scalar_one_or_none()
        if access is None:
            username = "planb_" + account_id.replace("-", "")[:24]
            password = secrets.token_urlsafe(36)
            access = ClientTrustTunnelAccess(
                account_id=account_id,
                username=username,
                encrypted_password=_encrypt(password, account_id, "password"),
                state="pending",
                created_at=now,
                updated_at=now,
            )
            session.add(access)
        else:
            if access.state == "revoked" or (access.active_until is not None and _aware(access.active_until) <= now):
                password = secrets.token_urlsafe(36)
                access.encrypted_password = _encrypt(password, account_id, "password")
                access.encrypted_deeplink = None
                access.state = "pending"
            else:
                password = _decrypt(access.encrypted_password, account_id, "password")
            access.active_until = active_until
            access.updated_at = now
            username = access.username
        await session.commit()

    deeplink = await agent.upsert(username, password)
    async with GetDB() as session:
        access = (await session.execute(
            select(ClientTrustTunnelAccess)
            .where(ClientTrustTunnelAccess.account_id == account_id)
            .with_for_update()
        )).scalar_one()
        access.encrypted_deeplink = _encrypt(deeplink, account_id, "deeplink")
        access.active_until = active_until
        access.state = "active"
        access.updated_at = dt.now(UTC)
        await session.commit()
    return deeplink


async def expire_trusttunnel_access_batch(*, limit: int = 20) -> dict[str, int]:
    """Revoke expired credentials in bounded batches; unavailable agents are retried later."""
    if not client_billing_settings.trusttunnel_ready:
        return {"revoked": 0, "retried": 0}
    now = dt.now(UTC)
    async with GetDB() as session:
        rows = (await session.execute(
            select(ClientTrustTunnelAccess)
            .where(
                ClientTrustTunnelAccess.state == "active",
                ClientTrustTunnelAccess.active_until <= now,
            )
            .order_by(ClientTrustTunnelAccess.active_until, ClientTrustTunnelAccess.account_id)
            .limit(max(1, min(limit, 100)))
        )).scalars().all()
        expired = [(row.account_id, row.username) for row in rows]

    revoked = 0
    retried = 0
    for account_id, username in expired:
        try:
            await agent.revoke(username)
            renewed_password = None
            renewed_until = None
            async with GetDB() as session:
                access = await session.get(ClientTrustTunnelAccess, account_id, with_for_update=True)
                if (access is not None and access.username == username and access.active_until is not None
                        and _aware(access.active_until) > dt.now(UTC) and access.state == "active"):
                    # A renewal may have raced the remote revoke. Restore the same
                    # credential before treating the access as active again.
                    renewed_password = _decrypt(access.encrypted_password, account_id, "password")
                    renewed_until = _aware(access.active_until)
                elif (access is not None and access.username == username and access.active_until is not None
                        and _aware(access.active_until) <= dt.now(UTC)):
                    access.state = "revoked"
                    access.encrypted_password = ""
                    access.encrypted_deeplink = None
                    access.updated_at = dt.now(UTC)
                    await session.commit()
            if renewed_password is not None and renewed_until is not None:
                deeplink = await agent.upsert(username, renewed_password)
                async with GetDB() as session:
                    access = await session.get(ClientTrustTunnelAccess, account_id, with_for_update=True)
                    if (access is not None and access.username == username and access.active_until is not None
                            and _aware(access.active_until) > dt.now(UTC) and access.state == "active"):
                        access.encrypted_deeplink = _encrypt(deeplink, account_id, "deeplink")
                        access.updated_at = dt.now(UTC)
                        await session.commit()
            if renewed_password is None:
                revoked += 1
        except Exception:
            retried += 1
    return {"revoked": revoked, "retried": retried}


def decrypt_active_deeplink(access: ClientTrustTunnelAccess | None, account_id: str, now: dt) -> str | None:
    if (access is None or access.state != "active" or access.active_until is None
            or _aware(access.active_until) <= now or not access.encrypted_deeplink):
        return None
    try:
        value = _decrypt(access.encrypted_deeplink, account_id, "deeplink")
    except Exception:
        return None
    parsed = urlparse(value)
    return value if parsed.scheme == "tt" and parsed.netloc else None
