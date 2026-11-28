"""Bounded, retryable activation of paid client entitlements."""

from datetime import UTC, datetime as dt, timedelta
from uuid import uuid4

from sqlalchemy import and_, or_, select

from app import scheduler
from app.db import GetDB
from app.db.base import begin_immediate_if_sqlite
from app.db.crud.user import get_user_by_id, modify_user as crud_modify_user
from app.db.models import (
    ClientAccount,
    ClientBillingOutbox,
    ClientEntitlement,
    ClientOrder,
    ClientPayment,
    ClientPlan,
    UserStatus,
)
from app.models.user import UserModify
from app.node.sync import _blocked_admin_ids_for_users, sync_users
from app.utils.logger import get_logger
from config import client_auth_settings, client_billing_settings, runtime_settings

logger = get_logger("client-billing-outbox")

OUTBOX_BATCH_SIZE = 5
OUTBOX_LEASE_SECONDS = 300
OUTBOX_INTERVAL_SECONDS = 30


def _aware(value: dt) -> dt:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def _claim_outbox_rows(limit: int = OUTBOX_BATCH_SIZE) -> list[tuple[str, str]]:
    now = dt.now(UTC)
    stale_before = now - timedelta(seconds=OUTBOX_LEASE_SECONDS)
    claims: list[tuple[str, str]] = []
    async with GetDB() as db:
        await begin_immediate_if_sqlite(db)
        stmt = (
            select(ClientBillingOutbox)
            .join(ClientOrder, ClientOrder.id == ClientBillingOutbox.order_id)
            .join(ClientPayment, ClientPayment.order_id == ClientOrder.id)
            .where(
                ClientBillingOutbox.event_type == "entitlement.activate",
                ClientOrder.status == "paid",
                ClientPayment.status == "paid",
                or_(
                    ClientBillingOutbox.state == "pending",
                    and_(
                        ClientBillingOutbox.state == "processing",
                        ClientBillingOutbox.locked_at < stale_before,
                    ),
                ),
            )
            .order_by(ClientBillingOutbox.created_at, ClientBillingOutbox.id)
            .limit(max(1, min(limit, OUTBOX_BATCH_SIZE)))
            .with_for_update(skip_locked=True)
        )
        rows = (await db.execute(stmt)).scalars().all()
        for row in rows:
            claim_token = str(uuid4())
            row.state = "processing"
            row.locked_at = now
            row.claim_token = claim_token
            row.attempts += 1
            claims.append((row.id, claim_token))
        if claims:
            await db.commit()
    return claims


async def _release_claim(outbox_id: str, claim_token: str, *, done: bool) -> None:
    async with GetDB() as db:
        await begin_immediate_if_sqlite(db)
        row = await db.get(ClientBillingOutbox, outbox_id, with_for_update=True)
        if row is None or row.claim_token != claim_token:
            await db.rollback()
            return
        row.state = "done" if done else "pending"
        row.processed_at = dt.now(UTC) if done else None
        row.locked_at = None
        row.claim_token = None
        await db.commit()


async def _activate_claim(outbox_id: str, claim_token: str) -> None:
    # Import lazily to keep scheduler module loading separate from router setup.
    from app.routers.client_auth import _provision_user
    from app.routers.client_billing import payment_provider_is_ready

    if (not payment_provider_is_ready()
            or not client_billing_settings.trusttunnel_ready
            or not client_billing_settings.hysteria2_fallback_ready
            or not client_auth_settings.provisioning_ready):
        raise RuntimeError("billing, TrustTunnel access agent, or fallback provisioning is not configured")

    async with GetDB() as db:
        row = await db.get(ClientBillingOutbox, outbox_id, with_for_update=True)
        if row is None or row.state != "processing" or row.claim_token != claim_token:
            return

        order = await db.get(ClientOrder, row.order_id)
        if order is None or order.status != "paid":
            raise RuntimeError("outbox order is not paid")
        payment = (await db.execute(select(ClientPayment).where(ClientPayment.order_id == order.id))).scalar_one_or_none()
        if payment is None or payment.status != "paid":
            raise RuntimeError("paid order has no verified paid payment")

        entitlement = (await db.execute(
            select(ClientEntitlement).where(ClientEntitlement.order_id == order.id).with_for_update()
        )).scalar_one_or_none()
        if entitlement is None or entitlement.account_id != order.account_id:
            raise RuntimeError("paid order has no matching entitlement")
        if entitlement.state == "active":
            await db.rollback()
            await _release_claim(outbox_id, claim_token, done=True)
            return
        if entitlement.state not in ("pending", "processing"):
            raise RuntimeError("entitlement is not eligible for activation")

        account = await db.get(ClientAccount, order.account_id, with_for_update=True)
        plan = await db.get(ClientPlan, order.plan_code)
        if account is None or account.state != "active" or plan is None:
            raise RuntimeError("account or purchased plan is unavailable")
        if entitlement.plan_code != plan.code or not (1 <= order.duration_days <= 3660):
            raise RuntimeError("purchased plan snapshot is invalid")

        # A new PasarGuard user starts expired. Its credentials cannot become usable
        # between provisioning and the verified paid entitlement activation below.
        from app.routers.client_auth import _now

        user = await _provision_user(db, account, initial_expire=_now() - timedelta(minutes=1))
        user_id = user.id
        entitlement.pasarguard_user_id = user_id

        # Store the intended end time before touching PasarGuard. A retry after any
        # later failure reuses it instead of adding the purchased period twice.
        entitlement = (await db.execute(
            select(ClientEntitlement).where(ClientEntitlement.order_id == order.id).with_for_update()
        )).scalar_one()
        if entitlement.ends_at is None:
            now = dt.now(UTC)
            current_expire = _aware(user.expire) if user.expire is not None else None
            starts_at = max(now, current_expire) if current_expire is not None else now
            entitlement.starts_at = starts_at
            entitlement.ends_at = starts_at + timedelta(days=order.duration_days)
            entitlement.pasarguard_user_id = user_id
            await db.commit()
        else:
            await db.commit()
        target_expire = _aware(entitlement.ends_at)

        # The DB's user operation preserves status and applies its existing expiry
        # semantics; a limited/disabled account is never silently re-enabled here.
        user = await get_user_by_id(db, user_id)
        if user is None:
            raise RuntimeError("linked PasarGuard user does not exist")
        user = await crud_modify_user(db, user, UserModify(expire=target_expire))
        if user.expire is None or _aware(user.expire) != target_expire or user.status != UserStatus.active:
            raise RuntimeError("PasarGuard user did not reach an active state")
        if user.admin_id in await _blocked_admin_ids_for_users([user]):
            raise RuntimeError("PasarGuard admin policy blocks user synchronization")

        # Await local node update or scheduler-to-node queue acceptance before the
        # entitlement is marked active. If synchronization raises, a retry reuses
        # the same expiry target.
        await sync_users([user], await_dispatch=True)

        confirmed = await get_user_by_id(db, user_id)
        if (confirmed is None or confirmed.status != UserStatus.active or confirmed.expire is None
                or _aware(confirmed.expire) != target_expire or target_expire <= dt.now(UTC)):
            raise RuntimeError("PasarGuard state is not confirmed active")

        # TrustTunnel is the paid primary protocol; PasarGuard remains the
        # fallback profile. Its Plan B group must include a validated Hysteria2
        # inbound before sales are enabled. Entitlement is not active until both
        # access paths have been provisioned successfully.
        from app.billing.trusttunnel import provision_trusttunnel_access

        await provision_trusttunnel_access(account.id, active_until=target_expire)

        entitlement = (await db.execute(
            select(ClientEntitlement).where(ClientEntitlement.order_id == order.id).with_for_update()
        )).scalar_one()
        row = await db.get(ClientBillingOutbox, outbox_id, with_for_update=True)
        if row is None or row.claim_token != claim_token:
            raise RuntimeError("outbox lease was lost before activation commit")
        entitlement.state = "active"
        entitlement.pasarguard_user_id = confirmed.id
        row.state = "done"
        row.processed_at = dt.now(UTC)
        row.locked_at = None
        row.claim_token = None
        await db.commit()


async def process_client_billing_outbox(*, limit: int = OUTBOX_BATCH_SIZE) -> dict[str, int]:
    """Activate at most ``limit`` paid entitlements; disabled until billing is configured."""
    from app.routers.client_billing import payment_provider_is_ready

    if (not payment_provider_is_ready()
            or not client_billing_settings.trusttunnel_ready
            or not client_billing_settings.hysteria2_fallback_ready
            or not client_auth_settings.provisioning_ready):
        return {"claimed": 0, "activated": 0, "retried": 0}

    claims = await _claim_outbox_rows(limit)
    activated = 0
    retried = 0
    for outbox_id, claim_token in claims:
        try:
            await _activate_claim(outbox_id, claim_token)
            activated += 1
        except Exception as error:
            await _release_claim(outbox_id, claim_token, done=False)
            retried += 1
            logger.warning(
                "Paid entitlement activation will retry (outbox_id=%s, error=%s)",
                outbox_id,
                type(error).__name__,
            )
    return {"claimed": len(claims), "activated": activated, "retried": retried}


async def expire_client_trusttunnel_access() -> dict[str, int]:
    from app.billing.trusttunnel import expire_trusttunnel_access_batch

    return await expire_trusttunnel_access_batch()


if runtime_settings.role.runs_scheduler:
    scheduler.add_job(
        process_client_billing_outbox,
        "interval",
        seconds=OUTBOX_INTERVAL_SECONDS,
        coalesce=True,
        max_instances=1,
        id="process_client_billing_outbox",
        replace_existing=True,
    )
    scheduler.add_job(
        expire_client_trusttunnel_access,
        "interval",
        seconds=OUTBOX_INTERVAL_SECONDS,
        coalesce=True,
        max_instances=1,
        id="expire_client_trusttunnel_access",
        replace_existing=True,
    )
