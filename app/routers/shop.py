"""Shop endpoints: plans, wallet, orders, payments, discounts, fraud and reports."""

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import shop as shop_service
from app.agent.shop import ShopError
from app.db import get_db
from app.models.admin import AdminDetails
from app.models.agent import AgentTier
from app.models.shop import (
    DiscountCodeCreate,
    DiscountCodeResponse,
    FraudSignalResponse,
    FraudSignalsResponse,
    OrderCreate,
    OrderResponse,
    OrdersResponse,
    PaymentDecision,
    PaymentResponse,
    PaymentsResponse,
    PaymentSubmit,
    PlanCreate,
    PlanModify,
    PlanResponse,
    PlansResponse,
    ShopCheckoutResult,
    ShopSummaryResponse,
    TopupRequest,
    WalletResponse,
    WalletTransactionsResponse,
)
from app.settings import shop_settings
from app.utils import responses

from .authentication import require_permission
from .dependencies.actor import optional_admin, require_actor

router = APIRouter(tags=["Shop"], prefix="/api/shop", responses={401: responses._401, 403: responses._403})


def _http_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(exc, "status_code", 400), detail=getattr(exc, "message", str(exc)))


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


@router.get("/plans", response_model=PlansResponse)
async def list_plans(
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails | None = Depends(optional_admin),
    landing_token: str | None = Query(default=None, max_length=128),
):
    settings = await shop_settings()
    if not settings.enable and admin is None:
        raise HTTPException(status_code=403, detail="Shop is disabled")
    actor = await require_actor(landing_token, admin, db)
    return await shop_service.list_plans(db, actor, include_disabled=admin is not None and actor.is_owner)


@router.post("/plans", response_model=PlanResponse, status_code=status.HTTP_201_CREATED)
async def create_plan(
    payload: PlanCreate,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("shop", "create")),
):
    try:
        return await shop_service.create_plan(db, await require_actor(None, admin, db), payload)
    except ShopError as exc:
        raise _http_error(exc) from exc


@router.patch("/plans/{plan_id}", response_model=PlanResponse)
async def modify_plan(
    plan_id: int,
    payload: PlanModify,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("shop", "update")),
):
    try:
        return await shop_service.modify_plan(db, plan_id, payload)
    except ShopError as exc:
        raise _http_error(exc) from exc


@router.delete("/plans/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_plan(
    plan_id: int,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("shop", "delete")),
):
    try:
        await shop_service.delete_plan(db, plan_id)
    except ShopError as exc:
        raise _http_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Wallet
# ---------------------------------------------------------------------------


@router.get("/wallet", response_model=WalletResponse)
async def get_wallet(
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails | None = Depends(optional_admin),
    landing_token: str | None = Query(default=None, max_length=128),
):
    settings = await shop_settings()
    actor = await require_actor(landing_token, admin, db)
    try:
        wallet = await shop_service.ensure_wallet(db, actor, settings=settings)
        await db.commit()
        await db.refresh(wallet)
    except ShopError as exc:
        raise _http_error(exc) from exc
    return shop_service.wallet_view(wallet)


@router.post("/wallet/topup", response_model=PaymentResponse, status_code=status.HTTP_201_CREATED)
async def topup_wallet(
    payload: TopupRequest,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails | None = Depends(optional_admin),
):
    settings = await shop_settings()
    actor = await require_actor(payload.landing_token, admin, db)
    try:
        return await shop_service.submit_topup(db, actor, payload, settings=settings)
    except ShopError as exc:
        raise _http_error(exc) from exc


@router.get("/wallet/transactions", response_model=WalletTransactionsResponse)
async def wallet_transactions(
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails | None = Depends(optional_admin),
    landing_token: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=50, ge=1, le=200),
):
    actor = await require_actor(landing_token, admin, db)
    try:
        transactions = await shop_service.list_wallet_transactions(db, actor, limit=limit)
    except ShopError as exc:
        raise _http_error(exc) from exc
    return WalletTransactionsResponse(transactions=transactions, total=len(transactions))


@router.post("/wallet/{wallet_id}/adjust", response_model=WalletResponse)
async def adjust_wallet(
    wallet_id: int,
    amount: int = Query(gt=-1_000_000_000, lt=1_000_000_000),
    description: str | None = Query(default=None, max_length=300),
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("shop", "wallet")),
):
    if amount == 0:
        raise HTTPException(status_code=400, detail="Adjustment amount cannot be zero")
    try:
        return await shop_service.adjust_wallet(
            db, await require_actor(None, admin, db), wallet_id, amount, description
        )
    except ShopError as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------


@router.post("/orders", response_model=ShopCheckoutResult, status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: OrderCreate,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails | None = Depends(optional_admin),
):
    settings = await shop_settings()
    actor = await require_actor(payload.landing_token, admin, db)
    try:
        order, wallet = await shop_service.create_order(db, actor, payload, settings=settings)
    except ShopError as exc:
        raise _http_error(exc) from exc
    subscription_url = None
    if order.fulfilled_user_id is not None:
        from app.db.crud.user import get_user_by_id
        from app.operation import OperatorType
        from app.operation.user import UserOperation

        db_user = await get_user_by_id(db, order.fulfilled_user_id, load_admin=False, load_usage_logs=False)
        if db_user is not None:
            subscription_url = (await UserOperation(OperatorType.SYSTEM).validate_user(db_user)).subscription_url
    return ShopCheckoutResult(order=order, wallet=wallet, subscription_url=subscription_url)


@router.get("/orders", response_model=OrdersResponse)
async def list_orders(
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails | None = Depends(optional_admin),
    landing_token: str | None = Query(default=None, max_length=128),
    order_status: str | None = Query(default=None, alias="status", max_length=24),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    actor = await require_actor(landing_token, admin, db)
    orders, total = await shop_service.list_orders(db, actor, status=order_status, limit=limit, offset=offset)
    return OrdersResponse(orders=orders, total=total)


@router.post("/orders/{order_no}/cancel", response_model=OrderResponse)
async def cancel_order(
    order_no: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails | None = Depends(optional_admin),
    landing_token: str | None = Query(default=None, max_length=128),
):
    actor = await require_actor(landing_token, admin, db)
    try:
        return await shop_service.cancel_order(db, actor, order_no)
    except ShopError as exc:
        raise _http_error(exc) from exc


@router.post("/orders/{order_no}/approve", response_model=OrderResponse)
async def approve_order(
    order_no: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("shop", "approve")),
):
    settings = await shop_settings()
    try:
        return await shop_service.approve_order(db, await require_actor(None, admin, db), order_no, settings=settings)
    except ShopError as exc:
        raise _http_error(exc) from exc


@router.post("/orders/{order_no}/refund", response_model=OrderResponse)
async def refund_order(
    order_no: str,
    payload: PaymentDecision,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("shop", "approve")),
):
    try:
        return await shop_service.refund_order(db, await require_actor(None, admin, db), order_no, payload.reason)
    except ShopError as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------


@router.post("/payments", response_model=PaymentResponse, status_code=status.HTTP_201_CREATED)
async def submit_payment(
    payload: PaymentSubmit,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails | None = Depends(optional_admin),
):
    settings = await shop_settings()
    actor = await require_actor(payload.landing_token, admin, db)
    try:
        return await shop_service.submit_order_receipt(db, actor, payload, settings=settings)
    except ShopError as exc:
        raise _http_error(exc) from exc


@router.get("/payments", response_model=PaymentsResponse)
async def list_payments(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("shop", "read")),
    payment_status: str | None = Query(default=None, alias="status", max_length=16),
    limit: int = Query(default=50, ge=1, le=200),
):
    payments = await shop_service.list_payments(db, status=payment_status, limit=limit)
    return PaymentsResponse(payments=payments, total=len(payments))


@router.post("/payments/{payment_id}/approve", response_model=PaymentResponse)
async def approve_payment(
    payment_id: int,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("shop", "approve")),
):
    settings = await shop_settings()
    try:
        return await shop_service.review_payment(
            db, payment_id, await require_actor(None, admin, db), approve=True, reason=None, settings=settings
        )
    except ShopError as exc:
        raise _http_error(exc) from exc


@router.post("/payments/{payment_id}/reject", response_model=PaymentResponse)
async def reject_payment(
    payment_id: int,
    payload: PaymentDecision,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("shop", "approve")),
):
    settings = await shop_settings()
    try:
        return await shop_service.review_payment(
            db,
            payment_id,
            await require_actor(None, admin, db),
            approve=False,
            reason=payload.reason,
            settings=settings,
        )
    except ShopError as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------------------
# Discounts, fraud, reports
# ---------------------------------------------------------------------------


@router.get("/discounts", response_model=list[DiscountCodeResponse])
async def list_discounts(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("shop", "read")),
):
    from sqlalchemy import select

    from app.db.agent_models import ShopDiscountCode

    rows = (await db.execute(select(ShopDiscountCode).order_by(ShopDiscountCode.id.desc()).limit(200))).scalars().all()
    return [DiscountCodeResponse.model_validate(row) for row in rows]


@router.post("/discounts", response_model=DiscountCodeResponse, status_code=status.HTTP_201_CREATED)
async def create_discount(
    payload: DiscountCodeCreate,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("shop", "create")),
):
    try:
        row = await shop_service.create_discount(db, payload)
    except ShopError as exc:
        raise _http_error(exc) from exc
    return DiscountCodeResponse.model_validate(row)


@router.get("/fraud/signals", response_model=FraudSignalsResponse)
async def fraud_signals(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("shop", "read")),
    subject_key: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=50, ge=1, le=200),
):
    rows = await shop_service.list_fraud_signals(db, limit=limit, subject_key=subject_key)
    return FraudSignalsResponse(signals=[FraudSignalResponse.model_validate(row) for row in rows], total=len(rows))


@router.get("/summary", response_model=ShopSummaryResponse)
async def shop_summary(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("shop", "read")),
):
    return await shop_service.summary(db, await shop_settings())


@router.get("/tiers", response_model=list[str])
async def shop_tiers(_: AdminDetails = Depends(require_permission("shop", "read"))):
    return [tier.value for tier in AgentTier]
