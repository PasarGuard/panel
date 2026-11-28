"""YooKassa hosted redirect checkout.

Webhook payloads are treated as hints. Access is granted only after the payment
is fetched from YooKassa's HTTPS API and its order, amount, currency, and status
match our immutable order snapshot.
"""

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime as dt
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from app.routers.client_billing import HostedCheckout, VerifiedPayment
from config import client_billing_settings

API_BASE = "https://api.yookassa.ru/v3"
ALLOWED_CHECKOUT_HOSTS = {"yoomoney.ru", "yookassa.ru"}
ALLOWED_EVENTS = {"payment.succeeded", "payment.canceled", "payment.waiting_for_capture"}
TIMEOUT_SECONDS = 15


def _minor_to_value(amount_minor: int) -> str:
    return f"{Decimal(amount_minor) / Decimal(100):.2f}"


def _amount_to_minor(value: object) -> int:
    try:
        amount = Decimal(str(value)) * 100
        integral = amount.to_integral_value()
        if amount != integral or integral < 0:
            raise ValueError("Invalid payment amount")
        return int(integral)
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid payment amount") from None


def _read_json(response) -> dict:
    try:
        result = json.loads(response.read(128 * 1024))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("Invalid YooKassa response") from None
    if not isinstance(result, dict):
        raise ValueError("Invalid YooKassa response")
    return result


@dataclass(frozen=True)
class YooKassaProvider:
    name: str = "yookassa"

    def _request(self, path: str, *, method: str = "GET", body: dict | None = None, idempotence_key: str | None = None) -> dict:
        if not path.startswith("/") or ".." in path:
            raise ValueError("Invalid YooKassa API path")
        secret = client_billing_settings.api_secret.get_secret_value()
        shop_id = client_billing_settings.merchant_id.strip()
        if not shop_id or not secret:
            raise ValueError("YooKassa credentials are not configured")

        import base64

        authorization = base64.b64encode(f"{shop_id}:{secret}".encode("utf-8")).decode("ascii")
        headers = {"Accept": "application/json", "Authorization": f"Basic {authorization}"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        if idempotence_key:
            headers["Idempotence-Key"] = idempotence_key
        request = Request(API_BASE + path, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return _read_json(response)
        except (HTTPError, URLError, TimeoutError, OSError):
            # Provider response bodies and request headers can contain sensitive data.
            raise ValueError("YooKassa API request failed") from None

    async def create_checkout(
        self,
        *,
        order_id: str,
        amount_minor: int,
        currency: str,
        description: str,
        return_url: str,
    ) -> HostedCheckout:
        body = {
            "amount": {"value": _minor_to_value(amount_minor), "currency": currency.upper()},
            "capture": True,
            "confirmation": {"type": "redirect", "return_url": return_url},
            "description": f"{description[:96]} · заказ {order_id[:8]}",
            "metadata": {"order_id": order_id},
        }
        result = await asyncio.to_thread(
            self._request, "/payments", method="POST", body=body, idempotence_key=order_id
        )
        confirmation = result.get("confirmation")
        url = confirmation.get("confirmation_url") if isinstance(confirmation, dict) else None
        payment_id = result.get("id")
        expires_at = None
        raw_expiry = result.get("expires_at")
        if isinstance(raw_expiry, str):
            try:
                expires_at = dt.fromisoformat(raw_expiry.replace("Z", "+00:00"))
            except ValueError:
                expires_at = None
        if not isinstance(url, str) or not isinstance(payment_id, str):
            raise ValueError("YooKassa response does not contain a redirect payment")
        parsed = urlparse(url)
        if (parsed.scheme != "https" or not parsed.hostname
                or parsed.hostname.casefold() not in ALLOWED_CHECKOUT_HOSTS
                or parsed.username or parsed.password):
            raise ValueError("YooKassa returned an unsafe redirect URL")
        return HostedCheckout(url=url, payment_id=payment_id, expires_at=expires_at)

    async def verify_webhook(self, *, raw_body: bytes, headers: dict[str, str]) -> tuple[str, str]:
        # YooKassa notifications are not signed with a shared webhook secret.
        # The event body is untrusted; retrieve_payment() is the authority.
        try:
            payload = json.loads(raw_body)
            event = payload.get("event")
            payment = payload.get("object")
            payment_id = payment.get("id") if isinstance(payment, dict) else None
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            raise ValueError("Invalid YooKassa webhook") from None
        if event not in ALLOWED_EVENTS or not isinstance(payment_id, str) or not payment_id or len(payment_id) > 160:
            raise ValueError("Invalid YooKassa webhook")
        # Synthetic stable key for the event class and payment; the status still
        # comes from a fresh API read below, never from this webhook payload.
        return f"{event}:{payment_id}", payment_id

    async def retrieve_payment(self, payment_id: str, event_id: str) -> VerifiedPayment:
        if not payment_id or len(payment_id) > 160:
            raise ValueError("Invalid YooKassa payment ID")
        result = await asyncio.to_thread(self._request, f"/payments/{quote(payment_id, safe='')}")
        metadata = result.get("metadata")
        amount = result.get("amount")
        if not isinstance(metadata, dict) or not isinstance(amount, dict):
            raise ValueError("Incomplete YooKassa payment")
        order_id = metadata.get("order_id")
        currency = amount.get("currency")
        status = result.get("status")
        provider_payment_id = result.get("id")
        if not all(isinstance(value, str) and value for value in (order_id, currency, status, provider_payment_id)):
            raise ValueError("Incomplete YooKassa payment")
        return VerifiedPayment(
            event_id=event_id,
            payment_id=provider_payment_id,
            order_id=order_id,
            amount_minor=_amount_to_minor(amount.get("value")),
            currency=currency.upper(),
            status=status,
        )
