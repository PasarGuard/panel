"""API models for the built-in shop: plans, wallets, orders, payments, discounts and fraud."""

from datetime import datetime as dt
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

CURRENCY_PATTERN = r"^[A-Za-z0-9_]{2,16}$"


class PlanTier(StrEnum):
    USER = "user"
    RESELLER = "reseller"
    ADMIN = "admin"
    OWNER = "owner"


class OrderStatus(StrEnum):
    PENDING_APPROVAL = "pending_approval"
    PAID = "paid"
    FULFILLED = "fulfilled"
    CANCELLED = "cancelled"
    REFUNDED = "refunded"
    FAILED = "failed"


class PaymentStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class WalletTransactionKind(StrEnum):
    TOPUP = "topup"
    PURCHASE = "purchase"
    REFUND = "refund"
    ADJUST = "adjust"
    HOLD = "hold"
    RELEASE = "release"


class PlanBase(BaseModel):
    name: str = Field(max_length=128)
    description: str | None = Field(default=None, max_length=1000)
    price: int = Field(ge=0)
    currency: str = Field(default="IRT", max_length=16)
    duration_days: int = Field(default=30, ge=1, le=3650)
    data_limit: int | None = Field(default=None, ge=0)
    hwid_limit: int | None = Field(default=None, ge=0)
    group_ids: list[int] | None = None
    user_template_id: int | None = None
    min_tier: PlanTier = PlanTier.USER
    enabled: bool = True
    sort_order: int = Field(default=100, ge=0, le=100_000)

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        import re

        if not re.fullmatch(CURRENCY_PATTERN, value or ""):
            raise ValueError("currency must be 2-16 letters, digits or underscore")
        return value.upper()


class PlanCreate(PlanBase):
    pass


class PlanModify(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    description: str | None = Field(default=None, max_length=1000)
    price: int | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, max_length=16)
    duration_days: int | None = Field(default=None, ge=1, le=3650)
    data_limit: int | None = Field(default=None, ge=0)
    hwid_limit: int | None = Field(default=None, ge=0)
    group_ids: list[int] | None = None
    user_template_id: int | None = None
    min_tier: PlanTier | None = None
    enabled: bool | None = None
    sort_order: int | None = Field(default=None, ge=0, le=100_000)


class PlanResponse(PlanBase):
    id: int
    owner_admin_id: int | None = None
    created_at: dt
    updated_at: dt

    model_config = ConfigDict(from_attributes=True)


class PlansResponse(BaseModel):
    plans: list[PlanResponse]
    total: int


class WalletResponse(BaseModel):
    id: int
    owner_key: str
    tier: str
    balance: int
    held: int
    available: int
    currency: str
    blocked: bool
    total_spent: int
    total_topup: int
    updated_at: dt

    model_config = ConfigDict(from_attributes=True)


class WalletTransactionResponse(BaseModel):
    id: int
    kind: str
    amount: int
    balance_after: int
    reference: str | None = None
    description: str | None = None
    created_by: str | None = None
    created_at: dt

    model_config = ConfigDict(from_attributes=True)


class WalletTransactionsResponse(BaseModel):
    transactions: list[WalletTransactionResponse]
    total: int


class TopupRequest(BaseModel):
    amount: int = Field(gt=0)
    method: str = Field(default="card", max_length=24)
    reference: str | None = Field(default=None, max_length=128)
    note: str | None = Field(default=None, max_length=500)
    telegram_id: int | None = None
    # Customers on the shared landing page identify themselves with their subscription token
    landing_token: str | None = Field(default=None, max_length=128)


class OrderCreate(BaseModel):
    plan_id: int
    username: str | None = Field(default=None, max_length=128)
    discount_code: str | None = Field(default=None, max_length=64)
    idempotency_key: str | None = Field(default=None, max_length=128)
    telegram_id: int | None = None
    note: str | None = Field(default=None, max_length=500)
    landing_token: str | None = Field(default=None, max_length=128)


class OrderResponse(BaseModel):
    id: int
    order_no: str
    plan_id: int | None = None
    status: str
    amount: int
    discount_code: str | None = None
    discount_amount: int
    final_amount: int
    currency: str = "IRT"
    fraud_score: int = 0
    review_reason: str | None = None
    username: str | None = None
    fulfilled_user_id: int | None = None
    plan_snapshot: dict[str, Any] | None = None
    created_at: dt
    updated_at: dt

    model_config = ConfigDict(from_attributes=True)


class OrdersResponse(BaseModel):
    orders: list[OrderResponse]
    total: int


class PaymentSubmit(BaseModel):
    method: str = Field(default="card", max_length=24)
    amount: int | None = Field(default=None, gt=0)
    reference: str = Field(min_length=3, max_length=128)
    note: str | None = Field(default=None, max_length=500)
    order_no: str | None = Field(default=None, max_length=32)
    landing_token: str | None = Field(default=None, max_length=128)


class PaymentDecision(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class PaymentResponse(BaseModel):
    id: int
    order_id: int | None = None
    wallet_id: int | None = None
    kind: str
    method: str
    amount: int
    reference: str | None = None
    note: str | None = None
    status: str
    reject_reason: str | None = None
    reviewed_by: int | None = None
    reviewed_at: dt | None = None
    created_at: dt

    model_config = ConfigDict(from_attributes=True)


class PaymentsResponse(BaseModel):
    payments: list[PaymentResponse]
    total: int


class DiscountCodeCreate(BaseModel):
    code: str = Field(min_length=2, max_length=64)
    percent: int = Field(default=0, ge=0, le=100)
    amount: int = Field(default=0, ge=0)
    max_uses: int | None = Field(default=None, ge=1)
    per_wallet_limit: int = Field(default=1, ge=1, le=100)
    expires_at: dt | None = None
    enabled: bool = True

    @field_validator("code")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        code = value.strip().upper()
        if not code.replace("-", "").replace("_", "").isalnum():
            raise ValueError("discount code may only contain letters, digits, dash and underscore")
        return code


class DiscountCodeResponse(BaseModel):
    id: int
    code: str
    percent: int
    amount: int
    max_uses: int | None = None
    uses: int
    per_wallet_limit: int
    expires_at: dt | None = None
    enabled: bool
    created_at: dt

    model_config = ConfigDict(from_attributes=True)


class FraudSignalResponse(BaseModel):
    id: int
    subject_key: str
    order_id: int | None = None
    payment_id: int | None = None
    signal: str
    severity: int
    details: dict[str, Any] | None = None
    created_at: dt

    model_config = ConfigDict(from_attributes=True)


class FraudSignalsResponse(BaseModel):
    signals: list[FraudSignalResponse]
    total: int


class ShopSummaryResponse(BaseModel):
    currency: str
    orders_total: int
    orders_by_status: dict[str, int]
    revenue: int
    pending_payments: int
    wallets: int
    total_balance: int
    fraud_signals: int
    top_plans: list[dict[str, Any]] = Field(default_factory=list)


class ShopCheckoutResult(BaseModel):
    order: OrderResponse
    wallet: WalletResponse
    subscription_url: str | None = None
