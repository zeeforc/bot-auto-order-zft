"""Standalone unit tests for EMVCo QRIS utils, ShopeePay slot allocator, and ShopeePay parser."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.application.services.order_service import OrderService
from app.domain.entities import Order, Product
from app.infrastructure.database.order_repo import MockOrderRepository
from app.infrastructure.database.product_repo import MockProductRepository
from app.infrastructure.database.user_repo import MockUserRepository
from app.infrastructure.payment.gopay_qris import _build_dynamic_qris
from app.infrastructure.payment.qris_utils import (
    build_dynamic_qris,
    calculate_crc16_ccitt,
    extract_qris_info,
    generate_qr_bytes,
    parse_tlv,
    serialize_tlv,
    verify_qris_crc,
)
from app.infrastructure.payment.shopeepay_web import (
    ShopeePayWebProvider,
    detect_session_expiry,
    parse_indonesian_amount,
    parse_shopee_transactions,
)
from app.infrastructure.payment.slot_allocator import (
    InMemorySlotLockStore,
    build_candidate_amounts,
    describe_offset,
)


def _make_sample_static_qris(
    merchant_tag_extra: str = "0113ID123540512345",
    include_amount: str | None = None,
) -> str:
    tags = [
        ("00", "01"),
        ("01", "11"),
        ("26", f"0011ID.TEST.WWW{merchant_tag_extra}"),
        ("52", "5499"),
        ("53", "360"),
    ]
    if include_amount is not None:
        tags.append(("54", include_amount))
    tags.extend(
        [
            ("58", "ID"),
            ("59", "TOKO CONTOH"),
            ("60", "JAKARTA"),
        ]
    )
    body = serialize_tlv(tags) + "6304"
    return body + calculate_crc16_ccitt(body)


# ----------------------------------------------------------------------
# 1. EMVCo QRIS Utils
# ----------------------------------------------------------------------


def test_crc16_ccitt_standard_vector():
    assert calculate_crc16_ccitt("123456789") == "29B1"


def test_build_dynamic_qris_preserves_merchant_tag_54_substring_and_replaces_top_tag_54():
    # Tag 26 deliberately contains "540512345" which regex-based parsers would corrupt.
    static_qris = _make_sample_static_qris(
        merchant_tag_extra="0109540512345",
        include_amount="99999",
    )
    assert verify_qris_crc(static_qris) is True

    dynamic_qris = build_dynamic_qris(static_qris, 15500, force_dynamic=True)
    assert verify_qris_crc(dynamic_qris) is True

    parsed = parse_tlv(dynamic_qris)
    tag_map = dict(parsed)
    assert tag_map["01"] == "12"
    assert tag_map["54"] == "15500"
    assert "540512345" in tag_map["26"]

    # Tag 54 must appear before Tag 58
    tag_keys = [t for t, _ in parsed]
    assert tag_keys.index("54") < tag_keys.index("58")

    info = extract_qris_info(dynamic_qris)
    assert info["type"] == "dynamic"
    assert info["merchant_name"] == "TOKO CONTOH"
    assert info["merchant_city"] == "JAKARTA"
    assert info["amount"] == 15500
    assert info["crc_valid"] is True

    # Ensure gopay_qris delegation produces identical result
    assert _build_dynamic_qris(static_qris, 15500) == dynamic_qris

    png_bytes = generate_qr_bytes(dynamic_qris)
    assert png_bytes.startswith(b"\x89PNG")


# ----------------------------------------------------------------------
# 2. Slot Allocator & InMemorySlotLockStore
# ----------------------------------------------------------------------


def test_candidate_amounts_normal_and_discount_guard():
    # Base >= 10,000 allows negative offsets within max_discount_pct (15%)
    cands = build_candidate_amounts(
        20000,
        collision_offsets=(-500, -200, 500, -1000, -5000),
        discount_min_amount=10000,
        max_discount_pct=15,
    )
    # -5000 is 25% of 20000 -> must be filtered out; max allowed discount = 3000
    assert cands == [
        (20000, 0),
        (19500, -500),
        (19800, -200),
        (20500, 500),
        (19000, -1000),
    ]

    # Cheap product (< 10,000) uses positive small_amount_offsets only
    cheap_cands = build_candidate_amounts(
        5000,
        collision_offsets=(-500, -200),
        small_amount_offsets=(-100, 100, 200, 500),
        discount_min_amount=10000,
        max_discount_pct=15,
    )
    assert cheap_cands == [
        (5000, 0),
        (5100, 100),
        (5200, 200),
        (5500, 500),
    ]


def test_describe_offset():
    assert describe_offset(-500) == ("🎁 Diskon Instan", "-Rp 500")
    assert describe_offset(200) == ("⚙️ Biaya Layanan", "+Rp 200")
    assert describe_offset(0) == ("", "")


def test_slot_store_anti_abuse_collision_grace_period_and_release():
    store = InMemorySlotLockStore()
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    # User 1 gets exact amount (offset 0)
    r1 = store.create_order_with_slot(
        user_id=101,
        product_id=1,
        quantity=1,
        base_amount=20000,
        lock_minutes=5,
        cooldown_minutes=1,
        now=t0,
    )
    assert r1.success is True
    assert r1.order.payable_amount == 20000
    assert r1.order.price_offset == 0

    # Same user spamming checkout -> USER_HAS_PENDING
    r1_dup = store.create_order_with_slot(
        user_id=101,
        product_id=1,
        quantity=1,
        base_amount=20000,
        now=t0 + timedelta(seconds=10),
    )
    assert r1_dup.success is False
    assert r1_dup.error_code == "USER_HAS_PENDING"
    assert r1_dup.existing_order_id == r1.order.id

    # User 2 colliding on 20000 gets first collision offset (-500 -> 19500)
    r2 = store.create_order_with_slot(
        user_id=102,
        product_id=1,
        quantity=1,
        base_amount=20000,
        collision_offsets=(-500, -200),
        lock_minutes=5,
        cooldown_minutes=1,
        now=t0 + timedelta(seconds=15),
    )
    assert r2.success is True
    assert r2.order.payable_amount == 19500
    assert r2.order.price_offset == -500

    # User 3 gets -200 -> 19800
    r3 = store.create_order_with_slot(
        user_id=103,
        product_id=1,
        quantity=1,
        base_amount=20000,
        collision_offsets=(-500, -200),
        lock_minutes=5,
        cooldown_minutes=1,
        now=t0 + timedelta(seconds=20),
    )
    assert r3.success is True
    assert r3.order.payable_amount == 19800

    # User 4 -> all 3 candidates (20000, 19500, 19800) locked -> SLOTS_FULL
    r4 = store.create_order_with_slot(
        user_id=104,
        product_id=1,
        quantity=1,
        base_amount=20000,
        collision_offsets=(-500, -200),
        now=t0 + timedelta(seconds=25),
    )
    assert r4.success is False
    assert r4.error_code == "SLOTS_FULL"

    # Expire order 1 at t0 + 5m01s -> order cancelled, lock STILL held during 1m grace period!
    t_expired = t0 + timedelta(minutes=5, seconds=1)
    assert store.expire_order(r1.order.id, now=t_expired) is True
    assert store.is_amount_locked(20000, now=t_expired) is True

    # User 4 still blocked at t0 + 5m30s because 20000 is in grace period
    r4_grace = store.create_order_with_slot(
        user_id=104,
        product_id=1,
        quantity=1,
        base_amount=20000,
        collision_offsets=(-500, -200),
        now=t0 + timedelta(minutes=5, seconds=30),
    )
    assert r4_grace.success is False
    assert r4_grace.error_code == "SLOTS_FULL"

    # Release order 2 immediately -> 19500 becomes free right away!
    store.release_by_order(r2.order.id)
    assert store.is_amount_locked(19500, now=t0 + timedelta(minutes=5, seconds=30)) is False

    # After cooldown expires (t0 + 6m01s), 20000 is free again
    r4_after = store.create_order_with_slot(
        user_id=104,
        product_id=1,
        quantity=1,
        base_amount=20000,
        collision_offsets=(-500, -200),
        now=t0 + timedelta(minutes=6, seconds=1),
    )
    assert r4_after.success is True
    assert r4_after.order.payable_amount == 20000


@pytest.mark.asyncio
async def test_order_service_shopeepay_fallback_and_idempotency():
    order_repo = MockOrderRepository()
    user_repo = MockUserRepository()
    product_repo = MockProductRepository()
    product_repo._products[1] = Product(id=1, name="Test Prod", price=25000, stock=10, is_active=True)

    svc = OrderService(order_repo=order_repo, user_repo=user_repo, product_repo=product_repo)
    svc._get_pool_safe = lambda: None  # force non-DB path

    res = await svc.create_shopeepay_order(user_id=555, product_id=1, quantity=1, unit_price=25000)
    assert res.success is True
    assert res.order.effective_payable_amount == 25000

    pending = await svc.get_pending_shopeepay_orders()
    assert len(pending) == 1 and pending[0].id == res.order.id

    paid1 = await svc.complete_shopeepay_order(res.order.id, payment_ref="tx-1")
    paid2 = await svc.complete_shopeepay_order(res.order.id, payment_ref="tx-1")
    assert paid1 is not None and paid1.status == "paid"
    assert paid2 is None  # idempotent!


# ----------------------------------------------------------------------
# 3. ShopeePay Parser, Dedup, Match & Session Expiry Detection
# ----------------------------------------------------------------------


def test_parse_indonesian_amounts_and_divisor():
    assert parse_indonesian_amount("Rp 10.000") == 10000
    assert parse_indonesian_amount("10,000") == 10000
    assert parse_indonesian_amount("10000,00") == 10000
    assert parse_indonesian_amount("10.000,00") == 10000
    # Fixed-point 1e5 (e.g. 15500 * 100000 = 1550000000)
    assert parse_indonesian_amount(1550000000, divisor=100000) == 15500


def test_parse_shopee_transactions_filters_and_matching():
    now_utc = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
    raw_payload = {
        "data": {
            "transaction_list": [
                # Valid incoming fixed-point
                {
                    "tx_id": "SP-001",
                    "type": "credit",
                    "status": "success",
                    "amount": 1500000000,
                    "create_time": int((now_utc - timedelta(seconds=20)).timestamp() * 1000),
                },
                # Failed transaction -> skipped
                {
                    "tx_id": "SP-002",
                    "type": "credit",
                    "status": "FAILED",
                    "amount": 1500000000,
                    "create_time": int(now_utc.timestamp()),
                },
                # Withdraw/debit -> skipped
                {
                    "tx_id": "SP-003",
                    "type": "withdraw",
                    "status": "success",
                    "amount": 1500000000,
                    "create_time": int(now_utc.timestamp()),
                },
                # Indonesian format string (too old)
                {
                    "tx_id": "SP-004",
                    "type": "in",
                    "status": "paid",
                    "amount": "Rp 15.000",
                    "create_time": "2026-05-01 16:00:00",  # 09:00 UTC (1h before)
                },
            ]
        }
    }

    # Test fixed-point divisor=1e5 on first 3 items
    txs_fixed = parse_shopee_transactions(raw_payload, amount_divisor=100000)
    tx_ids = [t["tx_id"] for t in txs_fixed]
    assert "SP-001" in tx_ids
    assert "SP-002" not in tx_ids
    assert "SP-003" not in tx_ids

    # Test Rp string parsing with divisor=1
    rp_payload = {
        "transactions": [
            {
                "id": "RP-1",
                "amount": "Rp 10.000",
                "status": "completed",
                "created_at": int(now_utc.timestamp()),
            }
        ]
    }
    txs_rp = parse_shopee_transactions(rp_payload)
    assert len(txs_rp) == 1
    assert txs_rp[0]["amount"] == 10000

    # Match + dedup via mark_claimed
    provider = ShopeePayWebProvider()
    matched = provider.match_transaction(
        expected_amount=15000,
        created_after=now_utc,
        transactions=txs_fixed,
        clock_skew_seconds=90,
    )
    assert matched is not None
    assert matched["tx_id"] == "SP-001"

    provider.mark_claimed("SP-001")
    assert provider.match_transaction(15000, now_utc, txs_fixed) is None


def test_detect_session_expiry():
    assert detect_session_expiry(302, {"Location": "/login"}, "")[0] is True
    assert detect_session_expiry(401, {}, "")[0] is True
    assert detect_session_expiry(403, {}, "")[0] is True
    assert detect_session_expiry(429, {}, "")[0] is True
    assert detect_session_expiry(200, {"Content-Type": "text/html"}, "<html><body>Login</body></html>")[0] is True
    assert detect_session_expiry(200, {}, '{"code": 401, "message": "Session expired"}')[0] is True
    assert detect_session_expiry(200, {"Content-Type": "application/json"}, '{"data": []}', {"data": []})[0] is False


@pytest.mark.asyncio
async def test_shopeepay_fetch_post_placeholders_and_redirect_detection(monkeypatch):
    import httpx
    from config import settings

    captured = {}

    class _MockTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            captured["method"] = request.method
            captured["body"] = request.content.decode("utf-8")
            captured["cookie"] = request.headers.get("cookie")
            return httpx.Response(
                status_code=302,
                headers={"Location": "https://portal.example/login"},
            )

    monkeypatch.setattr(settings, "SHOPEEPAY_API_URL", "https://portal.example/api/tx")
    monkeypatch.setattr(settings, "SHOPEEPAY_HTTP_METHOD", "POST")
    monkeypatch.setattr(settings, "SHOPEEPAY_REQUEST_BODY", '{"from": {start_ts}, "to": {end_ts}}')
    monkeypatch.setattr(settings, "_RUNTIME_SHOPEEPAY_COOKIE", "SPC_ST=xyz", raising=False)
    monkeypatch.setattr(settings, "SHOPEEPAY_PROXY_URL", "")

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: orig_client(transport=_MockTransport(), **{k: v for k, v in kwargs.items() if k != "transport"}),
    )

    provider = ShopeePayWebProvider()
    res = await provider.fetch_recent_transactions()
    assert res["session_expired"] is True
    assert captured["method"] == "POST"
    assert "{start_ts}" not in captured["body"]
    assert "{end_ts}" not in captured["body"]
    assert captured["cookie"] == "SPC_ST=xyz"


def test_order_entity_effective_payable_amount_fallback():
    o_legacy = Order(id="1", user_id=1, product_id=1, quantity=1, total_price=12000, status="pending")
    assert o_legacy.effective_payable_amount == 12000

    o_offset = Order(
        id="2", user_id=1, product_id=1, quantity=1, total_price=12000, payable_amount=11500, price_offset=-500, status="pending"
    )
    assert o_offset.effective_payable_amount == 11500


def test_parse_real_shopee_partner_response_and_curl(monkeypatch):
    from app.infrastructure.payment import factory as payment_factory
    from app.infrastructure.payment.shopeepay_web import parse_curl_command
    from config import settings

    # 1. Real Shopee Partner response (data.list, amount="1.000", createTime, transactionId, status=3)
    real_resp = {
        "code": 0,
        "data": {
            "list": [
                {
                    "transactionId": "148424305616293625",
                    "createTime": 1796205729,
                    "amount": "1.000",
                    "status": 3,
                    "transactionType": 1,
                }
            ],
            "total": "1",
        },
        "msg": "",
    }
    txs = parse_shopee_transactions(real_resp)
    assert len(txs) == 1
    assert txs[0]["tx_id"] == "148424305616293625"
    assert txs[0]["amount"] == 1000
    assert txs[0]["timestamp"] == datetime.fromtimestamp(1796205729, tz=timezone.utc)

    # 2. Copy-as-cURL parser
    sample_curl = (
        "curl 'https://shopeepay.shopee.co.id/merchant/v1/partner-web/get-transaction-list' \\\n"
        "  -H 'User-Agent: Mozilla/5.0 (X11; Linux x86_64; rv:161.0) Gecko/20100101 Firefox/161.0' \\\n"
        "  -H 'Origin: https://partner.shopee.co.id' \\\n"
        "  -H 'Referer: https://partner.shopee.co.id/' \\\n"
        "  -H 'X-Timestamp-Ms: 1796205945161' \\\n"
        "  -H 'Cookie: SPC_F=abc; __shopee_partner_website_x_token_live=jwt123' \\\n"
        "  --data-raw '{\"data\":{\"filter\":{\"endTime\":1796230800,\"startTime\":1793638800},\"metadata\":{\"token\":\"TOK1\"}}}'"
    )
    parsed = parse_curl_command(sample_curl)
    assert parsed["url"] == "https://shopeepay.shopee.co.id/merchant/v1/partner-web/get-transaction-list"
    assert parsed["method"] == "POST"
    assert parsed["cookie"] == "SPC_F=abc; __shopee_partner_website_x_token_live=jwt123"
    assert parsed["extra_headers"]["User-Agent"].startswith("Mozilla/5.0 (X11; Linux")
    assert parsed["extra_headers"]["X-Timestamp-Ms"] == "{timestamp_ms}"
    assert '"startTime":{start_ts}' in parsed["body"]
    assert '"endTime":{end_ts}' in parsed["body"]

    # 3. Runtime setters (without writing .env on disk)
    monkeypatch.setattr(payment_factory, "_persist_env_key", lambda k, v: None)
    updated = payment_factory.set_shopeepay_curl_config(parsed)
    assert any("Cookie" in u for u in updated)
    assert getattr(settings, "_RUNTIME_SHOPEEPAY_API_URL") == parsed["url"]

    payment_factory.set_shopeepay_proxy("http://user:pass@1.2.3.4:8080")
    assert getattr(settings, "_RUNTIME_SHOPEEPAY_PROXY_URL") == "http://user:pass@1.2.3.4:8080"
    payment_factory.set_shopeepay_proxy("")
    assert getattr(settings, "_RUNTIME_SHOPEEPAY_PROXY_URL") == ""

    payment_factory.set_shopeepay_poll_interval(12)
    assert getattr(settings, "_RUNTIME_SHOPEEPAY_POLL_INTERVAL_SECONDS") == 12
    payment_factory.set_shopeepay_poll_interval(1)
    assert getattr(settings, "_RUNTIME_SHOPEEPAY_POLL_INTERVAL_SECONDS") == 5
