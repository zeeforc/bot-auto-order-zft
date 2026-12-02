"""Shared on-demand poller & notification helper for ShopeePay Static QRIS."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Optional

from config import settings
from .factory import get_shopeepay_provider
from .slot_allocator import describe_offset

logger = logging.getLogger(__name__)

_bot = None
_poller_task: Optional[asyncio.Task] = None
_last_session_alert_ts: float = 0.0


def set_bot(bot) -> None:
    """Inject Telegram Bot instance."""
    global _bot
    _bot = bot


def reset_session_alert_cooldown() -> None:
    """Reset admin alert cooldown (called after /setshopeecookie)."""
    global _last_session_alert_ts
    _last_session_alert_ts = 0.0


async def notify_admin_session_expired(reason: str = "") -> None:
    """Send rate-limited Telegram alert to all admins when ShopeePay session expires."""
    global _last_session_alert_ts
    cooldown = int(getattr(settings, "SHOPEEPAY_SESSION_ALERT_COOLDOWN_SECONDS", 900))
    now = time.time()
    if now - _last_session_alert_ts < cooldown:
        return

    _last_session_alert_ts = now
    if not _bot:
        logger.warning("[shopeepay-poller] Session expired (%s) but bot is not set", reason)
        return

    text = (
        "⚠️ <b>SHOPEEPAY SESSION EXPIRED</b>\n\n"
        f"Detail: {reason or 'Cookie/sesi portal ShopeePay tidak valid atau kedaluwarsa.'}\n\n"
        "Silakan update cookie dengan:\n"
        "<code>/setshopeecookie COOKIE_BARU</code>\n"
        "Lalu cek ulang dengan <code>/checkshopee</code>."
    )
    for admin_id in getattr(settings, "ADMIN_IDS", []):
        try:
            await _bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML")
        except Exception as e:
            logger.error("[shopeepay-poller] Failed to alert admin %s: %s", admin_id, e)


async def send_shopeepay_success_notification(order, bot=None) -> None:
    """Cleanup QRIS/flow messages, deliver accounts, and notify user & admins."""
    active_bot = bot or _bot
    if not active_bot:
        logger.warning("[shopeepay-poller] Bot unavailable, skipping notification for %s", order.id)
        return

    try:
        # 1. Cleanup tracked messages (QRIS, konfirmasi, dll)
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
            logger.warning("[shopeepay-poller] Cleanup flow messages failed: %s", e)

        # 2. Deliver accounts
        from app.application.services.delivery_service import deliver_accounts
        delivery = await deliver_accounts(
            order_id=order.id,
            product_id=order.product_id,
            quantity=order.quantity,
            user_id=order.user_id,
            variant_id=order.variant_id,
        )

        # 3. Get product name
        from app.infrastructure.database.factory import get_product_repository, get_user_repository
        product_repo = await get_product_repository()
        product = await product_repo.get_by_id(order.product_id)
        product_name = product.name if product else "Unknown"

        now_str = datetime.now().strftime("%d %b %Y pukul %H:%M")
        payable = order.effective_payable_amount
        offset_label, offset_val = describe_offset(order.price_offset)

        # Message 1: Receipt + account detail
        msg1 = (
            f"╭─── {{ TRANSAKSI SUKSES }} ───\n"
            f"│\n"
            f"│ Pay ID : {order.id[:8]}\n"
            f"│ Nama Produk : {product_name}\n"
            f"│ Jumlah Beli : {order.quantity}\n"
        )
        if order.price_offset != 0 and offset_label:
            msg1 += (
                f"│ Subtotal : Rp {order.total_price:,}\n"
                f"│ {offset_label} : {offset_val}\n"
            )
        msg1 += (
            f"│ Total : Rp {payable:,}\n"
            f"│ Methode Pay : 🟠 ShopeePay QRIS\n"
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

        # Message 2: Delivery description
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

        # Notify admins (skip if admin is buyer)
        user_repo = await get_user_repository()
        user_data = await user_repo.get_by_id(order.user_id)
        username = user_data.username if user_data and user_data.username else f"id:{order.user_id}"
        now_admin = datetime.now().strftime("%d/%m/%Y %H:%M")

        admin_text = (
            f"🔔 <b>ORDER PAID (ShopeePay)</b>\n\n"
            f"Kode     : {order.id[:8]}\n"
            f"Produk   : {product_name}\n"
            f"Jumlah   : {order.quantity}\n"
            f"Total    : Rp {payable:,}\n"
        )
        if order.price_offset != 0 and offset_label:
            admin_text += f"Offset   : {offset_label} ({offset_val})\n"
        admin_text += (
            f"Customer : @{username}\n"
            f"Tanggal  : {now_admin}\n"
        )
        if delivery.success and delivery.accounts:
            admin_text += f"\n📦 Akun terkirim:\n{delivery.formatted_text}\n"
        else:
            admin_text += "\n⚠️ Akun belum tersedia. Kirim manual ke user."

        for admin_id in getattr(settings, "ADMIN_IDS", []):
            if str(admin_id) == str(order.user_id):
                continue
            try:
                await active_bot.send_message(chat_id=admin_id, text=admin_text, parse_mode="HTML")
            except Exception as e:
                logger.error("[shopeepay-poller] Failed to notify admin %s: %s", admin_id, e)

    except Exception as e:
        logger.error("[shopeepay-poller] Notification error: %s", e, exc_info=True)


async def _poller_loop() -> None:
    """Single shared background loop that stops automatically when queue is empty."""
    global _poller_task
    logger.info("[shopeepay-poller] ▶️ Poller started")

    try:
        from app.application.services.factory import get_order_service

        while True:
            interval = max(
                3,
                int(
                    getattr(
                        settings,
                        "_RUNTIME_SHOPEEPAY_POLL_INTERVAL_SECONDS",
                        getattr(settings, "SHOPEEPAY_POLL_INTERVAL_SECONDS", 7),
                    )
                ),
            )
            await asyncio.sleep(interval)

            order_service = await get_order_service()
            pending_orders = await order_service.get_pending_shopeepay_orders()
            if not pending_orders:
                logger.info("[shopeepay-poller] ⏹️ No pending orders, stopping poller (idle)")
                break

            provider = get_shopeepay_provider()
            fetch_res = await provider.fetch_recent_transactions()
            if fetch_res.get("session_expired"):
                await notify_admin_session_expired(fetch_res.get("error", ""))
                continue

            if not fetch_res.get("ok"):
                continue

            transactions = fetch_res.get("transactions", [])
            if not transactions:
                continue

            for order in pending_orders:
                matched_tx = provider.match_transaction(
                    expected_amount=order.effective_payable_amount,
                    created_after=order.created_at,
                    transactions=transactions,
                )
                if not matched_tx:
                    continue

                provider.mark_claimed(matched_tx["tx_id"])
                paid_order = await order_service.complete_shopeepay_order(
                    order.id,
                    payment_ref=matched_tx["tx_id"],
                )
                if paid_order:
                    logger.info(
                        "[shopeepay-poller] ✅ Matched order=%s tx_id=%s amount=%s",
                        paid_order.id,
                        matched_tx["tx_id"],
                        paid_order.effective_payable_amount,
                    )
                    await send_shopeepay_success_notification(paid_order)
    except asyncio.CancelledError:
        logger.info("[shopeepay-poller] Poller cancelled")
        raise
    except Exception as e:
        logger.error("[shopeepay-poller] Unexpected poller error: %s", e, exc_info=True)
    finally:
        _poller_task = None


def ensure_poller_running() -> bool:
    """Ensure the single global ShopeePay poller task is running. Returns True if started."""
    global _poller_task
    if _poller_task is not None and not _poller_task.done():
        return False

    loop = asyncio.get_running_loop()
    _poller_task = loop.create_task(_poller_loop())
    return True
