"""Built-in shop: plans, wallets, orders, payments, discounts and fraud scoring.

Money invariants
----------------
* A wallet never goes negative. Every debit is a conditional ``UPDATE ... WHERE balance - held >= :amount``
  and its row count decides whether the operation happened, so two concurrent orders cannot both
  spend the same balance.
* Every balance change writes a ledger row with the resulting balance.
* Held funds belong to one order and are only settled on fulfillment or released on cancel/refund.
"""

import hashlib
import secrets
from datetime import UTC, datetime as dt, timedelta as td
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.agent.access import AgentActor
from app.db.agent_models import (
    ShopDiscountCode,
    ShopFraudSignal,
    ShopOrder,
    ShopPayment,
    ShopPlan,
    ShopWallet,
    ShopWalletTransaction,
)
from app.db.crud.admin import build_admin_details
from app.db.models import Admin, AdminRole
from app.models.agent import AgentTier
from app.models.settings import ShopSettings
from app.models.shop import (
    DiscountCodeCreate,
    OrderCreate,
    OrderResponse,
    OrderStatus,
    PaymentResponse,
    PaymentStatus,
    PaymentSubmit,
    PlanCreate,
    PlanModify,
    PlanResponse,
    PlansResponse,
    ShopSummaryResponse,
    TopupRequest,
    WalletResponse,
    WalletTransactionKind,
    WalletTransactionResponse,
)
from app.models.user import CreateUserFromTemplate, UserCreate
from app.operation import OperatorType
from app.operation.user import UserOperation
from app.settings import shop_settings
from app.utils.logger import get_logger

logger = get_logger("agent-shop")

TIER_ORDER = {
    AgentTier.USER.value: 0,
    AgentTier.RESELLER.value: 1,
    AgentTier.ADMIN.value: 2,
    AgentTier.OWNER.value: 3,
}


class ShopError(Exception):
    """A shop failure that maps to an HTTP status."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _utcnow() -> dt:
    return dt.now(UTC)


# ---------------------------------------------------------------------------
# Wallets
# ---------------------------------------------------------------------------


def wallet_key_for(actor: AgentActor, telegram_id: int | None = None) -> str:
    if telegram_id is not None:
        return f"telegram:{telegram_id}"
    if actor.wallet_key:
        return actor.wallet_key
    if actor.telegram_id is not None:
        return f"telegram:{actor.telegram_id}"
    if actor.user_id is not None:
        return f"user:{actor.user_id}"
    if actor.admin is not None:
        return f"admin:{actor.admin.username}"
    raise ShopError("This identity cannot own a wallet", status_code=400)


async def ensure_wallet(
    db: AsyncSession,
    actor: AgentActor,
    *,
    settings: ShopSettings,
    telegram_id: int | None = None,
    create: bool = True,
) -> ShopWallet:
    key = wallet_key_for(actor, telegram_id)
    wallet = (await db.execute(select(ShopWallet).where(ShopWallet.owner_key == key))).scalar_one_or_none()
    if wallet is not None:
        actor.wallet = wallet
        return wallet
    if not create:
        raise ShopError("Wallet not found", status_code=404)

    tier = (
        actor.tier.value
        if actor.tier in (AgentTier.RESELLER, AgentTier.ADMIN, AgentTier.OWNER)
        else AgentTier.USER.value
    )
    wallet = ShopWallet(
        owner_key=key,
        admin_id=actor.admin_id,
        user_id=actor.user_id,
        telegram_id=telegram_id or actor.telegram_id,
        tier=tier,
        currency=settings.currency,
    )
    db.add(wallet)
    await db.flush()
    actor.wallet = wallet
    actor.wallet_key = key
    return wallet


def checkout_telegram_id(actor: AgentActor, requested: int | None) -> int | None:
    """The wallet of a checkout always belongs to the authenticated identity.

    ``telegram_id`` in a payload is only ever a confirmation of the caller's own id; accepting an
    arbitrary one would let any signed-in customer spend (or top up) someone else's wallet.
    """
    if requested is None:
        return actor.telegram_id
    if actor.telegram_id is None:
        raise ShopError("A Telegram id cannot be chosen for this session", status_code=403)
    if int(requested) != int(actor.telegram_id):
        raise ShopError("This Telegram account does not belong to you", status_code=403)
    return int(actor.telegram_id)


def wallet_view(wallet: ShopWallet) -> WalletResponse:
    available = int(wallet.balance) - int(wallet.held)
    return WalletResponse(
        id=wallet.id,
        owner_key=wallet.owner_key,
        tier=wallet.tier,
        balance=int(wallet.balance),
        held=int(wallet.held),
        available=max(available, 0),
        currency=wallet.currency,
        blocked=bool(wallet.blocked),
        total_spent=int(wallet.total_spent),
        total_topup=int(wallet.total_topup),
        updated_at=wallet.updated_at,
    )


async def _record_transaction(
    db: AsyncSession,
    wallet: ShopWallet,
    *,
    kind: WalletTransactionKind,
    amount: int,
    reference: str | None = None,
    description: str | None = None,
    created_by: str | None = None,
) -> None:
    await db.flush()
    await db.refresh(wallet)
    db.add(
        ShopWalletTransaction(
            wallet_id=wallet.id,
            kind=kind.value,
            amount=int(amount),
            balance_after=int(wallet.balance),
            reference=reference,
            description=description,
            created_by=created_by,
        )
    )


async def hold_funds(db: AsyncSession, wallet: ShopWallet, amount: int) -> None:
    if amount <= 0:
        return
    result = await db.execute(
        update(ShopWallet)
        .where(
            ShopWallet.id == wallet.id,
            (ShopWallet.balance - ShopWallet.held) >= amount,
            ShopWallet.blocked.is_(False),
        )
        .values(held=ShopWallet.held + amount)
    )
    if result.rowcount != 1:
        raise ShopError("Insufficient wallet balance", status_code=402)
    await _record_transaction(
        db, wallet, kind=WalletTransactionKind.HOLD, amount=-amount, description="order reservation"
    )


async def release_funds(db: AsyncSession, wallet: ShopWallet, amount: int, *, reason: str) -> None:
    if amount <= 0:
        return
    await db.execute(
        update(ShopWallet)
        .where(ShopWallet.id == wallet.id, ShopWallet.held >= amount)
        .values(held=ShopWallet.held - amount)
    )
    await _record_transaction(db, wallet, kind=WalletTransactionKind.RELEASE, amount=0, description=reason)


async def settle_funds(db: AsyncSession, wallet: ShopWallet, amount: int, *, reference: str) -> None:
    if amount <= 0:
        return
    result = await db.execute(
        update(ShopWallet)
        .where(ShopWallet.id == wallet.id, ShopWallet.held >= amount, ShopWallet.balance >= amount)
        .values(
            held=ShopWallet.held - amount,
            balance=ShopWallet.balance - amount,
            total_spent=ShopWallet.total_spent + amount,
        )
    )
    if result.rowcount != 1:
        raise ShopError("Reserved funds are no longer available", status_code=409)
    await _record_transaction(
        db,
        wallet,
        kind=WalletTransactionKind.PURCHASE,
        amount=-amount,
        reference=reference,
        description="order fulfilled",
    )


async def credit_wallet(
    db: AsyncSession,
    wallet: ShopWallet,
    amount: int,
    *,
    kind: WalletTransactionKind,
    reference: str | None = None,
    description: str | None = None,
    created_by: str | None = None,
    count_topup: bool = False,
) -> None:
    if amount == 0:
        return
    values: dict[str, Any] = {"balance": ShopWallet.balance + amount}
    if count_topup and amount > 0:
        values["total_topup"] = ShopWallet.total_topup + amount
    await db.execute(update(ShopWallet).where(ShopWallet.id == wallet.id).values(**values))
    await _record_transaction(
        db,
        wallet,
        kind=kind,
        amount=amount,
        reference=reference,
        description=description,
        created_by=created_by,
    )


# ---------------------------------------------------------------------------
# Fraud
# ---------------------------------------------------------------------------


async def record_signal(
    db: AsyncSession,
    *,
    subject_key: str,
    signal: str,
    severity: int,
    details: dict[str, Any] | None = None,
    order_id: int | None = None,
    payment_id: int | None = None,
) -> ShopFraudSignal:
    row = ShopFraudSignal(
        subject_key=subject_key[:128],
        signal=signal[:64],
        severity=max(0, min(int(severity), 100)),
        details=details,
        order_id=order_id,
        payment_id=payment_id,
    )
    db.add(row)
    return row


async def score_order(db: AsyncSession, wallet: ShopWallet, settings: ShopSettings) -> tuple[int, list[str]]:
    reasons: list[str] = []
    score = 0
    if not settings.fraud.enabled:
        return 0, reasons

    now = _utcnow()
    if wallet.blocked:
        score += 100
        reasons.append("wallet_blocked")

    hour_ago = now - td(hours=1)
    day_ago = now - td(days=1)
    orders_hour = (
        await db.execute(
            select(func.count(ShopOrder.id)).where(ShopOrder.wallet_id == wallet.id, ShopOrder.created_at >= hour_ago)
        )
    ).scalar() or 0
    if orders_hour >= settings.fraud.max_orders_per_hour:
        score += 45
        reasons.append("too_many_orders_per_hour")

    orders_day = (
        await db.execute(
            select(func.count(ShopOrder.id)).where(ShopOrder.wallet_id == wallet.id, ShopOrder.created_at >= day_ago)
        )
    ).scalar() or 0
    if orders_day >= 10:
        score += 15
        reasons.append("many_orders_per_day")

    failed_payments = (
        await db.execute(
            select(func.count(ShopPayment.id)).where(
                ShopPayment.wallet_id == wallet.id,
                ShopPayment.status == PaymentStatus.REJECTED.value,
                ShopPayment.created_at >= day_ago,
            )
        )
    ).scalar() or 0
    if failed_payments >= 2:
        score += 25
        reasons.append("rejected_payments")

    return min(score, 100), reasons


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


def _plan_visible(plan: ShopPlan, tier: str) -> bool:
    return plan.enabled and TIER_ORDER.get(tier, 0) >= TIER_ORDER.get(plan.min_tier, 0)


async def list_plans(db: AsyncSession, actor: AgentActor, *, include_disabled: bool = False) -> PlansResponse:
    rows = (await db.execute(select(ShopPlan).order_by(ShopPlan.sort_order, ShopPlan.id))).scalars().all()
    if not include_disabled:
        rows = [plan for plan in rows if _plan_visible(plan, actor.tier.value)]
    return PlansResponse(
        plans=[PlanResponse.model_validate(plan) for plan in rows],
        total=len(rows),
    )


async def create_plan(db: AsyncSession, actor: AgentActor, payload: PlanCreate) -> PlanResponse:
    exists = (await db.execute(select(ShopPlan).where(ShopPlan.name == payload.name))).scalar_one_or_none()
    if exists is not None:
        raise ShopError("A plan with this name already exists", status_code=409)
    plan = ShopPlan(**payload.model_dump(), owner_admin_id=actor.admin_id)
    db.add(plan)
    await db.commit()
    await db.refresh(plan)
    return PlanResponse.model_validate(plan)


async def modify_plan(db: AsyncSession, plan_id: int, payload: PlanModify) -> PlanResponse:
    plan = (await db.execute(select(ShopPlan).where(ShopPlan.id == plan_id))).scalar_one_or_none()
    if plan is None:
        raise ShopError("Plan not found", status_code=404)
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(plan, key, value)
    await db.commit()
    await db.refresh(plan)
    return PlanResponse.model_validate(plan)


async def delete_plan(db: AsyncSession, plan_id: int) -> None:
    plan = (await db.execute(select(ShopPlan).where(ShopPlan.id == plan_id))).scalar_one_or_none()
    if plan is None:
        raise ShopError("Plan not found", status_code=404)
    plan.enabled = False
    await db.commit()


# ---------------------------------------------------------------------------
# Discounts
# ---------------------------------------------------------------------------


async def validate_discount(
    db: AsyncSession, code: str | None, wallet: ShopWallet, amount: int
) -> tuple[ShopDiscountCode | None, int]:
    if not code:
        return None, 0
    discount = (
        await db.execute(select(ShopDiscountCode).where(ShopDiscountCode.code == code.strip().upper()))
    ).scalar_one_or_none()
    if discount is None or not discount.enabled:
        raise ShopError("Discount code is not valid", status_code=404)
    if discount.expires_at is not None:
        expires_at = discount.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= _utcnow():
            raise ShopError("Discount code has expired", status_code=410)
    if discount.max_uses is not None and discount.uses >= discount.max_uses:
        raise ShopError("Discount code usage limit reached", status_code=409)

    used_by_wallet = (
        await db.execute(
            select(func.count(ShopOrder.id)).where(
                ShopOrder.wallet_id == wallet.id,
                ShopOrder.discount_code == discount.code,
                ShopOrder.status != OrderStatus.CANCELLED.value,
            )
        )
    ).scalar() or 0
    if used_by_wallet >= discount.per_wallet_limit:
        raise ShopError("Discount code already used by this account", status_code=409)

    discount_amount = 0
    if discount.percent:
        discount_amount += amount * discount.percent // 100
    if discount.amount:
        discount_amount += discount.amount
    return discount, min(max(discount_amount, 0), amount)


async def create_discount(db: AsyncSession, payload: DiscountCodeCreate) -> ShopDiscountCode:
    exists = (
        await db.execute(select(ShopDiscountCode).where(ShopDiscountCode.code == payload.code))
    ).scalar_one_or_none()
    if exists is not None:
        raise ShopError("Discount code already exists", status_code=409)
    row = ShopDiscountCode(**payload.model_dump())
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


# ---------------------------------------------------------------------------
# Payments (topups and manual receipts)
# ---------------------------------------------------------------------------


def _receipt_hash(method: str, reference: str) -> str:
    return hashlib.sha256(f"{method.strip().lower()}|{reference.strip()}".encode()).hexdigest()


async def submit_topup(
    db: AsyncSession, actor: AgentActor, payload: TopupRequest, *, settings: ShopSettings
) -> PaymentResponse:
    if not settings.enable:
        raise ShopError("Shop is disabled", status_code=403)
    if payload.amount < settings.min_topup or payload.amount > settings.max_topup:
        raise ShopError(f"Topup amount must be between {settings.min_topup} and {settings.max_topup}", status_code=400)
    wallet = await ensure_wallet(
        db, actor, settings=settings, telegram_id=checkout_telegram_id(actor, payload.telegram_id)
    )
    if wallet.blocked:
        raise ShopError("This wallet is blocked", status_code=403)

    reference = (payload.reference or "").strip()
    if len(reference) < 3:
        raise ShopError("A payment reference is required", status_code=400)

    digest = _receipt_hash(payload.method, reference)
    duplicate = (await db.execute(select(ShopPayment).where(ShopPayment.receipt_hash == digest))).scalar_one_or_none()
    if duplicate is not None and settings.fraud.block_duplicate_receipt:
        await record_signal(
            db,
            subject_key=wallet.owner_key,
            signal="duplicate_receipt",
            severity=80,
            details={"reference": reference[:64], "existing_payment": duplicate.id},
            payment_id=duplicate.id,
        )
        await db.commit()
        raise ShopError("This receipt was already submitted", status_code=409)

    day_ago = _utcnow() - td(days=1)
    recent_topups = (
        await db.execute(
            select(func.count(ShopPayment.id)).where(
                ShopPayment.wallet_id == wallet.id,
                ShopPayment.kind == "topup",
                ShopPayment.created_at >= day_ago,
            )
        )
    ).scalar() or 0
    if recent_topups >= settings.fraud.max_topups_per_day:
        await record_signal(
            db,
            subject_key=wallet.owner_key,
            signal="too_many_topups",
            severity=60,
            details={"count": int(recent_topups)},
        )

    payment = ShopPayment(
        wallet_id=wallet.id,
        kind="topup",
        method=payload.method,
        amount=payload.amount,
        reference=reference,
        note=payload.note,
        receipt_hash=digest,
        status=PaymentStatus.PENDING.value,
    )
    db.add(payment)
    await db.commit()
    await db.refresh(payment)
    return PaymentResponse.model_validate(payment)


async def submit_order_receipt(
    db: AsyncSession, actor: AgentActor, payload: PaymentSubmit, *, settings: ShopSettings
) -> PaymentResponse:
    if not settings.enable:
        raise ShopError("Shop is disabled", status_code=403)
    if not payload.order_no:
        raise ShopError("order_no is required", status_code=400)
    order = (await db.execute(select(ShopOrder).where(ShopOrder.order_no == payload.order_no))).scalar_one_or_none()
    if order is None:
        raise ShopError("Order not found", status_code=404)
    wallet = await ensure_wallet(db, actor, settings=settings)
    if order.wallet_id != wallet.id and not actor.is_owner:
        raise ShopError("Order not found", status_code=404)
    if order.status not in (OrderStatus.PENDING_APPROVAL.value, OrderStatus.PAID.value):
        raise ShopError("This order cannot accept a payment", status_code=409)

    digest = _receipt_hash(payload.method, payload.reference)
    duplicate = (await db.execute(select(ShopPayment).where(ShopPayment.receipt_hash == digest))).scalar_one_or_none()
    if duplicate is not None and settings.fraud.block_duplicate_receipt:
        await record_signal(
            db,
            subject_key=wallet.owner_key,
            signal="duplicate_receipt",
            severity=85,
            details={"order_id": order.id, "existing_payment": duplicate.id},
            order_id=order.id,
        )
        await db.commit()
        raise ShopError("This receipt was already submitted", status_code=409)

    payment = ShopPayment(
        order_id=order.id,
        wallet_id=wallet.id,
        kind="order",
        method=payload.method,
        amount=payload.amount or order.final_amount,
        reference=payload.reference,
        note=payload.note,
        receipt_hash=digest,
        status=PaymentStatus.PENDING.value,
    )
    db.add(payment)
    await db.commit()
    await db.refresh(payment)
    return PaymentResponse.model_validate(payment)


async def _apply_payment_approval(
    db: AsyncSession, payment: ShopPayment, reviewer: AgentActor, *, settings: ShopSettings
) -> None:
    if payment.kind == "topup" and payment.wallet_id is not None:
        wallet = (await db.execute(select(ShopWallet).where(ShopWallet.id == payment.wallet_id))).scalar_one()
        await credit_wallet(
            db,
            wallet,
            int(payment.amount),
            kind=WalletTransactionKind.TOPUP,
            reference=payment.reference,
            description="topup approved",
            created_by=reviewer.username or "system",
            count_topup=True,
        )
        await db.commit()
        return

    if payment.order_id is not None:
        order = (await db.execute(select(ShopOrder).where(ShopOrder.id == payment.order_id))).scalar_one()
        if order.status == OrderStatus.PENDING_APPROVAL.value:
            order.approved_by = reviewer.admin_id
            order.status = OrderStatus.PAID.value
            await db.commit()
        if settings.auto_fulfill:
            await fulfill_order(db, order, settings=settings)


async def review_payment(
    db: AsyncSession,
    payment_id: int,
    reviewer: AgentActor,
    *,
    approve: bool,
    reason: str | None,
    settings: ShopSettings | None = None,
) -> PaymentResponse:
    settings = settings or await shop_settings()
    payment = (await db.execute(select(ShopPayment).where(ShopPayment.id == payment_id))).scalar_one_or_none()
    if payment is None:
        raise ShopError("Payment not found", status_code=404)
    if payment.status != PaymentStatus.PENDING.value:
        raise ShopError("Payment was already reviewed", status_code=409)

    payment.reviewed_by = reviewer.admin_id
    payment.reviewed_at = _utcnow()
    if approve:
        payment.status = PaymentStatus.APPROVED.value
        await _apply_payment_approval(db, payment, reviewer, settings=settings)
    else:
        payment.status = PaymentStatus.REJECTED.value
        payment.reject_reason = reason or "rejected by admin"
        if payment.wallet_id is not None:
            wallet = (await db.execute(select(ShopWallet).where(ShopWallet.id == payment.wallet_id))).scalar_one()
            await record_signal(
                db,
                subject_key=wallet.owner_key,
                signal="payment_rejected",
                severity=30,
                details={"payment_id": payment.id, "reason": reason},
                payment_id=payment.id,
            )
    await db.commit()
    await db.refresh(payment)
    return PaymentResponse.model_validate(payment)


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------


async def _order_response(db: AsyncSession, order: ShopOrder) -> OrderResponse:
    response = OrderResponse.model_validate(order)
    plan = (
        (await db.execute(select(ShopPlan).where(ShopPlan.id == order.plan_id))).scalar_one_or_none()
        if order.plan_id
        else None
    )
    response.currency = (order.plan_snapshot or {}).get("currency") or (plan.currency if plan else "IRT")
    return response


def _order_number() -> str:
    return "PG" + dt.now(UTC).strftime("%y%m%d") + secrets.token_hex(3).upper()


async def create_order(
    db: AsyncSession,
    actor: AgentActor,
    payload: OrderCreate,
    *,
    settings: ShopSettings | None = None,
) -> tuple[OrderResponse, WalletResponse]:
    settings = settings or await shop_settings()
    if not settings.enable:
        raise ShopError("Shop is disabled", status_code=403)

    plan = (await db.execute(select(ShopPlan).where(ShopPlan.id == payload.plan_id))).scalar_one_or_none()
    if plan is None or not plan.enabled:
        raise ShopError("Plan not found", status_code=404)

    wallet = await ensure_wallet(
        db, actor, settings=settings, telegram_id=checkout_telegram_id(actor, payload.telegram_id)
    )

    if payload.idempotency_key:
        existing = (
            await db.execute(select(ShopOrder).where(ShopOrder.idempotency_key == payload.idempotency_key))
        ).scalar_one_or_none()
        if existing is not None:
            # Replaying someone else's key must not reveal their order or their balance.
            if existing.wallet_id != wallet.id:
                raise ShopError("This idempotency key belongs to another wallet", status_code=409)
            return await _order_response(db, existing), wallet_view(wallet)

    if wallet.blocked:
        raise ShopError("This wallet is blocked", status_code=403)
    if TIER_ORDER.get(wallet.tier, 0) < TIER_ORDER.get(plan.min_tier, 0):
        raise ShopError("This plan needs a higher account tier", status_code=403)

    amount = int(plan.price)
    discount, discount_amount = await validate_discount(db, payload.discount_code, wallet, amount)
    final_amount = max(amount - discount_amount, 0)

    fraud_score, reasons = await score_order(db, wallet, settings)
    require_review = settings.require_admin_approval or fraud_score >= settings.fraud.approval_threshold
    if wallet.blocked and settings.fraud.block_wallet_on_high_risk:
        require_review = True

    order = ShopOrder(
        order_no=_order_number(),
        wallet_id=wallet.id,
        plan_id=plan.id,
        telegram_id=wallet.telegram_id,
        username=payload.username,
        plan_snapshot={
            "name": plan.name,
            "price": plan.price,
            "currency": plan.currency,
            "duration_days": plan.duration_days,
            "data_limit": plan.data_limit,
            "hwid_limit": plan.hwid_limit,
            "group_ids": plan.group_ids,
            "user_template_id": plan.user_template_id,
            "note": payload.note,
        },
        amount=amount,
        discount_code=discount.code if discount else None,
        discount_amount=discount_amount,
        final_amount=final_amount,
        status=OrderStatus.PENDING_APPROVAL.value,
        idempotency_key=payload.idempotency_key,
        fraud_score=fraud_score,
        review_reason=", ".join(reasons) or None,
        approved_by=actor.admin_id if not require_review else None,
    )
    try:
        await hold_funds(db, wallet, final_amount)
    except ShopError:
        await db.rollback()
        raise

    db.add(order)
    await db.flush()

    if discount is not None:
        discount.uses += 1

    if fraud_score > 0:
        for reason in reasons:
            await record_signal(
                db,
                subject_key=wallet.owner_key,
                signal=reason,
                severity=fraud_score,
                details={"plan_id": plan.id, "amount": amount},
                order_id=order.id,
            )

    if require_review:
        await db.commit()
        await db.refresh(order)
        return await _order_response(db, order), wallet_view(wallet)

    order.status = OrderStatus.PAID.value
    await db.commit()
    await db.refresh(order)

    if settings.auto_fulfill:
        order = await fulfill_order(db, order, settings=settings)
    await db.refresh(wallet)
    return await _order_response(db, order), wallet_view(wallet)


async def _fulfilling_admin(db: AsyncSession, plan_snapshot: dict[str, Any] | None) -> Admin:
    owner_hint = (plan_snapshot or {}).get("owner_admin_id")
    query = select(Admin).options(selectinload(Admin.role)).join(AdminRole, Admin.role_id == AdminRole.id)
    if owner_hint:
        admin = (await db.execute(query.where(Admin.id == owner_hint))).scalar_one_or_none()
        if admin is not None:
            return admin
    admin = (
        await db.execute(query.where(AdminRole.is_owner.is_(True)).order_by(Admin.id).limit(1))
    ).scalar_one_or_none()
    if admin is None:
        raise ShopError("No owner account exists to create the user", status_code=409)
    return admin


async def _unique_username(db: AsyncSession, base: str) -> str:
    from app.db.models import User

    candidate = base
    for attempt in range(6):
        exists = (await db.execute(select(User.id).where(User.username == candidate))).scalar_one_or_none()
        if exists is None:
            return candidate
        candidate = f"{base}{secrets.token_hex(2)}" if attempt else f"{base}_{secrets.token_hex(2)}"
    return f"{base}{secrets.token_hex(4)}"


async def fulfill_order(db: AsyncSession, order: ShopOrder, *, settings: ShopSettings | None = None) -> ShopOrder:
    settings = settings or await shop_settings()
    if order.status == OrderStatus.FULFILLED.value:
        return order
    if order.status not in (OrderStatus.PAID.value, OrderStatus.PENDING_APPROVAL.value):
        raise ShopError("Order cannot be fulfilled in its current state", status_code=409)

    wallet = (await db.execute(select(ShopWallet).where(ShopWallet.id == order.wallet_id))).scalar_one()
    snapshot = order.plan_snapshot or {}
    operation = UserOperation(OperatorType.SYSTEM)

    try:
        db_admin = await _fulfilling_admin(db, snapshot)
        admin_details = build_admin_details(db_admin)
        username = await _unique_username(db, order.username or f"u{secrets.token_hex(4)}")

        if snapshot.get("user_template_id"):
            new_user = await operation.create_user_from_template(
                db,
                CreateUserFromTemplate(username=username, user_template_id=snapshot["user_template_id"]),
                admin_details,
            )
        else:
            expire = (
                _utcnow() + td(days=int(snapshot.get("duration_days") or 30))
                if snapshot.get("duration_days") is not None
                else None
            )
            new_user = await operation.create_user(
                db,
                UserCreate(
                    username=username,
                    data_limit=snapshot.get("data_limit"),
                    expire=expire,
                    hwid_limit=snapshot.get("hwid_limit"),
                    group_ids=snapshot.get("group_ids") or [],
                    note=f"shop order {order.order_no}",
                ),
                admin_details,
                skip_role_limits=True,
            )
    except Exception as exc:
        await db.rollback()
        # After a rollback every loaded row is expired, so reload both before touching them
        order = (await db.execute(select(ShopOrder).where(ShopOrder.id == order.id))).scalar_one()
        wallet = (await db.execute(select(ShopWallet).where(ShopWallet.id == order.wallet_id))).scalar_one()
        order.status = OrderStatus.FAILED.value
        order.review_reason = f"fulfillment failed: {exc}"[:500]
        await release_funds(db, wallet, int(order.final_amount), reason="fulfillment failed")
        await db.commit()
        logger.warning(f"Order {order.order_no} fulfillment failed: {exc}")
        raise ShopError(f"Could not create the user: {exc}", status_code=409) from exc

    await settle_funds(db, wallet, int(order.final_amount), reference=order.order_no)
    order.status = OrderStatus.FULFILLED.value
    order.username = new_user.username
    order.fulfilled_user_id = new_user.id
    if wallet.user_id is None and order.telegram_id and new_user.id:
        wallet.user_id = new_user.id
    await db.commit()
    await db.refresh(order)
    return order


async def approve_order(
    db: AsyncSession,
    reviewer: AgentActor,
    order_no: str,
    *,
    settings: ShopSettings | None = None,
) -> OrderResponse:
    settings = settings or await shop_settings()
    order = (await db.execute(select(ShopOrder).where(ShopOrder.order_no == order_no))).scalar_one_or_none()
    if order is None:
        raise ShopError("Order not found", status_code=404)
    if order.status != OrderStatus.PENDING_APPROVAL.value:
        raise ShopError("Order is not waiting for approval", status_code=409)
    order.approved_by = reviewer.admin_id
    order.status = OrderStatus.PAID.value
    await db.commit()
    await db.refresh(order)
    if settings.auto_fulfill:
        order = await fulfill_order(db, order, settings=settings)
    return await _order_response(db, order)


async def cancel_order(db: AsyncSession, actor: AgentActor, order_no: str) -> OrderResponse:
    order = (await db.execute(select(ShopOrder).where(ShopOrder.order_no == order_no))).scalar_one_or_none()
    if order is None:
        raise ShopError("Order not found", status_code=404)
    wallet = (await db.execute(select(ShopWallet).where(ShopWallet.id == order.wallet_id))).scalar_one()
    if not actor.is_owner and actor.wallet_key != wallet.owner_key:
        raise ShopError("Order not found", status_code=404)
    if order.status not in (OrderStatus.PENDING_APPROVAL.value, OrderStatus.PAID.value):
        raise ShopError("Order cannot be cancelled", status_code=409)
    await release_funds(db, wallet, int(order.final_amount), reason=f"order {order.order_no} cancelled")
    order.status = OrderStatus.CANCELLED.value
    await db.commit()
    await db.refresh(order)
    return await _order_response(db, order)


async def refund_order(db: AsyncSession, reviewer: AgentActor, order_no: str, reason: str | None) -> OrderResponse:
    order = (await db.execute(select(ShopOrder).where(ShopOrder.order_no == order_no))).scalar_one_or_none()
    if order is None:
        raise ShopError("Order not found", status_code=404)
    if order.status not in (OrderStatus.FULFILLED.value, OrderStatus.PAID.value):
        raise ShopError("Only paid orders can be refunded", status_code=409)
    wallet = (await db.execute(select(ShopWallet).where(ShopWallet.id == order.wallet_id))).scalar_one()
    if order.status == OrderStatus.PAID.value:
        # Nothing was charged yet: the money is only reserved, so refunding means releasing it.
        await release_funds(db, wallet, int(order.final_amount), reason=reason or "order refunded")
    else:
        await credit_wallet(
            db,
            wallet,
            int(order.final_amount),
            kind=WalletTransactionKind.REFUND,
            reference=order.order_no,
            description=reason or "order refunded",
            created_by=reviewer.username or "system",
        )
    order.status = OrderStatus.REFUNDED.value
    order.review_reason = reason or order.review_reason
    await record_signal(
        db,
        subject_key=wallet.owner_key,
        signal="order_refunded",
        severity=20,
        details={"order": order.order_no, "reason": reason},
        order_id=order.id,
    )
    await db.commit()
    await db.refresh(order)
    return await _order_response(db, order)


async def list_orders(
    db: AsyncSession,
    actor: AgentActor,
    *,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[OrderResponse], int]:
    query = select(ShopOrder).order_by(ShopOrder.id.desc())
    if not actor.is_owner:
        wallet_key = actor.wallet_key or (actor.wallet.owner_key if actor.wallet else None)
        if wallet_key is None:
            return [], 0
        wallet = (await db.execute(select(ShopWallet).where(ShopWallet.owner_key == wallet_key))).scalar_one_or_none()
        if wallet is None:
            return [], 0
        query = query.where(ShopOrder.wallet_id == wallet.id)
    if status:
        query = query.where(ShopOrder.status == status)
    total = (await db.execute(select(func.count()).select_from(query.subquery()))).scalar() or 0
    rows = (await db.execute(query.limit(min(limit, 200)).offset(offset))).scalars().all()
    return [await _order_response(db, order) for order in rows], int(total)


async def list_wallet_transactions(
    db: AsyncSession, actor: AgentActor, *, limit: int = 50
) -> list[WalletTransactionResponse]:
    wallet = await ensure_wallet(db, actor, settings=await shop_settings(), create=False)
    rows = (
        (
            await db.execute(
                select(ShopWalletTransaction)
                .where(ShopWalletTransaction.wallet_id == wallet.id)
                .order_by(ShopWalletTransaction.id.desc())
                .limit(min(limit, 200))
            )
        )
        .scalars()
        .all()
    )
    return [WalletTransactionResponse.model_validate(row) for row in rows]


async def adjust_wallet(
    db: AsyncSession, reviewer: AgentActor, wallet_id: int, amount: int, description: str | None
) -> WalletResponse:
    if amount == 0:
        raise ShopError("Adjustment amount cannot be zero", status_code=400)
    wallet = (await db.execute(select(ShopWallet).where(ShopWallet.id == wallet_id))).scalar_one_or_none()
    if wallet is None:
        raise ShopError("Wallet not found", status_code=404)
    if amount < 0 and int(wallet.balance) + amount < int(wallet.held):
        raise ShopError("Adjustment would make the balance negative", status_code=409)
    await credit_wallet(
        db,
        wallet,
        amount,
        kind=WalletTransactionKind.ADJUST,
        description=description or "manual adjustment",
        created_by=reviewer.username or "system",
    )
    await db.commit()
    await db.refresh(wallet)
    return wallet_view(wallet)


async def summary(db: AsyncSession, settings: ShopSettings) -> ShopSummaryResponse:
    orders_total = (await db.execute(select(func.count(ShopOrder.id)))).scalar() or 0
    by_status_rows = (
        await db.execute(select(ShopOrder.status, func.count(ShopOrder.id)).group_by(ShopOrder.status))
    ).all()
    revenue = (
        await db.execute(
            select(func.coalesce(func.sum(ShopOrder.final_amount), 0)).where(
                ShopOrder.status.in_([OrderStatus.FULFILLED.value, OrderStatus.PAID.value])
            )
        )
    ).scalar() or 0
    pending_payments = (
        await db.execute(select(func.count(ShopPayment.id)).where(ShopPayment.status == PaymentStatus.PENDING.value))
    ).scalar() or 0
    wallets = (await db.execute(select(func.count(ShopWallet.id)))).scalar() or 0
    total_balance = (await db.execute(select(func.coalesce(func.sum(ShopWallet.balance), 0)))).scalar() or 0
    fraud_signals = (await db.execute(select(func.count(ShopFraudSignal.id)))).scalar() or 0
    top_plans_rows = (
        await db.execute(
            select(ShopPlan.name, func.count(ShopOrder.id))
            .join(ShopOrder, ShopOrder.plan_id == ShopPlan.id)
            .group_by(ShopPlan.id)
            .order_by(func.count(ShopOrder.id).desc())
            .limit(5)
        )
    ).all()

    return ShopSummaryResponse(
        currency=settings.currency,
        orders_total=int(orders_total),
        orders_by_status={status: int(count) for status, count in by_status_rows},
        revenue=int(revenue),
        pending_payments=int(pending_payments),
        wallets=int(wallets),
        total_balance=int(total_balance),
        fraud_signals=int(fraud_signals),
        top_plans=[{"name": name, "orders": int(count)} for name, count in top_plans_rows],
    )


async def list_fraud_signals(
    db: AsyncSession, *, limit: int = 50, subject_key: str | None = None
) -> list[ShopFraudSignal]:
    query = select(ShopFraudSignal).order_by(ShopFraudSignal.id.desc())
    if subject_key:
        query = query.where(ShopFraudSignal.subject_key == subject_key)
    return list((await db.execute(query.limit(min(limit, 200)))).scalars().all())


async def list_payments(db: AsyncSession, *, status: str | None = None, limit: int = 50) -> list[PaymentResponse]:
    query = select(ShopPayment).order_by(ShopPayment.id.desc())
    if status:
        query = query.where(ShopPayment.status == status)
    rows = (await db.execute(query.limit(min(limit, 200)))).scalars().all()
    return [PaymentResponse.model_validate(row) for row in rows]
