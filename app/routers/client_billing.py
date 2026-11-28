"""Disabled-by-default paid checkout routes for end-user accounts.

Provider-specific checkout and payment verification are isolated behind the
PaymentProvider adapter. The selected provider must be configured server-side.
"""

from dataclasses import dataclass
from datetime import UTC, datetime as dt
from typing import Protocol
from urllib.parse import urlparse

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.db.base import begin_immediate_if_sqlite
from app.db.models import (
    ClientAccount,
    ClientBillingOutbox,
    ClientBillingWebhookEvent,
    ClientEntitlement,
    ClientOrder,
    ClientPayment,
    ClientPlan,
)
from app.routers.client_auth import _authenticated_account, _require_web_origin, require_permission
from config import client_auth_settings, client_billing_settings

router = APIRouter(prefix="/api/client", tags=["Client billing"])


@dataclass(frozen=True)
class HostedCheckout:
    url: str
    payment_id: str
    expires_at: dt | None = None


@dataclass(frozen=True)
class VerifiedPayment:
    event_id: str
    payment_id: str
    order_id: str
    amount_minor: int
    currency: str
    status: str


class PaymentProvider(Protocol):
    """Adapter contract; never trust webhook fields before server-side verification."""

    name: str

    async def create_checkout(self, *, order_id: str, amount_minor: int, currency: str,
                              description: str, return_url: str) -> HostedCheckout: ...

    async def verify_webhook(self, *, raw_body: bytes, headers: dict[str, str]) -> tuple[str, str]:
        """Return authenticated (event ID, provider payment ID), or raise ValueError."""
        ...

    async def retrieve_payment(self, payment_id: str, event_id: str) -> VerifiedPayment:
        """Fetch authoritative payment state directly from the provider API."""
        ...


_providers: dict[str, PaymentProvider] = {}


def register_payment_provider(provider: PaymentProvider) -> None:
    """Called only by a separately reviewed provider integration during app setup."""
    name = provider.name.strip().lower()
    if not name or name in _providers:
        raise ValueError("Payment provider name must be unique and non-empty")
    _providers[name] = provider


def payment_provider_is_ready() -> bool:
    """Return true only when billing config and the selected adapter are present."""
    name = client_billing_settings.provider.strip().lower()
    if name == "yookassa" and name not in _providers:
        from app.billing.providers.yookassa import YooKassaProvider

        register_payment_provider(YooKassaProvider())
    return client_billing_settings.provider_configured and bool(name and name in _providers)


def paid_access_configuration_ready() -> bool:
    """Checkout dependencies are configured; this does not read the admin switch."""
    return (
        client_billing_settings.checkout_ready
        and payment_provider_is_ready()
        and client_billing_settings.trusttunnel_ready
        and client_billing_settings.hysteria2_fallback_ready
        and client_auth_settings.provisioning_ready
    )


async def _require_paid_access_ready(db: AsyncSession) -> None:
    from app.billing.feature_flag import is_billing_enabled

    if not paid_access_configuration_ready() or not await is_billing_enabled(db):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Оплата пока выключена или сервер доступа ещё не настроен.",
        )


def _provider_or_503(provider_name: str | None = None) -> PaymentProvider:
    payment_provider_is_ready()
    settings_provider = client_billing_settings.provider.strip().lower()
    if (not client_billing_settings.provider_configured or not settings_provider
            or (provider_name and provider_name.lower() != settings_provider)):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Платёжный сервис пока не настроен.")
    provider = _providers.get(settings_provider)
    if provider is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Платёжный сервис пока не настроен.")
    return provider


async def _account(db: AsyncSession, request: Request, authorization: str | None,
                   planb_session: str | None) -> ClientAccount:
    if planb_session:
        _require_web_origin(request.headers.get("origin"))
    account, _ = await _authenticated_account(
        db, authorization or (f"Bearer {planb_session}" if planb_session else None)
    )
    return account


async def _require_published_plan(db: AsyncSession) -> None:
    code = (await db.execute(
        select(ClientPlan.code).where(ClientPlan.published.is_(True)).limit(1)
    )).scalar_one_or_none()
    if code is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Платные тарифы пока не настроены.")


class CreateOrder(BaseModel):
    plan_code: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")


class AdminPlanUpdate(BaseModel):
    code: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    title: str = Field(min_length=1, max_length=160)
    amount_minor: int = Field(gt=0, le=100_000_000_000)
    currency: str = Field(pattern=r"^[A-Za-z]{3}$")
    duration_days: int = Field(ge=1, le=3660)
    published: bool

    @field_validator("title")
    @classmethod
    def normalize_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Название тарифа обязательно")
        return value

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        return value.upper()


@router.get("/admin/plans")
async def admin_list_plans(
    db: AsyncSession = Depends(get_db),
    _: object = Depends(require_permission("settings", "update")),
):
    plans = (await db.execute(select(ClientPlan).order_by(ClientPlan.code))).scalars().all()
    return {"plans": [{
        "code": plan.code,
        "title": plan.title,
        "amount_minor": plan.amount_minor,
        "currency": plan.currency,
        "duration_days": plan.duration_days,
        "published": plan.published,
    } for plan in plans]}


@router.put("/admin/plans/{plan_code}")
async def admin_update_plan(
    plan_code: str,
    payload: AdminPlanUpdate,
    db: AsyncSession = Depends(get_db),
    _: object = Depends(require_permission("settings", "update")),
):
    if plan_code != payload.code:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Код тарифа не совпадает с адресом запроса.")
    now = dt.now(UTC)
    plan = await db.get(ClientPlan, plan_code, with_for_update=True)
    if plan is None:
        plan = ClientPlan(
            code=payload.code,
            title=payload.title,
            amount_minor=payload.amount_minor,
            currency=payload.currency,
            duration_days=payload.duration_days,
            published=payload.published,
            created_at=now,
            updated_at=now,
        )
        db.add(plan)
    else:
        plan.title = payload.title
        plan.amount_minor = payload.amount_minor
        plan.currency = payload.currency
        plan.duration_days = payload.duration_days
        plan.published = payload.published
        plan.updated_at = now
    await db.commit()
    return {
        "code": plan.code,
        "title": plan.title,
        "amount_minor": plan.amount_minor,
        "currency": plan.currency,
        "duration_days": plan.duration_days,
        "published": plan.published,
    }


async def _mark_checkout_failed(db: AsyncSession, order_id: str) -> None:
    now = dt.now(UTC)
    order = await db.get(ClientOrder, order_id, with_for_update=True)
    if order is None or order.status != "pending":
        await db.rollback()
        return
    order.status = "failed"
    order.updated_at = now
    payment = (await db.execute(
        select(ClientPayment).where(ClientPayment.order_id == order_id).with_for_update()
    )).scalar_one_or_none()
    if payment is not None and payment.status == "pending":
        payment.status = "failed"
        payment.updated_at = now
    entitlement = (await db.execute(
        select(ClientEntitlement).where(ClientEntitlement.order_id == order_id).with_for_update()
    )).scalar_one_or_none()
    if entitlement is not None and entitlement.state == "pending":
        entitlement.state = "failed"
    await db.commit()


@router.get("/plans")
async def list_paid_plans(
    request: Request,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    planb_session: str | None = Cookie(default=None),
):
    await _account(db, request, authorization, planb_session)
    await _require_paid_access_ready(db)
    await _require_published_plan(db)
    plans = (await db.execute(select(ClientPlan).where(ClientPlan.published.is_(True)).order_by(ClientPlan.code))).scalars()
    return {"plans": [{
        "code": plan.code,
        "title": plan.title,
        "amount_minor": plan.amount_minor,
        "currency": plan.currency,
        "duration_days": plan.duration_days,
    } for plan in plans]}


@router.post("/orders", status_code=status.HTTP_201_CREATED)
async def create_paid_order(
    payload: CreateOrder,
    request: Request,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    planb_session: str | None = Cookie(default=None),
):
    account = await _account(db, request, authorization, planb_session)
    await _require_paid_access_ready(db)
    provider = _provider_or_503()
    await _require_published_plan(db)
    plan = await db.get(ClientPlan, payload.plan_code, with_for_update=True)
    if plan is None or not plan.published or plan.amount_minor <= 0 or not (1 <= plan.duration_days <= 3660):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тариф недоступен.")
    currency = plan.currency.upper()
    if len(currency) != 3 or not currency.isalpha():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Тариф временно недоступен.")

    now = dt.now(UTC)
    order = ClientOrder(
        account_id=account.id, plan_code=plan.code, amount_minor=plan.amount_minor,
        currency=currency, duration_days=plan.duration_days, created_at=now, updated_at=now,
    )
    db.add(order)
    await db.flush()
    payment = ClientPayment(
        order_id=order.id, provider=provider.name.lower(), amount_minor=order.amount_minor,
        currency=order.currency, created_at=now, updated_at=now,
    )
    db.add(payment)
    entitlement = ClientEntitlement(account_id=account.id, order_id=order.id, plan_code=plan.code, created_at=now)
    db.add(entitlement)
    await db.commit()

    return_url = f"{client_billing_settings.public_base_url.rstrip('/')}/api/client/billing/return"
    try:
        checkout = await provider.create_checkout(
            order_id=order.id, amount_minor=order.amount_minor, currency=order.currency,
            description=plan.title, return_url=return_url,
        )
    except Exception:
        await _mark_checkout_failed(db, order.id)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось открыть оплату. Попробуйте позже.") from None
    parsed = urlparse(checkout.url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or not checkout.payment_id or len(checkout.payment_id) > 160):
        await _mark_checkout_failed(db, order.id)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Платёжный сервис вернул некорректную ссылку.")

    order.checkout_url = checkout.url
    order.checkout_expires_at = checkout.expires_at
    order.updated_at = dt.now(UTC)
    payment.provider_payment_id = checkout.payment_id
    payment.updated_at = dt.now(UTC)
    await db.commit()
    return {"id": order.id, "status": order.status, "checkout_url": order.checkout_url,
            "checkout_expires_at": order.checkout_expires_at}


@router.get("/billing/return", response_class=HTMLResponse)
async def paid_checkout_return():
    # A redirect from the provider is not proof of payment. The authenticated API
    # and verified webhook remain authoritative; clients must refresh their account.
    return HTMLResponse(
        "<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
        "<title>Оплата подписки</title><main style='font:16px system-ui;max-width:36rem;margin:12vh auto;padding:1rem'>"
        "<h1>Платёж принят на проверку</h1><p>Доступ откроется после подтверждения платежа сервером. "
        "Вернитесь в приложение или в личный кабинет и нажмите «Обновить». Повторно платить не нужно.</p>"
        "<p><a href='/#account'>Открыть личный кабинет</a></p></main>",
        status_code=status.HTTP_200_OK,
    )


@router.get("/orders/{order_id}")
async def get_paid_order(
    order_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    planb_session: str | None = Cookie(default=None),
):
    account = await _account(db, request, authorization, planb_session)
    _provider_or_503()
    order = await db.get(ClientOrder, order_id)
    if order is None or order.account_id != account.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден.")
    # Do not return provider identifiers or internal payment verification metadata.
    return {
        "id": order.id,
        "status": order.status,
        "amount_minor": order.amount_minor,
        "currency": order.currency,
        "created_at": order.created_at,
        "checkout_url": order.checkout_url if order.status == "pending" else None,
        "checkout_expires_at": order.checkout_expires_at,
    }


@router.post("/payments/{provider_name}/webhook")
async def paid_payment_webhook(provider_name: str, request: Request, db: AsyncSession = Depends(get_db)):
    provider = _provider_or_503(provider_name)
    raw_body = await request.body()
    if len(raw_body) > 65536:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Webhook payload too large")
    try:
        event_id, payment_id = await provider.verify_webhook(raw_body=raw_body, headers=dict(request.headers))
        verified = await provider.retrieve_payment(payment_id, event_id)
    except Exception:
        # Never log webhook body, signatures, payment details, or credentials.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Webhook verification failed") from None
    if (not event_id or len(event_id) > 160 or not payment_id or len(payment_id) > 160
            or verified.event_id != event_id or verified.payment_id != payment_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Webhook verification failed")

    await begin_immediate_if_sqlite(db)
    duplicate = (await db.execute(select(ClientBillingWebhookEvent.id).where(
        ClientBillingWebhookEvent.provider == provider.name.lower(),
        ClientBillingWebhookEvent.provider_event_id == event_id,
    ))).scalar_one_or_none()
    if duplicate:
        await db.rollback()
        return {"accepted": True, "duplicate": True}

    payment = (await db.execute(select(ClientPayment).where(
        ClientPayment.provider == provider.name.lower(),
        ClientPayment.provider_payment_id == payment_id,
    ).with_for_update())).scalar_one_or_none()
    if payment is None:
        payment = (await db.execute(select(ClientPayment).where(
            ClientPayment.provider == provider.name.lower(),
            ClientPayment.order_id == verified.order_id,
        ).with_for_update())).scalar_one_or_none()
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")
    if payment.provider_payment_id not in (None, payment_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "Payment identity does not match order")
    order = await db.get(ClientOrder, payment.order_id, with_for_update=True)
    if order is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Order not found")
    if (verified.order_id != order.id or verified.amount_minor != order.amount_minor
            or verified.amount_minor != payment.amount_minor
            or verified.currency.upper() != order.currency.upper()
            or verified.currency.upper() != payment.currency.upper()):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Payment does not match order")
    payment.provider_payment_id = payment_id

    now = dt.now(UTC)
    event = ClientBillingWebhookEvent(
        provider=provider.name.lower(), provider_event_id=event_id,
        provider_payment_id=payment_id, outcome="verified", received_at=now,
    )
    db.add(event)
    if verified.status.casefold() == "succeeded":
        if order.status == "pending":
            payment.status = "paid"
            payment.verified_at = now
            payment.updated_at = now
            order.status = "paid"
            order.updated_at = now
            db.add(ClientBillingOutbox(order_id=order.id, created_at=now))
        elif order.status != "paid":
            event.outcome = "late_after_terminal"
    elif verified.status.casefold() == "canceled" and order.status == "pending":
        payment.status = "canceled"
        payment.updated_at = now
        order.status = "canceled"
        order.updated_at = now
        entitlement = (await db.execute(
            select(ClientEntitlement).where(ClientEntitlement.order_id == order.id).with_for_update()
        )).scalar_one_or_none()
        if entitlement is not None and entitlement.state == "pending":
            entitlement.state = "canceled"
        event.outcome = "canceled"
    else:
        # Provider statuses are recorded only as an auditable event. A client redirect
        # or a non-success webhook never grants access.
        event.outcome = "not_paid"
    event.processed_at = now
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {"accepted": True, "duplicate": True}
    return {"accepted": True, "duplicate": False}
