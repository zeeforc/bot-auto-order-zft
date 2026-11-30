"""Standalone unit tests for JansPayment provider, HMAC verification, webhook, and runtime switching."""
from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.services.deposit_service import DepositService
from app.application.services.order_service import OrderService
from app.domain.entities import Product
from app.infrastructure.database.order_repo import MockOrderRepository
from app.infrastructure.database.product_repo import MockProductRepository
from app.infrastructure.database.user_repo import MockUserRepository
from app.infrastructure.payment import factory as payment_factory
from app.infrastructure.payment.janspayment import (
    JansPaymentProvider,
    parse_check_response,
    parse_create_response,
    verify_janspayment_signature,
)
from app.presentation.web import janspayment_callback
from config import settings


# ----------------------------------------------------------------------
# 1. HMAC-SHA256 Verification
# ----------------------------------------------------------------------


def test_verify_janspayment_signature_timestamped_and_simple():
    secret = "my_webhook_secret_123"
    raw_body = b'{"ref":"ORD-1","status":"paid","amount":15000}'
    ts = "1700000000"

    sig_ts = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()

    assert verify_janspayment_signature(secret, raw_body, sig_ts, ts, "") is True
    assert verify_janspayment_signature(secret, raw_body, "sha256=deadbeef", ts, "") is False
    assert verify_janspayment_signature(secret, raw_body, sig_ts, "1700000001", "") is False

    sig_simple = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    assert verify_janspayment_signature(secret, raw_body, "", "", sig_simple) is True
    assert verify_janspayment_signature(secret, raw_body, sig_simple, "", "") is True
    assert verify_janspayment_signature(secret, raw_body, "", "", "sha256=wrong") is False
    assert verify_janspayment_signature("", raw_body, sig_simple, "", "") is False


# ----------------------------------------------------------------------
# 2. JansPayment Response Parsers
# ----------------------------------------------------------------------


def test_parse_create_response_variants():
    res1 = parse_create_response(
        {
            "success": True,
            "data": {
                "payment_id": "PAY-999",
                "ref": "ORD-123",
                "requested_amount": 10000,
                "total": 10250,
                "credit_amount": 10000,
                "qr_string": "000201010212...",
                "checkout_url": "/pay/PAY-999",
                "expired_at": "2026-05-01T12:15:00Z",
            },
        },
        requested_amount=10000,
        order_id="ORD-123",
        base_url="https://janspayment.com",
    )
    assert res1.success is True
    assert res1.reference == "PAY-999"
    assert res1.amount == 10000
    assert res1.total_amount == 10250
    assert res1.fee == 250
    assert res1.checkout_url == "https://janspayment.com/pay/PAY-999"

    res2 = parse_create_response(
        {
            "status": "pending",
            "payment_id": "PAY-1000",
            "amount": 25000,
            "checkout_url": "https://janspayment.com/pay/PAY-1000",
        },
        requested_amount=25000,
        order_id="ORD-124",
    )
    assert res2.success is True
    assert res2.fee == 0
    assert res2.total_amount == 25000

    res_err = parse_create_response(
        {"success": False, "message": "Invalid amount"},
        requested_amount=10,
        order_id="ORD-ERR",
    )
    assert res_err.success is False
    assert "Invalid amount" in res_err.error


def test_parse_check_response_variants():
    paid = parse_check_response({"success": True, "data": {"status": "PAID", "payment_id": "P1", "credit_amount": 15000}})
    assert paid["ok"] is True
    assert paid["paid"] is True
    assert paid["expired"] is False
    assert paid["cancelled"] is False
    assert paid["credit_amount"] == 15000

    exp = parse_check_response({"status": "expired", "payment_id": "P2"})
    assert exp["expired"] is True
    assert exp["paid"] is False

    can = parse_check_response({"status": "cancelled", "payment_id": "P3"})
    assert can["cancelled"] is True
    assert can["paid"] is False


# ----------------------------------------------------------------------
# 3. Runtime Provider Switching & DepositService Respecting Active Provider
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_provider_switching_and_deposit_service(monkeypatch):
    # Prevent modifying real .env on disk during unit tests
    monkeypatch.setattr(payment_factory, "_persist_env_key", lambda k, v: None)

    payment_factory.set_janspayment_api_key("test-jans-key-1")
    payment_factory.set_active_provider("janspayment")
    p1 = payment_factory.get_active_provider()
    assert isinstance(p1, JansPaymentProvider)
    assert p1.api_key == "test-jans-key-1"

    # Updating API key re-initializes singleton automatically
    payment_factory.set_janspayment_api_key("test-jans-key-2")
    p2 = payment_factory.get_active_provider()
    assert isinstance(p2, JansPaymentProvider)
    assert p2.api_key == "test-jans-key-2"
    assert p2 is not p1

    # Switch to shopeepay_web
    payment_factory.set_shopeepay_cookie("session=abc123")
    payment_factory.set_active_provider("shopeepay_web")
    assert payment_factory.get_active_provider_name() == "shopeepay_web"
    assert payment_factory.get_active_provider().__class__.__name__ == "ShopeePayWebProvider"

    # DepositService must use active provider when active != "tripay" even if legacy gateway was injected
    user_repo = MockUserRepository()

    class _LegacyTripayShouldNotBeCalled:
        async def create_qris_deposit(self, user_id, amount):
            raise AssertionError("Legacy Tripay should not be called when active provider != tripay")

    class _FakeActiveProvider:
        async def create_deposit(self, user_id, amount):
            from app.infrastructure.payment.base import PaymentResult
            return PaymentResult(
                success=True,
                reference="JANS-DEP-1",
                merchant_ref=f"DEP-{user_id}-1",
                qr_string="000201...",
                amount=amount,
                fee=0,
                total_amount=amount,
            )

    payment_factory.set_active_provider("janspayment")
    monkeypatch.setattr(payment_factory, "get_active_provider", lambda: _FakeActiveProvider())

    deposit_svc = DepositService(user_repo=user_repo, payment_gateway=_LegacyTripayShouldNotBeCalled())
    dep_res = await deposit_svc.create_deposit(user_id=777, amount=20000)
    assert dep_res.success is True
    assert dep_res.payment_ref == "JANS-DEP-1"


# ----------------------------------------------------------------------
# 4. JansPayment Webhook Endpoint & Idempotent Order/Deposit Handling
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_janspayment_webhook_hmac_and_idempotency(monkeypatch):
    secret = "test_secret_wh"
    monkeypatch.setattr(settings, "JANSPAYMENT_WEBHOOK_SECRET", secret)

    order_repo = MockOrderRepository()
    user_repo = MockUserRepository()
    product_repo = MockProductRepository()
    product_repo._products[1] = Product(id=1, name="Canva", price=15000, stock=5, is_active=True)
    await user_repo.get_or_create(9001)

    order = await order_repo.create(
        user_id=9001,
        product_id=1,
        quantity=1,
        total_price=15000,
        payment_method="now",
    )
    await order_repo.update_payment_ref(order.id, "JANS-PAY-01")

    order_svc = OrderService(order_repo=order_repo, user_repo=user_repo, product_repo=product_repo)
    order_svc._get_pool_safe = lambda: None

    import app.application.services.factory as svc_factory
    async def _get_order_svc():
        return order_svc

    deposit_svc = DepositService(user_repo=user_repo)
    async def _get_dep_svc():
        return deposit_svc

    monkeypatch.setattr(svc_factory, "get_order_service", _get_order_svc)
    monkeypatch.setattr(svc_factory, "get_deposit_service", _get_dep_svc)
    janspayment_callback.set_bot(None)
    janspayment_callback._processed_deposits.clear()

    app = FastAPI()
    app.include_router(janspayment_callback.router)
    client = TestClient(app)

    # 1. Invalid signature -> 401
    bad_resp = client.post(
        "/webhook/janspayment",
        content=b'{"ref":"' + order.id.encode() + b'","status":"paid"}',
        headers={"X-Signature": "sha256=invalid", "X-Webhook-Timestamp": "1700000000"},
    )
    assert bad_resp.status_code == 401

    # 2. Valid signature (lookup via payment_id fallback)
    payload_bytes = json.dumps({
        "payment_id": "JANS-PAY-01",
        "status": "paid",
        "amount": 15000,
    }).encode("utf-8")
    ts = "1700000123"
    sig = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode("utf-8") + payload_bytes,
        hashlib.sha256,
    ).hexdigest()

    ok_resp = client.post(
        "/webhook/janspayment",
        content=payload_bytes,
        headers={"X-Signature": sig, "X-Webhook-Timestamp": ts},
    )
    assert ok_resp.status_code == 200
    assert (await order_repo.get_by_id(order.id)).status == "paid"

    # 3. Deposit webhook + dedup
    dep_body = json.dumps({
        "payment_id": "JANS-DEP-99",
        "ref": "DEP-9001-1700000000",
        "status": "paid",
        "credit_amount": 50000,
    }).encode("utf-8")
    dep_sig = "sha256=" + hmac.new(secret.encode("utf-8"), dep_body, hashlib.sha256).hexdigest()

    r_dep1 = client.post("/webhook/janspayment", content=dep_body, headers={"X-Signature-Simple": dep_sig})
    r_dep2 = client.post("/webhook/janspayment", content=dep_body, headers={"X-Signature-Simple": dep_sig})
    assert r_dep1.status_code == 200
    assert r_dep2.status_code == 200
    assert (await user_repo.get_by_id(9001)).balance == 50000


@pytest.mark.asyncio
async def test_janspayment_provider_official_gateaway_paths():
    import httpx

    seen_requests: list[tuple[str, str, dict]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen_requests.append((request.method, request.url.path, body))
        if request.url.path == "/gateaway/qris/create":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "payment_id": "JP-1",
                    "requested_amount": 10000,
                    "total": 10150,
                    "checkout_url": "/pay/JP-1",
                    "qr_string": "000201...",
                },
            )
        if request.url.path == "/gateaway/payment/check":
            return httpx.Response(200, json={"success": True, "status": "paid", "payment_id": "JP-1", "credit_amount": 10000})
        if request.url.path == "/gateaway/payments":
            return httpx.Response(200, json={"success": True, "payments": [{"id": "JP-1"}]})
        return httpx.Response(404, json={"error": "not found"})

    provider = JansPaymentProvider(base_url="https://janspayment.com", api_key="secret-key")
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    created = await provider.create_payment("ORD-1", 10000, "Test Product", user_id=42)
    assert created.success is True
    assert created.fee == 150
    assert created.checkout_url == "https://janspayment.com/pay/JP-1"

    checked = await provider.check_payment_detail("JP-1")
    assert checked["paid"] is True

    hist = await provider.get_payments(limit=5)
    assert hist["ok"] is True and len(hist["payments"]) == 1

    await provider.close()
    assert [p for _, p, _ in seen_requests] == [
        "/gateaway/qris/create",
        "/gateaway/payment/check",
        "/gateaway/payments",
    ]
