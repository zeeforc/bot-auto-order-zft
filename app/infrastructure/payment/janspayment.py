"""JansPayment Gateway Provider (Async)."""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from typing import Any, Optional

import httpx

from .base import CallbackData, PaymentProvider, PaymentResult

logger = logging.getLogger(__name__)


def verify_janspayment_signature(
    secret: str,
    raw_body: bytes | str,
    signature_header: str = "",
    timestamp_header: str = "",
    simple_signature_header: str = "",
) -> bool:
    """Verify JansPayment webhook HMAC-SHA256 signature.

    Priority:
      1. X-Signature + X-Webhook-Timestamp -> "sha256=" + HMAC-SHA256(secret, f"{ts}.{body}")
      2. X-Signature-Simple (or X-Signature without timestamp) -> "sha256=" + HMAC-SHA256(secret, body)
    """
    if not secret:
        return False

    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    secret_bytes = secret.encode("utf-8")

    sig = (signature_header or "").strip()
    ts = (timestamp_header or "").strip()
    simple_sig = (simple_signature_header or "").strip()

    if sig and ts:
        msg = ts.encode("utf-8") + b"." + body_bytes
        expected = "sha256=" + hmac.new(secret_bytes, msg, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig)

    fallback_sig = simple_sig or sig
    if not fallback_sig:
        return False

    expected_simple = "sha256=" + hmac.new(secret_bytes, body_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_simple, fallback_sig)


def parse_create_response(
    data: dict[str, Any],
    requested_amount: int,
    order_id: str,
    base_url: str = "https://janspayment.com",
) -> PaymentResult:
    """Parse JansPayment /gateaway/qris/create JSON response."""
    if not isinstance(data, dict):
        return PaymentResult(success=False, error="Response tidak valid dari JansPayment")

    success_flag = data.get("success")
    status_top = str(data.get("status", "")).lower()
    if success_flag is False or status_top in ("error", "failed"):
        err = data.get("message") or data.get("error") or "Gagal membuat QRIS JansPayment"
        return PaymentResult(success=False, error=str(err), raw_response=data)

    payload = data.get("data") if isinstance(data.get("data"), dict) else data

    if payload.get("success") is False or str(payload.get("status", "")).lower() in ("error", "failed"):
        err = payload.get("message") or payload.get("error") or data.get("message") or "Gagal membuat QRIS"
        return PaymentResult(success=False, error=str(err), raw_response=data)

    payment_id = str(
        payload.get("payment_id")
        or payload.get("id")
        or payload.get("reference")
        or order_id
    )
    merchant_ref = str(
        payload.get("ref")
        or payload.get("merchant_ref")
        or order_id
    )

    raw_base = payload.get("requested_amount")
    if raw_base is not None:
        base_amt = int(raw_base)
    elif payload.get("credit_amount") is not None and (
        payload.get("total") is not None or payload.get("total_amount") is not None
    ):
        base_amt = int(payload.get("credit_amount"))
    elif payload.get("amount") is not None and (
        payload.get("total") is not None or payload.get("total_amount") is not None
    ):
        base_amt = int(payload.get("amount"))
    else:
        base_amt = int(requested_amount or payload.get("amount") or 0)

    if payload.get("total") is not None:
        total_amount = int(payload["total"])
    elif payload.get("total_amount") is not None:
        total_amount = int(payload["total_amount"])
    elif payload.get("amount") is not None and int(payload["amount"]) >= base_amt:
        total_amount = int(payload["amount"])
    elif payload.get("credit_amount") is not None:
        total_amount = int(payload["credit_amount"])
    else:
        total_amount = base_amt

    if payload.get("fee") is not None:
        fee = max(0, int(payload["fee"]))
        if total_amount == base_amt and fee > 0:
            total_amount = base_amt + fee
    else:
        fee = max(0, total_amount - base_amt)

    qr_string = str(
        payload.get("qr_string")
        or payload.get("qris")
        or payload.get("qris_string")
        or payload.get("qr_code")
        or payload.get("qr_payload")
        or ""
    )

    checkout_url = str(
        payload.get("checkout_url")
        or payload.get("payment_url")
        or payload.get("url")
        or ""
    )
    if checkout_url.startswith("/"):
        checkout_url = f"{base_url.rstrip('/')}{checkout_url}"

    expired_at = payload.get("expired_at") or payload.get("expires_at") or payload.get("expiry")

    return PaymentResult(
        success=True,
        reference=payment_id,
        merchant_ref=merchant_ref,
        qr_string=qr_string,
        checkout_url=checkout_url,
        amount=base_amt,
        fee=fee,
        total_amount=total_amount,
        expired_at=str(expired_at) if expired_at is not None else None,
        payment_method="qris",
        raw_response=data,
    )


def parse_check_response(data: dict[str, Any]) -> dict[str, Any]:
    """Parse JansPayment /gateaway/payment/check JSON response."""
    if not isinstance(data, dict):
        return {
            "ok": False,
            "paid": False,
            "expired": False,
            "cancelled": False,
            "status": "unknown",
            "payment_id": "",
            "credit_amount": 0,
        }

    success_flag = data.get("success")
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    raw_status = str(payload.get("status") or data.get("status") or "").strip().lower()

    if success_flag is False and not raw_status:
        return {
            "ok": False,
            "paid": False,
            "expired": False,
            "cancelled": False,
            "status": "error",
            "payment_id": str(payload.get("payment_id") or payload.get("id") or ""),
            "credit_amount": 0,
            "error": data.get("message") or data.get("error") or "Error",
        }

    paid = raw_status in ("paid", "completed", "settled", "settlement", "success") or bool(
        payload.get("paid") is True
    )
    expired = raw_status in ("expired", "expire", "timeout")
    cancelled = raw_status in ("cancelled", "canceled", "failed", "void")

    credit_raw = (
        payload.get("credit_amount")
        or payload.get("amount")
        or payload.get("requested_amount")
        or 0
    )
    try:
        credit_amount = int(credit_raw)
    except (TypeError, ValueError):
        credit_amount = 0

    return {
        "ok": success_flag is not False,
        "paid": paid,
        "expired": expired,
        "cancelled": cancelled,
        "status": raw_status or ("paid" if paid else "unknown"),
        "payment_id": str(payload.get("payment_id") or payload.get("id") or ""),
        "credit_amount": credit_amount,
        "ref": str(payload.get("ref") or payload.get("merchant_ref") or ""),
    }


class JansPaymentProvider(PaymentProvider):
    """JansPayment QRIS Gateway provider."""

    def __init__(
        self,
        base_url: str = "https://janspayment.com",
        api_key: str = "",
        webhook_secret: str = "",
        callback_url: str = "",
    ) -> None:
        self.base_url = (base_url or "https://janspayment.com").rstrip("/")
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.callback_url = callback_url
        self._client = httpx.AsyncClient(timeout=30.0)

    @property
    def name(self) -> str:
        return "JansPayment"

    def _headers(self, idempotency_key: Optional[str] = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = str(idempotency_key)
        return headers

    async def create_payment(
        self,
        order_id: str,
        amount: int,
        product_name: str = "",
        user_id: int = 0,
    ) -> PaymentResult:
        if not self.api_key:
            return PaymentResult(success=False, error="JANSPAYMENT_API_KEY belum dikonfigurasi.")

        url = f"{self.base_url}/gateaway/qris/create"
        payload: dict[str, Any] = {
            "amount": int(amount),
            "ref": str(order_id),
        }
        if product_name:
            payload["note"] = product_name[:120]
        if self.callback_url:
            payload["callback_url"] = self.callback_url

        try:
            response = await self._client.post(
                url,
                json=payload,
                headers=self._headers(idempotency_key=order_id),
            )
            data = response.json()
            if response.status_code >= 400:
                err = data.get("message") or data.get("error") or f"HTTP {response.status_code}"
                return PaymentResult(success=False, error=str(err), raw_response=data)
            return parse_create_response(
                data,
                requested_amount=int(amount),
                order_id=order_id,
                base_url=self.base_url,
            )
        except httpx.TimeoutException:
            return PaymentResult(success=False, error="JansPayment timeout. Coba lagi nanti.")
        except Exception as e:
            logger.error("[janspayment] create_payment error: %s", e, exc_info=True)
            return PaymentResult(success=False, error=str(e))

    async def create_deposit(self, user_id: int, amount: int) -> PaymentResult:
        ref = f"DEP-{user_id}-{int(time.time())}"
        return await self.create_payment(
            order_id=ref,
            amount=int(amount),
            product_name="Deposit Saldo",
            user_id=user_id,
        )

    async def check_payment_detail(self, payment_id: str) -> dict[str, Any]:
        if not self.api_key or not payment_id:
            return {
                "ok": False,
                "paid": False,
                "expired": False,
                "cancelled": False,
                "status": "unconfigured",
                "payment_id": payment_id,
                "credit_amount": 0,
            }

        url = f"{self.base_url}/gateaway/payment/check"
        try:
            response = await self._client.post(
                url,
                json={"payment_id": str(payment_id)},
                headers=self._headers(),
            )
            data = response.json()
            if response.status_code >= 400:
                return {
                    "ok": False,
                    "paid": False,
                    "expired": False,
                    "cancelled": False,
                    "status": "error",
                    "payment_id": str(payment_id),
                    "credit_amount": 0,
                    "error": data.get("message") or f"HTTP {response.status_code}",
                }
            return parse_check_response(data)
        except Exception as e:
            logger.error("[janspayment] check_payment_detail error: %s", e)
            return {
                "ok": False,
                "paid": False,
                "expired": False,
                "cancelled": False,
                "status": "error",
                "payment_id": str(payment_id),
                "credit_amount": 0,
                "error": str(e),
            }

    async def get_payments(self, limit: int = 10) -> dict[str, Any]:
        """Fetch payment history from /gateaway/payments for health-check."""
        if not self.api_key:
            return {"ok": False, "error": "JANSPAYMENT_API_KEY belum dikonfigurasi.", "payments": []}

        url = f"{self.base_url}/gateaway/payments"
        try:
            response = await self._client.get(
                url,
                params={"limit": limit},
                headers=self._headers(),
            )
            data = response.json()
            if response.status_code >= 400:
                return {
                    "ok": False,
                    "error": data.get("message") or f"HTTP {response.status_code}",
                    "payments": [],
                }
            payments = (
                data.get("payments")
                or data.get("data")
                or (data if isinstance(data, list) else [])
            )
            return {"ok": True, "payments": payments, "raw": data}
        except Exception as e:
            return {"ok": False, "error": str(e), "payments": []}

    async def verify_callback(self, data: dict[str, Any]) -> CallbackData | None:
        order_id = str(data.get("ref") or data.get("merchant_ref") or data.get("order_id") or "")
        amount = int(data.get("credit_amount") or data.get("amount") or 0)
        status = str(data.get("status") or "")
        if not order_id:
            return None
        return CallbackData(
            order_id=order_id,
            amount=amount,
            status=status,
            payment_method="qris",
            completed_at=str(data.get("paid_at") or ""),
            raw=data,
        )

    async def cancel_transaction(self, order_id: str, amount: int = 0) -> bool:
        return True

    async def close(self) -> None:
        await self._client.aclose()
