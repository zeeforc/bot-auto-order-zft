"""
GoPay Custom QRIS Payment Provider (Async).

Generate dynamic EMVCo QRIS dari static QRIS string milik merchant GoPay.
Pembayaran dideteksi via MacroDroid Android notification interception,
bukan API resmi — sehingga ZERO FEE.

Dependencies: qrcode (CRC & EMVCo TLV pure-Python via qris_utils)
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .base import PaymentProvider, PaymentResult, CallbackData
from .qris_utils import build_dynamic_qris, generate_qr_bytes

logger = logging.getLogger(__name__)


def _build_dynamic_qris(static_qris: str, amount: int) -> str:
    """Manipulasi EMVCo QRIS string via qris_utils."""
    return build_dynamic_qris(static_qris, amount, force_dynamic=True)


def _generate_qr_bytes(data: str) -> bytes:
    """Generate QR code image (PNG bytes) via qris_utils."""
    return generate_qr_bytes(data)


class GopayProvider(PaymentProvider):
    """GoPay Custom QRIS provider — generate dynamic QRIS locally, zero fee.

    Tidak menggunakan API eksternal. QRIS di-generate dari static string
    milik merchant GoPay dengan manipulasi EMVCo Tag 54 (amount).
    """

    def __init__(self, static_qris: str) -> None:
        self._static_qris = static_qris

    @property
    def name(self) -> str:
        return "GoPay QRIS"

    async def create_payment(
        self,
        order_id: str,
        amount: int,
        product_name: str = "",
        user_id: int = 0,
    ) -> PaymentResult:
        """Generate dynamic QRIS dengan amount yang sudah unik.

        Args:
            order_id: ID order dari sistem kita
            amount: Nominal FINAL (sudah termasuk kode unik)
            product_name: Nama produk (untuk logging)
            user_id: Telegram user ID

        Returns:
            PaymentResult dengan qr_string berisi EMVCo string
        """
        try:
            qris_string = _build_dynamic_qris(self._static_qris, amount)

            logger.info(
                "[gopay] ✅ QRIS generated: order_id=%s amount=%s user=%s qris_len=%s",
                order_id, amount, user_id, len(qris_string),
            )

            return PaymentResult(
                success=True,
                reference=order_id,
                merchant_ref=order_id,
                qr_string=qris_string,
                checkout_url="",  # Tidak ada checkout URL — scan QR langsung
                amount=amount,
                fee=0,  # ZERO FEE — ini keunggulan GoPay custom
                total_amount=amount,
                expired_at=None,
                payment_method="gopay_qris",
            )

        except ValueError as e:
            logger.error("[gopay] ❌ Config error: %s", e)
            return PaymentResult(success=False, error=str(e))
        except Exception as e:
            logger.error("[gopay] ❌ Generate QRIS error: %s", e, exc_info=True)
            return PaymentResult(success=False, error=f"Gagal generate QRIS: {e}")

    async def create_deposit(
        self,
        user_id: int,
        amount: int,
    ) -> PaymentResult:
        """Generate QRIS untuk deposit saldo via GoPay."""
        import time
        order_id = f"DEP-{user_id}-{int(time.time())}"
        return await self.create_payment(
            order_id=order_id,
            amount=amount,
            product_name="Deposit Saldo",
            user_id=user_id,
        )

    async def verify_callback(self, data: Dict[str, Any]) -> CallbackData | None:
        """GoPay custom tidak punya callback verification standar.

        Verifikasi dilakukan di level endpoint (secret token).
        Method ini return CallbackData langsung dari parsed data.
        """
        order_id = data.get("order_id", "")
        amount = data.get("amount", 0)
        status = data.get("status", "paid")

        if not amount:
            return None

        return CallbackData(
            order_id=order_id,
            amount=int(amount),
            status=status,
            payment_method="gopay_qris",
            raw=data,
        )

    async def cancel_transaction(self, order_id: str, amount: int) -> bool:
        """GoPay custom tidak punya API cancel — no-op.

        Order cancellation ditangani di level DB (update status → cancelled).
        """
        logger.info("[gopay] Cancel request (no-op): order_id=%s", order_id)
        return True
