"""API tests for the shop: plans, wallet, card-to-card receipts, orders and refunds."""

from __future__ import annotations

import pytest
from fastapi import status

from app.models.settings import ShopSettings
from tests.api import client
from tests.api.helpers import auth_headers, create_admin, unique_name


def _login(username: str, password: str) -> str:
    response = client.post(
        "/api/admin/token",
        data={"username": username, "password": password, "grant_type": "password"},
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()["access_token"]


@pytest.fixture
def operator_token(access_token: str) -> str:
    admin = create_admin(access_token)
    return _login(admin["username"], admin["password"])


@pytest.fixture
def shop_on(monkeypatch: pytest.MonkeyPatch):
    """Enable the shop with instant, deterministic fulfilment for the API tests."""

    def _apply(**kwargs) -> ShopSettings:
        values = {
            "enable": True,
            "currency": "IRT",
            "require_admin_approval": False,
            "auto_fulfill": False,
        }
        values.update(kwargs)
        settings = ShopSettings(**values)

        async def _get() -> ShopSettings:
            return settings

        monkeypatch.setattr("app.routers.shop.shop_settings", _get)
        monkeypatch.setattr("app.agent.shop.shop_settings", _get)
        return settings

    return _apply


def _create_plan(access_token: str, price: int = 50_000) -> dict:
    response = client.post(
        "/api/shop/plans",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("plan"),
            "description": "پلن تست",
            "price": price,
            "duration_days": 30,
            "data_limit": 50 * 1024**3,
            "hwid_limit": 2,
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    return response.json()


def _wallet(access_token: str) -> dict:
    response = client.get("/api/shop/wallet", headers=auth_headers(access_token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


def _adjust(access_token: str, wallet_id: int, amount: int) -> dict:
    response = client.post(
        f"/api/shop/wallet/{wallet_id}/adjust",
        headers=auth_headers(access_token),
        params={"amount": amount, "description": "test adjustment"},
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


def test_plan_crud_and_operator_permissions(access_token: str, operator_token: str, shop_on) -> None:
    shop_on()

    denied = client.post(
        "/api/shop/plans",
        headers=auth_headers(operator_token),
        json={"name": unique_name("denied_plan"), "price": 10_000},
    )
    assert denied.status_code == status.HTTP_403_FORBIDDEN

    plan = _create_plan(access_token)
    assert plan["price"] == 50_000
    assert plan["currency"] == "IRT"
    assert plan["enabled"] is True

    duplicate = client.post(
        "/api/shop/plans",
        headers=auth_headers(access_token),
        json={"name": plan["name"], "price": 10_000},
    )
    assert duplicate.status_code == status.HTTP_409_CONFLICT

    listed = client.get("/api/shop/plans", headers=auth_headers(access_token))
    assert listed.status_code == status.HTTP_200_OK
    assert plan["id"] in {row["id"] for row in listed.json()["plans"]}

    patched = client.patch(
        f"/api/shop/plans/{plan['id']}",
        headers=auth_headers(access_token),
        json={"price": 60_000, "description": "updated"},
    )
    assert patched.status_code == status.HTTP_200_OK
    assert patched.json()["price"] == 60_000
    assert patched.json()["description"] == "updated"

    deleted = client.delete(f"/api/shop/plans/{plan['id']}", headers=auth_headers(access_token))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT

    after = client.get("/api/shop/plans", headers=auth_headers(access_token)).json()["plans"]
    disabled = next(row for row in after if row["id"] == plan["id"])
    assert disabled["enabled"] is False


def test_shop_disabled_blocks_orders_and_anonymous_listing(access_token: str) -> None:
    plan = _create_plan(access_token)

    anonymous = client.get("/api/shop/plans")
    assert anonymous.status_code == status.HTTP_403_FORBIDDEN

    order = client.post(
        "/api/shop/orders",
        headers=auth_headers(access_token),
        json={"plan_id": plan["id"]},
    )
    assert order.status_code == status.HTTP_403_FORBIDDEN


def test_topup_receipt_requires_admin_approval(access_token: str, operator_token: str, shop_on) -> None:
    shop_on()
    reference = unique_name("receipt")

    created = client.post(
        "/api/shop/wallet/topup",
        headers=auth_headers(access_token),
        json={"amount": 100_000, "method": "card", "reference": reference},
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    payment = created.json()
    assert payment["status"] == "pending"
    assert payment["kind"] == "topup"

    before = _wallet(access_token)
    assert before["balance"] >= 0

    approved = client.post(
        f"/api/shop/payments/{payment['id']}/approve",
        headers=auth_headers(operator_token),
    )
    assert approved.status_code == status.HTTP_200_OK, approved.text
    assert approved.json()["status"] == "approved"

    after = _wallet(access_token)
    assert after["balance"] == before["balance"] + 100_000
    assert after["total_topup"] == before["total_topup"] + 100_000

    transactions = client.get("/api/shop/wallet/transactions", headers=auth_headers(access_token))
    assert transactions.status_code == status.HTTP_200_OK
    latest = transactions.json()["transactions"][0]
    assert latest["kind"] == "topup"
    assert latest["balance_after"] == after["balance"]


def test_duplicate_receipt_is_rejected_and_flagged(access_token: str, shop_on) -> None:
    shop_on()
    reference = unique_name("dup_receipt")

    first = client.post(
        "/api/shop/wallet/topup",
        headers=auth_headers(access_token),
        json={"amount": 20_000, "method": "card", "reference": reference},
    )
    assert first.status_code == status.HTTP_201_CREATED

    duplicate = client.post(
        "/api/shop/wallet/topup",
        headers=auth_headers(access_token),
        json={"amount": 20_000, "method": "card", "reference": reference},
    )
    assert duplicate.status_code == status.HTTP_409_CONFLICT

    signals = client.get(
        "/api/shop/fraud/signals",
        headers=auth_headers(access_token),
        params={"limit": 50},
    )
    assert signals.status_code == status.HTTP_200_OK
    assert "duplicate_receipt" in {signal["signal"] for signal in signals.json()["signals"]}


def test_topup_amount_is_validated(access_token: str, shop_on) -> None:
    shop_on()

    too_small = client.post(
        "/api/shop/wallet/topup",
        headers=auth_headers(access_token),
        json={"amount": 100, "method": "card", "reference": unique_name("small")},
    )
    assert too_small.status_code == status.HTTP_400_BAD_REQUEST

    zero_adjust = client.post(
        f"/api/shop/wallet/{_wallet(access_token)['id']}/adjust",
        headers=auth_headers(access_token),
        params={"amount": 0},
    )
    assert zero_adjust.status_code == status.HTTP_400_BAD_REQUEST


def test_order_blocks_when_the_wallet_is_empty(access_token: str, shop_on) -> None:
    shop_on()
    plan = _create_plan(access_token)
    # A brand-new admin owns a fresh, empty wallet.
    admin = create_admin(access_token, role_id=3)
    fresh_token = _login(admin["username"], admin["password"])
    assert _wallet(fresh_token)["balance"] == 0

    response = client.post(
        "/api/shop/orders",
        headers=auth_headers(fresh_token),
        json={"plan_id": plan["id"]},
    )

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED


def test_order_reserves_funds_and_refund_returns_them(access_token: str, shop_on) -> None:
    shop_on()
    wallet = _adjust(access_token, _wallet(access_token)["id"], 200_000)
    starting_balance = wallet["balance"]
    plan = _create_plan(access_token, price=50_000)
    idempotency_key = unique_name("idem")

    created = client.post(
        "/api/shop/orders",
        headers=auth_headers(access_token),
        json={"plan_id": plan["id"], "idempotency_key": idempotency_key},
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    body = created.json()
    order = body["order"]
    assert order["status"] == "paid"
    assert order["final_amount"] == 50_000
    assert body["wallet"]["held"] == 50_000
    assert body["wallet"]["available"] == wallet["balance"] - 50_000

    repeated = client.post(
        "/api/shop/orders",
        headers=auth_headers(access_token),
        json={"plan_id": plan["id"], "idempotency_key": idempotency_key},
    )
    assert repeated.status_code == status.HTTP_201_CREATED
    assert repeated.json()["order"]["order_no"] == order["order_no"]

    refunded = client.post(
        f"/api/shop/orders/{order['order_no']}/refund",
        headers=auth_headers(access_token),
        json={"reason": "customer asked"},
    )
    assert refunded.status_code == status.HTTP_200_OK, refunded.text
    assert refunded.json()["status"] == "refunded"

    restored = _wallet(access_token)
    assert restored["held"] == 0
    assert restored["balance"] == starting_balance + 50_000

    again = client.post(
        f"/api/shop/orders/{order['order_no']}/refund",
        headers=auth_headers(access_token),
        json={"reason": "twice"},
    )
    assert again.status_code == status.HTTP_409_CONFLICT


def test_order_waiting_for_manual_approval_can_be_approved(access_token: str, operator_token: str, shop_on) -> None:
    shop_on(require_admin_approval=True)
    _adjust(access_token, _wallet(access_token)["id"], 100_000)
    plan = _create_plan(access_token, price=40_000)

    created = client.post(
        "/api/shop/orders",
        headers=auth_headers(access_token),
        json={"plan_id": plan["id"]},
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    order = created.json()["order"]
    assert order["status"] == "pending_approval"
    assert created.json()["wallet"]["held"] == 40_000

    approved = client.post(
        f"/api/shop/orders/{order['order_no']}/approve",
        headers=auth_headers(operator_token),
    )
    assert approved.status_code == status.HTTP_200_OK, approved.text
    assert approved.json()["status"] == "paid"


def test_cancelled_order_releases_the_reservation(access_token: str, shop_on) -> None:
    shop_on(require_admin_approval=True)
    _adjust(access_token, _wallet(access_token)["id"], 100_000)
    plan = _create_plan(access_token, price=30_000)

    created = client.post(
        "/api/shop/orders",
        headers=auth_headers(access_token),
        json={"plan_id": plan["id"]},
    )
    order_no = created.json()["order"]["order_no"]

    cancelled = client.post(f"/api/shop/orders/{order_no}/cancel", headers=auth_headers(access_token))
    assert cancelled.status_code == status.HTTP_200_OK
    assert cancelled.json()["status"] == "cancelled"
    assert _wallet(access_token)["held"] == 0


def test_summary_and_tiers(access_token: str, shop_on) -> None:
    shop_on()
    _wallet(access_token)

    summary = client.get("/api/shop/summary", headers=auth_headers(access_token))
    assert summary.status_code == status.HTTP_200_OK
    body = summary.json()
    assert body["currency"] == "IRT"
    assert isinstance(body["orders_by_status"], dict)
    assert body["wallets"] >= 1

    tiers = client.get("/api/shop/tiers", headers=auth_headers(access_token))
    assert tiers.status_code == status.HTTP_200_OK
    assert {"user", "reseller", "admin", "owner"} <= set(tiers.json())
