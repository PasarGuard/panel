"""Who is talking to the agent, and what that identity may do.

The agent never grants a capability because a message asked for it. Every tool is checked
against the authenticated actor: an RBAC role for admins, and a wallet/purchase record for
Telegram or landing-page customers.
"""

import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.agent_models import ShopWallet
from app.db.models import User
from app.models.admin import AdminDetails
from app.models.agent import AgentTier
from app.operation.permissions import PermissionDenied, enforce_permission


@dataclass
class AgentActor:
    """Authenticated identity behind one agent turn."""

    tier: AgentTier = AgentTier.USER
    admin: AdminDetails | None = None
    user_id: int | None = None
    telegram_id: int | None = None
    wallet_key: str | None = None
    locale: str = "fa"
    wallet: ShopWallet | None = None
    untrusted: bool = False
    labels: list[str] = field(default_factory=list)

    @property
    def is_admin(self) -> bool:
        return self.admin is not None

    @property
    def is_owner(self) -> bool:
        return bool(self.admin and self.admin.is_owner)

    @property
    def admin_id(self) -> int | None:
        return self.admin.id if self.admin else None

    @property
    def username(self) -> str | None:
        return self.admin.username if self.admin else None

    @property
    def tier_value(self) -> str:
        return self.tier.value

    def can(self, resource: str, action: str) -> bool:
        """RBAC check for admins. Customers have no panel permissions at all."""
        if self.admin is None:
            return False
        try:
            enforce_permission(self.admin, resource, action)
        except PermissionDenied:
            return False
        return True

    def summary(self) -> dict[str, Any]:
        return {
            "tier": self.tier.value,
            "admin": self.username,
            "user_id": self.user_id,
            "telegram_id": self.telegram_id,
        }

    @classmethod
    def from_admin(cls, admin: AdminDetails, *, locale: str = "fa", untrusted: bool = False) -> AgentActor:
        tier = AgentTier.OWNER if admin.is_owner else AgentTier.ADMIN
        return cls(tier=tier, admin=admin, locale=locale, untrusted=untrusted)

    @classmethod
    def anonymous(cls, *, telegram_id: int | None = None, locale: str = "fa") -> AgentActor:
        wallet_key = f"telegram:{telegram_id}" if telegram_id else None
        return cls(tier=AgentTier.USER, telegram_id=telegram_id, wallet_key=wallet_key, locale=locale)


async def load_wallet(db: AsyncSession, actor: AgentActor) -> ShopWallet | None:
    """Attach the actor's wallet (and the tier that comes with it)."""
    if actor.wallet is not None:
        return actor.wallet

    key = actor.wallet_key
    if key is None and actor.telegram_id is not None:
        key = f"telegram:{actor.telegram_id}"
    if key is None and actor.admin is not None:
        key = f"admin:{actor.admin.username}"

    wallet = None
    if key:
        wallet = (await db.execute(select(ShopWallet).where(ShopWallet.owner_key == key))).scalar_one_or_none()
    if wallet is None and actor.user_id is not None:
        wallet = (
            await db.execute(select(ShopWallet).where(ShopWallet.user_id == actor.user_id).limit(1))
        ).scalar_one_or_none()

    if wallet is not None:
        actor.wallet = wallet
        actor.wallet_key = wallet.owner_key
        if actor.user_id is None and wallet.user_id is not None:
            actor.user_id = wallet.user_id
        if actor.telegram_id is None and wallet.telegram_id is not None:
            actor.telegram_id = wallet.telegram_id
        if actor.admin is None and wallet.tier == AgentTier.RESELLER.value:
            actor.tier = AgentTier.RESELLER
    return wallet


async def resolve_landing_token(db: AsyncSession, token: str | None, *, locale: str = "fa") -> AgentActor | None:
    """Resolve a subscription token (the token every customer already has) to its panel user."""
    if not token:
        return None
    from app.utils.jwt import get_subscription_payload

    payload = await get_subscription_payload(token)
    if not payload:
        return None
    # Current tokens (v2/v3) carry the user id; only the legacy JWT tokens carry a username.
    user = None
    payload_user_id = payload.get("user_id")
    if payload_user_id is not None:
        try:
            user_id = int(payload_user_id)
        except TypeError, ValueError:
            return None
        user = (await db.execute(select(User).where(User.id == user_id).limit(1))).scalar_one_or_none()
    if user is None and payload.get("username"):
        user = (
            await db.execute(select(User).where(User.username == payload["username"]).limit(1))
        ).scalar_one_or_none()
    if user is None:
        return None
    if user.sub_revoked_at is not None and payload.get("created_at"):
        created_at = payload["created_at"]
        revoked_at = user.sub_revoked_at
        if revoked_at.tzinfo is None:
            from datetime import UTC

            revoked_at = revoked_at.replace(tzinfo=UTC)
        if created_at <= revoked_at:
            return None
    actor = AgentActor(tier=AgentTier.USER, user_id=user.id, locale=locale)
    await load_wallet(db, actor)
    return actor


async def system_actor_for_user(db: AsyncSession, user_id: int, *, locale: str = "fa") -> AgentActor:
    actor = AgentActor(tier=AgentTier.USER, user_id=user_id, locale=locale)
    await load_wallet(db, actor)
    return actor


# ---------------------------------------------------------------------------
# Per-process rate limiting
# ---------------------------------------------------------------------------

_buckets: dict[str, deque[float]] = defaultdict(deque)


def check_rate(key: str, *, limit: int, window_seconds: int = 3600) -> bool:
    """Sliding window limiter. One bucket per process; multi-worker setups get limit*workers."""
    now = time.monotonic()
    bucket = _buckets[key]
    while bucket and now - bucket[0] > window_seconds:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


def reset_rate_limits() -> None:
    _buckets.clear()
