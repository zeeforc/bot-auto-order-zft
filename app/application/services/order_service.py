"""
OrderService - Business logic untuk eksekusi order.

Tanggung jawab:
1. Validasi stok & saldo
2. Deduct stok (atomic)
3. Deduct saldo (atomic) - jika metode saldo
4. Create order record di DB
5. Return result (success/fail + detail)
6. Generate unique amount untuk GoPay (anti-collision)
7. Process GoPay webhook payment (match amount → PAID → deliver)

Semua operasi atomic di level DB, bukan di Python.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import random
from dataclasses import dataclass
from typing import Optional
from uuid import uuid4

from app.domain.entities import Order, Product, User
from app.domain.interfaces import OrderRepository, ProductRepository, UserRepository
from app.infrastructure.payment.slot_allocator import (
    MIN_PAYABLE_AMOUNT,
    InMemorySlotLockStore,
    build_candidate_amounts,
    parse_offsets,
)
from config import settings

logger = logging.getLogger(__name__)


class _SlotConflict(Exception):
    """Internal signal to roll back a savepoint when a slot lock collides."""


@dataclass
class OrderResult:
    """Result object dari execute_order."""
    success: bool
    order: Optional[Order] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None


class OrderService:
    """Service untuk orkestrasi order flow.

    Menggunakan repository pattern - tidak tahu detail DB implementation.
    Semua operasi kritis (stok, saldo) dilakukan atomic di level repository.
    """

    def __init__(
        self,
        order_repo: OrderRepository,
        user_repo: UserRepository,
        product_repo: ProductRepository,
    ) -> None:
        self._order_repo = order_repo
        self._user_repo = user_repo
        self._product_repo = product_repo
        self._payment_locks: dict[int, float] = {}
        self._memory_slot_store = InMemorySlotLockStore()

    @staticmethod
    def _get_pool_safe():
        try:
            from app.infrastructure.database.connection import get_pool
            return get_pool()
        except Exception:
            return None

    async def execute_order(
        self,
        user_id: int,
        product_id: int,
        quantity: int,
        payment_method: str,
        variant_id: int | None = None,
        unit_price: int | None = None,
    ) -> OrderResult:
        """Eksekusi order lengkap.

        Args:
            user_id: Telegram user ID
            product_id: ID produk induk
            quantity: Jumlah pembelian
            payment_method: 'saldo' atau 'now' (QRIS)
            variant_id: ID variant (jika ada)
            unit_price: Override harga per unit (untuk variant pricing)
        """
        try:
            # Step 1: Validasi produk
            product = await self._product_repo.get_by_id(product_id)
            if product is None:
                return OrderResult(
                    success=False,
                    error_code="PRODUCT_NOT_FOUND",
                    error_message="Produk tidak ditemukan.",
                )

            if not product.is_available():
                return OrderResult(
                    success=False,
                    error_code="PRODUCT_UNAVAILABLE",
                    error_message="Produk sedang tidak tersedia.",
                )

            # Real-time stock check dari account_stock (bukan cached product.stock)
            real_stock = await self._get_real_stock(product_id, variant_id)
            if real_stock < quantity:
                return OrderResult(
                    success=False,
                    error_code="INSUFFICIENT_STOCK",
                    error_message=f"Stok tidak cukup. Tersisa {real_stock}.",
                )

            # Step 2: Hitung total harga (pakai unit_price jika ada, fallback ke product.price)
            if unit_price is not None:
                total_price = unit_price * quantity
            else:
                total_price = self._calculate_total(product, quantity)

            # Step 3: Jika bayar pakai saldo, deduct dulu
            if payment_method == "saldo":
                balance_deducted = await self._user_repo.deduct_balance(user_id, total_price)
                if not balance_deducted:
                    return OrderResult(
                        success=False,
                        error_code="INSUFFICIENT_BALANCE",
                        error_message="Saldo tidak cukup untuk melakukan pembelian.",
                    )

            # Step 4: Skip product-level stock deduction
            # Stock is computed dynamically from account_stock count.
            # delivery_service akan handle pengambilan akun + mark used.

            # Step 5: Create order record (with variant_id)
            order_status = "paid" if payment_method == "saldo" else "pending"
            order = await self._order_repo.create(
                user_id=user_id,
                product_id=product_id,
                quantity=quantity,
                total_price=total_price,
                payment_method=payment_method,
                variant_id=variant_id,
            )

            # Update status jika saldo (langsung paid)
            if payment_method == "saldo":
                await self._order_repo.update_status(order.id, "paid")

            logger.info(
                "[order] ✅ Order sukses: order_id=%s user=%s product=%s variant=%s qty=%s total=%s method=%s",
                order.id, user_id, product_id, variant_id, quantity, total_price, payment_method,
            )

            return OrderResult(success=True, order=order)

        except Exception as e:
            logger.error("[order] ❌ Unexpected error: %s", str(e), exc_info=True)
            return OrderResult(
                success=False,
                error_code="INTERNAL_ERROR",
                error_message="Terjadi kesalahan sistem. Silakan coba lagi nanti.",
            )

    async def get_user_balance(self, user_id: int) -> int:
        """Get saldo user saat ini."""
        user = await self._user_repo.get_by_id(user_id)
        if user is None:
            return 0
        return user.balance

    async def get_product_detail(self, product_id: int) -> Optional[Product]:
        """Get detail produk."""
        return await self._product_repo.get_by_id(product_id)

    def _calculate_total(self, product: Product, quantity: int) -> int:
        """Hitung total harga dengan logika grosir.

        Rule: qty >= 200 pakai harga grosir (diskon ~10%).
        Untuk sekarang, grosir = price * 0.9 (bisa di-customize nanti).
        """
        price_per_item = product.price
        if quantity >= 200:
            price_per_item = int(product.price * 0.9)
        return price_per_item * quantity

    async def _get_real_stock(self, product_id: int, variant_id: int | None) -> int:
        """Get real-time stock dari account_stock table (bukan cached).

        Ini lebih akurat daripada product.stock karena langsung count
        akun yang available di pool.
        """
        try:
            pool = self._get_pool_safe()
            if not pool:
                return 999  # Fallback: allow order jika DB ga reachable

            async with pool.acquire() as conn:
                if variant_id:
                    count = await conn.fetchval(
                        "SELECT COUNT(*) FROM account_stock WHERE variant_id = $1 AND is_used = FALSE",
                        int(variant_id),
                    )
                else:
                    count = await conn.fetchval(
                        "SELECT COUNT(*) FROM account_stock WHERE product_id = $1 AND is_used = FALSE",
                        int(product_id),
                    )
                return int(count) if count else 0
        except Exception as e:
            logger.warning("[order] _get_real_stock error: %s (fallback to allow)", e)
            return 999  # Fallback: allow order, delivery will handle "akun belum tersedia"

    # ======================================================================
    # GoPay Custom QRIS — Unique Amount & Webhook Processing
    # ======================================================================

    async def acquire_payment_lock(self, amount: int, duration_minutes: int = 15) -> bool:
        """Acquire in-memory lock untuk nominal pas (GoPay QRIS).
        
        Mencegah dua user checkout dengan nominal yang sama persis dalam
        waktu yang bersamaan.
        
        Args:
            amount: Nominal yang akan dilock.
            duration_minutes: Durasi lock dalam menit.
            
        Returns:
            True jika berhasil dilock, False jika sedang dilock orang lain.
        """
        import time
        now = time.time()
        
        # Bersihkan lock yang expired
        expired_keys = [k for k, v in self._payment_locks.items() if v < now]
        for k in expired_keys:
            del self._payment_locks[k]
            
        if amount in self._payment_locks:
            return False  # Masih dilock
            
        self._payment_locks[amount] = now + (duration_minutes * 60)
        logger.info("[order] 🔒 Lock acquired for amount=%s (duration=%sm)", amount, duration_minutes)
        return True
        
    def release_payment_lock(self, amount: int) -> None:
        """Release in-memory lock untuk nominal tertentu."""
        if amount in self._payment_locks:
            del self._payment_locks[amount]
            logger.info("[order] 🔓 Lock released for amount=%s", amount)

    async def process_gopay_webhook(self, amount: int) -> Optional[Order]:
        """Match pembayaran GoPay dengan pending order berdasarkan amount.

        Flow (ATOMIC / Transactional):
        1. SELECT pending order dengan total_price = amount & method = 'gopay'
        2. UPDATE status → 'paid'
        3. Return order untuk delivery + notification di caller

        Args:
            amount: Nominal yang dibayar (dari notifikasi GoPay, sudah di-parse).

        Returns:
            Order jika match ditemukan dan berhasil di-update.
            None jika tidak ada pending order yang cocok.
        """
        from app.infrastructure.database.connection import get_pool
        pool = get_pool()
        if not pool:
            logger.error("[order] process_gopay_webhook: DB pool unavailable")
            return None

        try:
            async with pool.acquire() as conn:
                # Atomic transaction: select + update dalam satu koneksi
                async with conn.transaction():
                    # 1. Cari pending order yang match (FIFO: oldest first)
                    row = await conn.fetchrow(
                        """
                        SELECT id, user_id, product_id, quantity, total_price,
                               status, payment_method, payment_ref, variant_id,
                               created_at, updated_at
                        FROM orders
                        WHERE total_price = $1
                          AND status = 'pending'
                          AND payment_method = 'gopay'
                        ORDER BY created_at ASC
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                        """,
                        amount,
                    )

                    if not row:
                        logger.info(
                            "[order] GoPay webhook: no pending order for amount=%s",
                            amount,
                        )
                        return None

                    order_id = row["id"]

                    # 2. Update status → paid (atomic)
                    await conn.execute(
                        """
                        UPDATE orders
                        SET status = 'paid', updated_at = NOW()
                        WHERE id = $1
                        """,
                        order_id,
                    )

                    logger.info(
                        "[order] ✅ GoPay webhook matched: order_id=%s amount=%s user=%s",
                        order_id, amount, row["user_id"],
                    )

                    # 3. Return Order entity
                    return Order(
                        id=row["id"],
                        user_id=row["user_id"],
                        product_id=row["product_id"],
                        quantity=row["quantity"],
                        total_price=row["total_price"],
                        status="paid",
                        payment_method=row["payment_method"],
                        payment_ref=row["payment_ref"],
                        variant_id=row["variant_id"],
                        created_at=row["created_at"],
                        updated_at=row["updated_at"],
                    )

        except Exception as e:
            logger.error(
                "[order] ❌ process_gopay_webhook error: %s (amount=%s)",
                e, amount, exc_info=True,
            )
            return None

    # ======================================================================
    # ShopeePay Static QRIS — Atomic Slot Locking & Completion
    # ======================================================================

    @staticmethod
    def _row_to_order(row, status_override: Optional[str] = None) -> Order:
        payable_amount = row["payable_amount"] if "payable_amount" in row else None
        price_offset = row["price_offset"] if "price_offset" in row and row["price_offset"] is not None else 0
        expires_at = row["expires_at"] if "expires_at" in row else None
        return Order(
            id=row["id"],
            user_id=row["user_id"],
            product_id=row["product_id"],
            variant_id=row["variant_id"] if "variant_id" in row else None,
            quantity=row["quantity"],
            total_price=row["total_price"],
            payable_amount=payable_amount,
            price_offset=int(price_offset),
            expires_at=expires_at,
            status=status_override or row["status"],
            payment_method=row["payment_method"],
            payment_ref=row["payment_ref"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def create_shopeepay_order(
        self,
        user_id: int,
        product_id: int,
        quantity: int,
        variant_id: int | None = None,
        unit_price: int | None = None,
        discount: int = 0,
    ) -> OrderResult:
        """Create a ShopeePay pending order with atomic DB slot locking and round-offset."""
        try:
            product = await self._product_repo.get_by_id(product_id)
            if product is None:
                return OrderResult(
                    success=False,
                    error_code="PRODUCT_NOT_FOUND",
                    error_message="Produk tidak ditemukan.",
                )

            if not product.is_available():
                return OrderResult(
                    success=False,
                    error_code="PRODUCT_UNAVAILABLE",
                    error_message="Produk sedang tidak tersedia.",
                )

            real_stock = await self._get_real_stock(product_id, variant_id)
            if real_stock < quantity:
                return OrderResult(
                    success=False,
                    error_code="INSUFFICIENT_STOCK",
                    error_message=f"Stok tidak cukup. Tersisa {real_stock}.",
                )

            if unit_price is not None:
                raw_total = int(unit_price) * int(quantity)
            else:
                raw_total = self._calculate_total(product, quantity)

            base_amount = max(0, raw_total - max(0, int(discount)))
            if base_amount < MIN_PAYABLE_AMOUNT:
                return OrderResult(
                    success=False,
                    error_code="AMOUNT_TOO_LOW",
                    error_message=f"Nominal minimal transaksi ShopeePay adalah Rp {MIN_PAYABLE_AMOUNT:,}.",
                )

            lock_minutes = int(getattr(settings, "SHOPEEPAY_LOCK_MINUTES", 5))
            cooldown_minutes = int(getattr(settings, "SHOPEEPAY_COOLDOWN_MINUTES", 1))
            discount_min_amount = int(getattr(settings, "SHOPEEPAY_DISCOUNT_MIN_AMOUNT", 10000))
            max_discount_pct = int(getattr(settings, "SHOPEEPAY_MAX_DISCOUNT_PCT", 15))
            collision_offsets = parse_offsets(
                getattr(settings, "SHOPEEPAY_COLLISION_OFFSETS", "-500,-200,500,-1000"),
                (-500, -200, 500, -1000),
            )
            small_amount_offsets = parse_offsets(
                getattr(settings, "SHOPEEPAY_SMALL_AMOUNT_OFFSETS", "100,200,500"),
                (100, 200, 500),
            )

            pool = self._get_pool_safe()
            if not pool:
                alloc = self._memory_slot_store.create_order_with_slot(
                    user_id=user_id,
                    product_id=product_id,
                    quantity=quantity,
                    base_amount=base_amount,
                    payment_method="shopeepay",
                    variant_id=variant_id,
                    lock_minutes=lock_minutes,
                    cooldown_minutes=cooldown_minutes,
                    collision_offsets=collision_offsets,
                    small_amount_offsets=small_amount_offsets,
                    discount_min_amount=discount_min_amount,
                    max_discount_pct=max_discount_pct,
                )
                if alloc.success and alloc.order and hasattr(self._order_repo, "_orders"):
                    self._order_repo._orders[alloc.order.id] = alloc.order
                return OrderResult(
                    success=alloc.success,
                    order=alloc.order,
                    error_code=alloc.error_code,
                    error_message=alloc.error_message,
                )

            now = datetime.now(timezone.utc)
            expires_at = now + timedelta(minutes=lock_minutes)
            locked_until = expires_at + timedelta(minutes=cooldown_minutes)
            candidates = build_candidate_amounts(
                base_amount=base_amount,
                collision_offsets=collision_offsets,
                small_amount_offsets=small_amount_offsets,
                discount_min_amount=discount_min_amount,
                max_discount_pct=max_discount_pct,
            )

            async with pool.acquire() as conn:
                async with conn.transaction():
                    # 1. Clean expired locks
                    await conn.execute(
                        "DELETE FROM payment_amount_locks WHERE payment_method = 'shopeepay' AND locked_until <= NOW()"
                    )

                    # 2. Auto-cancel expired ShopeePay pending orders for this user
                    await conn.execute(
                        """
                        UPDATE orders
                           SET status = 'cancelled', updated_at = NOW()
                         WHERE user_id = $1
                           AND payment_method = 'shopeepay'
                           AND status = 'pending'
                           AND expires_at IS NOT NULL
                           AND expires_at <= NOW()
                        """,
                        int(user_id),
                    )

                    # 3. Anti-abuse: block if user still has active pending ShopeePay order
                    existing_id = await conn.fetchval(
                        """
                        SELECT id FROM orders
                         WHERE user_id = $1
                           AND payment_method = 'shopeepay'
                           AND status = 'pending'
                           AND (expires_at IS NULL OR expires_at > NOW())
                         ORDER BY created_at DESC
                         LIMIT 1
                        """,
                        int(user_id),
                    )
                    if existing_id:
                        return OrderResult(
                            success=False,
                            error_code="USER_HAS_PENDING",
                            error_message=(
                                f"Kamu masih memiliki transaksi ShopeePay yang belum dibayar "
                                f"(ID: <code>{existing_id[:8]}</code>).\n"
                                f"Selesaikan pembayaran atau batalkan dengan <code>/cancel {existing_id[:8]}</code>."
                            ),
                        )

                    # 4. Fetch currently locked amounts
                    locked_rows = await conn.fetch(
                        """
                        SELECT amount FROM payment_amount_locks
                         WHERE payment_method = 'shopeepay'
                           AND locked_until > NOW()
                        """
                    )
                    locked_amounts = {int(r["amount"]) for r in locked_rows}

                    # 5. Try free candidate slots using SAVEPOINT per attempt
                    for payable_amount, price_offset in candidates:
                        if payable_amount in locked_amounts:
                            continue

                        order_id = str(uuid4())
                        try:
                            async with conn.transaction():
                                row = await conn.fetchrow(
                                    """
                                    INSERT INTO orders (
                                        id, user_id, product_id, variant_id, quantity,
                                        total_price, payable_amount, price_offset,
                                        status, payment_method, expires_at
                                    )
                                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'pending', 'shopeepay', $9)
                                    RETURNING id, user_id, product_id, variant_id, quantity,
                                              total_price, payable_amount, price_offset,
                                              status, payment_method, payment_ref,
                                              expires_at, created_at, updated_at
                                    """,
                                    order_id,
                                    int(user_id),
                                    int(product_id),
                                    int(variant_id) if variant_id is not None else None,
                                    int(quantity),
                                    int(base_amount),
                                    int(payable_amount),
                                    int(price_offset),
                                    expires_at,
                                )
                                lock_amt = await conn.fetchval(
                                    """
                                    INSERT INTO payment_amount_locks (
                                        payment_method, amount, order_id, user_id, locked_until
                                    )
                                    VALUES ('shopeepay', $1, $2, $3, $4)
                                    ON CONFLICT (payment_method, amount) DO NOTHING
                                    RETURNING amount
                                    """,
                                    int(payable_amount),
                                    order_id,
                                    int(user_id),
                                    locked_until,
                                )
                                if lock_amt is None:
                                    raise _SlotConflict()

                                order = self._row_to_order(row)
                                logger.info(
                                    "[order] ✅ ShopeePay order created: id=%s base=%s payable=%s offset=%s",
                                    order.id, base_amount, payable_amount, price_offset,
                                )
                                return OrderResult(success=True, order=order)
                        except _SlotConflict:
                            continue

            return OrderResult(
                success=False,
                error_code="SLOTS_FULL",
                error_message=(
                    "Semua slot antrean pembayaran ShopeePay untuk nominal ini sedang penuh. "
                    "Silakan tunggu beberapa menit atau ubah jumlah barang."
                ),
            )
        except Exception as e:
            logger.error("[order] ❌ create_shopeepay_order error: %s", e, exc_info=True)
            return OrderResult(
                success=False,
                error_code="INTERNAL_ERROR",
                error_message="Terjadi kesalahan sistem saat membuat antrean pembayaran.",
            )

    async def release_shopeepay_lock(self, order_id: str) -> None:
        """Immediately release slot lock for an order (used on paid or manual cancel)."""
        pool = self._get_pool_safe()
        if not pool:
            self._memory_slot_store.release_by_order(order_id)
            return
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM payment_amount_locks WHERE order_id = $1",
                    str(order_id),
                )
        except Exception as e:
            logger.error("[order] release_shopeepay_lock error: %s", e)

    async def expire_shopeepay_order(self, order_id: str) -> bool:
        """Cancel expired ShopeePay order while keeping its slot lock until locked_until."""
        pool = self._get_pool_safe()
        if not pool:
            res = self._memory_slot_store.expire_order(order_id)
            if res and hasattr(self._order_repo, "_orders") and order_id in self._order_repo._orders:
                self._order_repo._orders[order_id].status = "cancelled"
            return res
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    UPDATE orders
                       SET status = 'cancelled', updated_at = NOW()
                     WHERE id = $1 AND status = 'pending'
                 RETURNING id
                    """,
                    str(order_id),
                )
                return row is not None
        except Exception as e:
            logger.error("[order] expire_shopeepay_order error: %s", e)
            return False

    async def get_pending_shopeepay_orders(self) -> list[Order]:
        """Fetch all active pending ShopeePay orders."""
        pool = self._get_pool_safe()
        if not pool:
            return self._memory_slot_store.get_pending_orders("shopeepay")
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, product_id, variant_id, quantity,
                           total_price, payable_amount, price_offset,
                           status, payment_method, payment_ref,
                           expires_at, created_at, updated_at
                      FROM orders
                     WHERE payment_method = 'shopeepay'
                       AND status = 'pending'
                       AND (expires_at IS NULL OR expires_at > NOW())
                     ORDER BY created_at ASC
                    """
                )
                return [self._row_to_order(r) for r in rows]
        except Exception as e:
            logger.error("[order] get_pending_shopeepay_orders error: %s", e)
            return []

    async def complete_shopeepay_order(
        self,
        order_id: str,
        payment_ref: str = "",
    ) -> Optional[Order]:
        """Atomically & idempotently mark a pending ShopeePay order as paid and release lock."""
        pool = self._get_pool_safe()
        if not pool:
            order = self._memory_slot_store.complete_order(order_id, payment_ref=payment_ref)
            if order and hasattr(self._order_repo, "_orders") and order_id in self._order_repo._orders:
                self._order_repo._orders[order_id].status = "paid"
                if payment_ref:
                    self._order_repo._orders[order_id].payment_ref = payment_ref
            return order

        try:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    row = await conn.fetchrow(
                        """
                        SELECT id, user_id, product_id, variant_id, quantity,
                               total_price, payable_amount, price_offset,
                               status, payment_method, payment_ref,
                               expires_at, created_at, updated_at
                          FROM orders
                         WHERE id = $1
                           AND status = 'pending'
                           AND payment_method = 'shopeepay'
                         FOR UPDATE SKIP LOCKED
                        """,
                        str(order_id),
                    )
                    if not row:
                        return None

                    await conn.execute(
                        """
                        UPDATE orders
                           SET status = 'paid',
                               payment_ref = COALESCE(NULLIF($2, ''), payment_ref),
                               updated_at = NOW()
                         WHERE id = $1
                        """,
                        str(order_id),
                        payment_ref or "",
                    )
                    await conn.execute(
                        "DELETE FROM payment_amount_locks WHERE order_id = $1",
                        str(order_id),
                    )
                    order = self._row_to_order(row, status_override="paid")
                    if payment_ref:
                        order.payment_ref = payment_ref
                    return order
        except Exception as e:
            logger.error("[order] complete_shopeepay_order error: %s", e, exc_info=True)
            return None

    # ======================================================================
    # Generic Atomic Completion & Lookup (JansPayment / Multi-Gateway)
    # ======================================================================

    async def complete_order_atomic(
        self,
        order_id: str,
        payment_ref: str = "",
    ) -> Optional[Order]:
        """Atomically & idempotently transition a pending order to paid."""
        pool = self._get_pool_safe()
        if not pool:
            order = await self._order_repo.get_by_id(order_id)
            if not order or order.status != "pending":
                return None
            await self._order_repo.update_status(order_id, "paid")
            if payment_ref:
                await self._order_repo.update_payment_ref(order_id, payment_ref)
                order.payment_ref = payment_ref
            order.status = "paid"
            return order

        try:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    row = await conn.fetchrow(
                        """
                        SELECT id, user_id, product_id, variant_id, quantity,
                               total_price, payable_amount, price_offset,
                               status, payment_method, payment_ref,
                               expires_at, created_at, updated_at
                          FROM orders
                         WHERE id = $1
                           AND status = 'pending'
                         FOR UPDATE SKIP LOCKED
                        """,
                        str(order_id),
                    )
                    if not row:
                        return None

                    await conn.execute(
                        """
                        UPDATE orders
                           SET status = 'paid',
                               payment_ref = COALESCE(NULLIF($2, ''), payment_ref),
                               updated_at = NOW()
                         WHERE id = $1
                        """,
                        str(order_id),
                        payment_ref or "",
                    )
                    order = self._row_to_order(row, status_override="paid")
                    if payment_ref:
                        order.payment_ref = payment_ref
                    return order
        except Exception as e:
            logger.error("[order] complete_order_atomic error: %s", e, exc_info=True)
            return None

    async def find_order_id_by_payment_ref(self, payment_ref: str) -> Optional[str]:
        """Find order_id matching a gateway payment_ref."""
        if not payment_ref:
            return None
        pool = self._get_pool_safe()
        if not pool:
            if hasattr(self._order_repo, "_orders"):
                for oid, ord_obj in self._order_repo._orders.items():
                    if ord_obj.payment_ref == payment_ref:
                        return oid
            return None
        try:
            async with pool.acquire() as conn:
                val = await conn.fetchval(
                    "SELECT id FROM orders WHERE payment_ref = $1 LIMIT 1",
                    str(payment_ref),
                )
                return str(val) if val else None
        except Exception as e:
            logger.error("[order] find_order_id_by_payment_ref error: %s", e)
            return None
