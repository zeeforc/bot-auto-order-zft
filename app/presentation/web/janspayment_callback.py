"""FastAPI webhook handler and idempotent auto-pollers for JansPayment."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.infrastructure.payment.factory import get_janspayment_provider
from app.infrastructure.payment.janspayment import verify_janspayment_signature
from config import settings

logger = logging.getLogger(__name__)

router = APIRouter()

_bot = None
_processed_deposits: set[str] = set()


def set_bot(bot) -> None:
    """Inject Telegram Bot instance."""
    global _bot
    _bot = bot


def _parse_deposit_user_id(merchant_ref: str) -> Optional[int]:
    parts = (merchant_ref or "").split("-")
    if len(parts) < 3 or parts[0] != "DEP":
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


async def complete_and_notify_janspayment_deposit(
    bot,
    user_id: int,
    amount: int,
    payment_id: str,
    merchant_ref: str,
) -> bool:
    """Idempotently credit deposit balance and notify user."""
    dedup_key = merchant_ref or payment_id
    if not dedup_key or dedup_key in _processed_deposits:
        return False

    _processed_deposits.add(dedup_key)

    try:
        from app.application.services.factory import get_deposit_service

        deposit_svc = await get_deposit_service()
        success = await deposit_svc.process_deposit_callback(
            user_id=user_id,
            amount=int(amount),
            payment_ref=payment_id or merchant_ref,
        )
        if not success:
            _processed_deposits.discard(dedup_key)
            return False

        active_bot = bot or _bot
        if active_bot:
            try:
                new_balance = await deposit_svc.get_user_balance(user_id)
                await active_bot.send_message(
                    chat_id=user_id,
                    text=(
                        f"✅ <b>DEPOSIT BERHASIL!</b>\n\n"
                        f"• Ref : <code>{payment_id or merchant_ref}</code>\n"
                        f"• Nominal : Rp {int(amount):,}\n"
                        f"• Saldo Baru : Rp {new_balance:,}\n\n"
                        f"💰 Saldo telah ditambahkan. Selamat berbelanja!"
                    ),
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.error("[janspayment] Failed to notify deposit user %s: %s", user_id, e)

        return True
    except Exception as e:
        _processed_deposits.discard(dedup_key)
        logger.error("[janspayment] complete_and_notify_janspayment_deposit error: %s", e, exc_info=True)
        return False


async def complete_and_notify_janspayment_order(
    bot,
    order_id: str,
    payment_id: str = "",
) -> bool:
    """Atomically & idempotently mark order paid, deliver accounts, and notify."""
    if not order_id:
        return False

    from app.application.services.factory import get_order_service

    order_service = await get_order_service()
    order = await order_service.complete_order_atomic(order_id, payment_ref=payment_id)
    if not order:
        return False

    active_bot = bot or _bot
    if not active_bot:
        logger.warning("[janspayment] Order %s paid, but bot is not set", order_id)
        return True

    try:
        # 1. Cleanup flow messages
        try:
            from app.presentation.order_message_tracker import pop as _pop_track
            tracked = _pop_track(str(order.id))
            if tracked:
                chat_id_track, msg_ids_track = tracked
                for mid in msg_ids_track:
                    try:
                        await active_bot.delete_message(chat_id=chat_id_track, message_id=mid)
                    except Exception:
                        pass
        except Exception as e:
            logger.warning("[janspayment] Cleanup flow messages failed: %s", e)

        # 2. Deliver accounts
        from app.application.services.delivery_service import deliver_accounts
        delivery = await deliver_accounts(
            order_id=order.id,
            product_id=order.product_id,
            quantity=order.quantity,
            user_id=order.user_id,
            variant_id=order.variant_id,
        )

        # 3. Product name
        from app.infrastructure.database.factory import get_product_repository, get_user_repository
        product_repo = await get_product_repository()
        product = await product_repo.get_by_id(order.product_id)
        product_name = product.name if product else "Unknown Product"

        now_str = datetime.now().strftime("%d %b %Y pukul %H:%M")

        msg1 = (
            f"╭─── {{ TRANSAKSI SUKSES }} ───\n"
            f"│\n"
            f"│ Pay ID : {order.id[:8]}\n"
            f"│ Ref : {payment_id or order.payment_ref or order.id[:8]}\n"
            f"│ Nama Produk : {product_name}\n"
            f"│ Jumlah Beli : {order.quantity}\n"
            f"│ Total : Rp {order.total_price:,}\n"
            f"│ Methode Pay : QRIS (JansPayment)\n"
            f"│ Tanggal : {now_str}\n"
            f"│\n"
        )

        if delivery.success and delivery.accounts:
            msg1 += "│ ── { PRODUCT DETAIL } ──\n│\n"
            for line in delivery.formatted_text.split("\n"):
                msg1 += f"│ {line}\n"
            msg1 += "│\n"
        else:
            msg1 += (
                "│ ── { PRODUCT DETAIL } ──\n│\n"
                "│ ⚠️ Akun belum tersedia.\n"
                "│ Admin akan kirim manual.\n│\n"
            )

        msg1 += "╰──────────────────────────────"
        await active_bot.send_message(chat_id=order.user_id, text=msg1, parse_mode="HTML")

        # 4. Delivery description
        delivery_desc = ""
        try:
            from app.infrastructure.database.connection import get_pool
            pool = get_pool()
            if pool:
                async with pool.acquire() as conn:
                    if order.variant_id:
                        dd = await conn.fetchval(
                            "SELECT delivery_description FROM product_variants WHERE id = $1",
                            order.variant_id,
                        )
                        if dd:
                            delivery_desc = dd
                    if not delivery_desc:
                        dd = await conn.fetchval(
                            "SELECT delivery_description FROM products WHERE id = $1",
                            order.product_id,
                        )
                        if dd:
                            delivery_desc = dd
        except Exception:
            pass

        if delivery_desc:
            store_contact = getattr(settings, "STORE_CONTACT", "@zoroaze")
            msg2 = (
                f"[ {product_name} ]\n\n"
                f"{delivery_desc}\n\n"
                f"────────────────────\n"
                f"Apabila ada kendala pada akun silahkan forward detail transaksi sukses "
                f"beserta kendala pada akun ke {store_contact}"
            )
            await active_bot.send_message(chat_id=order.user_id, text=msg2, parse_mode="HTML")

        # 5. Notify admins
        user_repo = await get_user_repository()
        user_data = await user_repo.get_by_id(order.user_id)
        username = user_data.username if user_data and user_data.username else f"id:{order.user_id}"
        now_admin = datetime.now().strftime("%d/%m/%Y %H:%M")

        admin_msg = (
            f"🔔 <b>ORDER PAID</b> (JansPayment)\n\n"
            f"Kode : {order.id[:8]}\n"
            f"Produk : {product_name}\n"
            f"Jumlah : {order.quantity}\n"
            f"Total : Rp {order.total_price:,}\n"
            f"Customer : @{username}\n"
            f"Tanggal : {now_admin}\n"
        )
        if delivery.success and delivery.accounts:
            admin_msg += f"\n📦 Akun terkirim:\n{delivery.formatted_text}\n"
        else:
            admin_msg += "\n⚠️ Akun belum tersedia. Kirim manual ke user."

        for admin_id in getattr(settings, "ADMIN_IDS", []):
            if str(admin_id) == str(order.user_id):
                continue
            try:
                await active_bot.send_message(chat_id=admin_id, text=admin_msg, parse_mode="HTML")
            except Exception as e:
                logger.error("[janspayment] Failed to notify admin %s: %s", admin_id, e)

    except Exception as e:
        logger.error("[janspayment] Notification error for %s: %s", order_id, e, exc_info=True)

    return True


@router.post("/webhook/janspayment")
async def janspayment_webhook(request: Request):
    """Handle JansPayment webhook callback."""
    raw_body = await request.body()

    webhook_secret = getattr(settings, "JANSPAYMENT_WEBHOOK_SECRET", "")
    if webhook_secret:
        sig_header = request.headers.get("X-Signature") or request.headers.get("x-signature") or ""
        ts_header = (
            request.headers.get("X-Webhook-Timestamp")
            or request.headers.get("x-webhook-timestamp")
            or ""
        )
        simple_header = (
            request.headers.get("X-Signature-Simple")
            or request.headers.get("x-signature-simple")
            or ""
        )
        if not verify_janspayment_signature(
            secret=webhook_secret,
            raw_body=raw_body,
            signature_header=sig_header,
            timestamp_header=ts_header,
            simple_signature_header=simple_header,
        ):
            logger.warning("[janspayment_webhook] ❌ Invalid HMAC signature")
            raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        data = json.loads(raw_body)
    except Exception:
        return JSONResponse(content={"success": False, "message": "Invalid JSON"}, status_code=400)

    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    ref = str(
        payload.get("ref")
        or payload.get("merchant_ref")
        or payload.get("order_id")
        or ""
    )
    payment_id = str(payload.get("payment_id") or payload.get("id") or "")
    status = str(payload.get("status") or "").strip().lower()
    paid_flag = payload.get("paid") is True or status in (
        "paid",
        "completed",
        "settled",
        "settlement",
        "success",
    )

    if not paid_flag:
        logger.info("[janspayment_webhook] Ignored status=%s ref=%s", status, ref)
        return JSONResponse(content={"success": True, "status": status}, status_code=200)

    if ref.startswith("DEP-"):
        user_id = _parse_deposit_user_id(ref)
        amount = int(
            payload.get("credit_amount")
            or payload.get("requested_amount")
            or payload.get("amount")
            or 0
        )
        if user_id and amount > 0:
            await complete_and_notify_janspayment_deposit(
                bot=_bot,
                user_id=user_id,
                amount=amount,
                payment_id=payment_id,
                merchant_ref=ref,
            )
    else:
        from app.application.services.factory import get_order_service

        order_service = await get_order_service()
        order_id = ref
        if not order_id and payment_id:
            order_id = await order_service.find_order_id_by_payment_ref(payment_id) or ""

        if order_id:
            processed = await complete_and_notify_janspayment_order(
                bot=_bot,
                order_id=order_id,
                payment_id=payment_id,
            )
            if not processed and payment_id:
                alt_order_id = await order_service.find_order_id_by_payment_ref(payment_id)
                if alt_order_id and alt_order_id != order_id:
                    await complete_and_notify_janspayment_order(
                        bot=_bot,
                        order_id=alt_order_id,
                        payment_id=payment_id,
                    )

    return JSONResponse(content={"success": True}, status_code=200)


async def poll_janspayment_order(
    bot,
    order_id: str,
    payment_id: str,
    qris_message=None,
) -> None:
    """Fallback auto-poller for JansPayment orders (~16 minutes)."""
    if not payment_id:
        return

    interval = max(2, int(getattr(settings, "JANSPAYMENT_POLL_INTERVAL_SECONDS", 5)))
    max_iters = max(1, (16 * 60) // interval)

    try:
        from app.infrastructure.database.factory import get_order_repository

        order_repo = await get_order_repository()
        for _ in range(max_iters):
            await asyncio.sleep(interval)

            order = await order_repo.get_by_id(order_id)
            if not order or order.status != "pending":
                return

            provider = get_janspayment_provider()
            if not provider:
                return

            check_res = await provider.check_payment_detail(payment_id)
            if check_res.get("paid"):
                await complete_and_notify_janspayment_order(bot, order_id, payment_id)
                return

            if check_res.get("expired") or check_res.get("cancelled"):
                await order_repo.update_status(order_id, "cancelled")
                try:
                    from app.presentation.order_message_tracker import clear as _clear_track
                    _clear_track(order_id)
                except Exception:
                    pass
                if qris_message:
                    try:
                        await qris_message.delete()
                    except Exception:
                        pass
                return
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error("[janspayment-poll] Order poll error for %s: %s", order_id, e)


async def poll_janspayment_deposit(
    bot,
    user_id: int,
    amount: int,
    payment_id: str,
    merchant_ref: str,
    qris_message=None,
) -> None:
    """Fallback auto-poller for JansPayment deposits (~30 minutes)."""
    if not payment_id:
        return

    interval = max(2, int(getattr(settings, "JANSPAYMENT_POLL_INTERVAL_SECONDS", 5)))
    max_iters = max(1, (30 * 60) // interval)

    try:
        for _ in range(max_iters):
            await asyncio.sleep(interval)

            dedup_key = merchant_ref or payment_id
            if dedup_key in _processed_deposits:
                return

            provider = get_janspayment_provider()
            if not provider:
                return

            check_res = await provider.check_payment_detail(payment_id)
            if check_res.get("paid"):
                await complete_and_notify_janspayment_deposit(
                    bot=bot,
                    user_id=user_id,
                    amount=amount,
                    payment_id=payment_id,
                    merchant_ref=merchant_ref,
                )
                if qris_message:
                    try:
                        await qris_message.delete()
                    except Exception:
                        pass
                return

            if check_res.get("expired") or check_res.get("cancelled"):
                if qris_message:
                    try:
                        await qris_message.delete()
                    except Exception:
                        pass
                return
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error("[janspayment-poll] Deposit poll error for %s: %s", merchant_ref, e)
