"""ShopeePay slot locking & dynamic round-offset allocator."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional
from uuid import uuid4

from app.domain.entities import Order

MIN_PAYABLE_AMOUNT = 100


def parse_offsets(raw: str, default: tuple[int, ...]) -> tuple[int, ...]:
    """Parse comma-separated integer offsets from env config."""
    if not raw or not raw.strip():
        return default
    parsed: list[int] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            parsed.append(int(item))
        except ValueError:
            continue
    return tuple(parsed) if parsed else default


def build_candidate_amounts(
    base_amount: int,
    collision_offsets: Iterable[int] = (-500, -200, 500, -1000),
    small_amount_offsets: Iterable[int] = (100, 200, 500),
    discount_min_amount: int = 10000,
    max_discount_pct: int = 15,
) -> list[tuple[int, int]]:
    """Build ordered (payable_amount, price_offset) candidates >= MIN_PAYABLE_AMOUNT."""
    candidates: list[tuple[int, int]] = []
    seen_amounts: set[int] = set()

    if base_amount >= MIN_PAYABLE_AMOUNT:
        candidates.append((base_amount, 0))
        seen_amounts.add(base_amount)

    if base_amount >= discount_min_amount:
        max_discount = int(base_amount * max_discount_pct / 100)
        for offset in collision_offsets:
            if offset < 0 and abs(offset) > max_discount:
                continue
            amt = base_amount + offset
            if amt >= MIN_PAYABLE_AMOUNT and amt not in seen_amounts:
                candidates.append((amt, offset))
                seen_amounts.add(amt)
    else:
        for offset in small_amount_offsets:
            if offset <= 0:
                continue
            amt = base_amount + offset
            if amt >= MIN_PAYABLE_AMOUNT and amt not in seen_amounts:
                candidates.append((amt, offset))
                seen_amounts.add(amt)

    return candidates


def describe_offset(price_offset: int) -> tuple[str, str]:
    """Return human-readable (label, formatted_amount) for price_offset."""
    if price_offset < 0:
        return ("🎁 Diskon Instan", f"-Rp {abs(price_offset):,}")
    if price_offset > 0:
        return ("⚙️ Biaya Layanan", f"+Rp {price_offset:,}")
    return ("", "")


@dataclass
class _SlotLock:
    payment_method: str
    amount: int
    order_id: str
    user_id: int
    locked_until: datetime
    created_at: datetime


@dataclass
class SlotAllocationResult:
    success: bool
    order: Optional[Order] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    existing_order_id: Optional[str] = None


class InMemorySlotLockStore:
    """In-memory slot lock store mirroring PostgreSQL payment_amount_locks semantics."""

    def __init__(self) -> None:
        self._locks: dict[tuple[str, int], _SlotLock] = {}
        self._orders: dict[str, Order] = {}

    @staticmethod
    def _utc_now(now: Optional[datetime] = None) -> datetime:
        if now is None:
            return datetime.now(timezone.utc)
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def cleanup_expired_locks(
        self,
        payment_method: str = "shopeepay",
        now: Optional[datetime] = None,
    ) -> int:
        current = self._utc_now(now)
        expired_keys = [
            key
            for key, lock in self._locks.items()
            if lock.payment_method == payment_method and lock.locked_until <= current
        ]
        for key in expired_keys:
            del self._locks[key]
        return len(expired_keys)

    def is_amount_locked(
        self,
        amount: int,
        payment_method: str = "shopeepay",
        now: Optional[datetime] = None,
    ) -> bool:
        current = self._utc_now(now)
        lock = self._locks.get((payment_method, amount))
        return lock is not None and lock.locked_until > current

    def create_order_with_slot(
        self,
        user_id: int,
        product_id: int,
        quantity: int,
        base_amount: int,
        payment_method: str = "shopeepay",
        variant_id: Optional[int] = None,
        lock_minutes: int = 5,
        cooldown_minutes: int = 1,
        collision_offsets: Iterable[int] = (-500, -200, 500, -1000),
        small_amount_offsets: Iterable[int] = (100, 200, 500),
        discount_min_amount: int = 10000,
        max_discount_pct: int = 15,
        now: Optional[datetime] = None,
    ) -> SlotAllocationResult:
        if base_amount < MIN_PAYABLE_AMOUNT:
            return SlotAllocationResult(
                success=False,
                error_code="AMOUNT_TOO_LOW",
                error_message=f"Minimal transaksi Rp {MIN_PAYABLE_AMOUNT:,}.",
            )

        current = self._utc_now(now)

        # 1. Remove expired locks
        self.cleanup_expired_locks(payment_method=payment_method, now=current)

        # 2. Auto-cancel user's expired pending orders (keep locks until locked_until!)
        for order in self._orders.values():
            if (
                order.user_id == user_id
                and order.payment_method == payment_method
                and order.status == "pending"
                and order.expires_at is not None
                and self._utc_now(order.expires_at) <= current
            ):
                order.status = "cancelled"
                order.updated_at = current

        # 3. Anti-abuse: block if user still has an active pending order
        for order in self._orders.values():
            if (
                order.user_id == user_id
                and order.payment_method == payment_method
                and order.status == "pending"
                and (order.expires_at is None or self._utc_now(order.expires_at) > current)
            ):
                return SlotAllocationResult(
                    success=False,
                    error_code="USER_HAS_PENDING",
                    existing_order_id=order.id,
                    error_message=(
                        f"Kamu masih punya pembayaran ShopeePay aktif "
                        f"(ID: {order.id[:8]}). Selesaikan atau /cancel {order.id[:8]} dulu."
                    ),
                )

        # 4. Try candidate amounts in priority order
        candidates = build_candidate_amounts(
            base_amount=base_amount,
            collision_offsets=collision_offsets,
            small_amount_offsets=small_amount_offsets,
            discount_min_amount=discount_min_amount,
            max_discount_pct=max_discount_pct,
        )

        expires_at = current + timedelta(minutes=lock_minutes)
        locked_until = expires_at + timedelta(minutes=cooldown_minutes)

        for payable_amount, price_offset in candidates:
            key = (payment_method, payable_amount)
            existing_lock = self._locks.get(key)
            if existing_lock is not None and existing_lock.locked_until > current:
                continue

            order_id = str(uuid4())
            order = Order(
                id=order_id,
                user_id=user_id,
                product_id=product_id,
                variant_id=variant_id,
                quantity=quantity,
                total_price=base_amount,
                payable_amount=payable_amount,
                price_offset=price_offset,
                expires_at=expires_at,
                status="pending",
                payment_method=payment_method,
                created_at=current,
                updated_at=current,
            )
            self._orders[order_id] = order
            self._locks[key] = _SlotLock(
                payment_method=payment_method,
                amount=payable_amount,
                order_id=order_id,
                user_id=user_id,
                locked_until=locked_until,
                created_at=current,
            )
            return SlotAllocationResult(success=True, order=order)

        return SlotAllocationResult(
            success=False,
            error_code="SLOTS_FULL",
            error_message=(
                "Semua slot nominal antrean pembayaran sedang penuh. "
                "Silakan coba lagi beberapa menit atau ubah jumlah barang."
            ),
        )

    def release_by_order(self, order_id: str) -> int:
        keys = [k for k, lock in self._locks.items() if lock.order_id == order_id]
        for key in keys:
            del self._locks[key]
        return len(keys)

    def expire_order(self, order_id: str, now: Optional[datetime] = None) -> bool:
        """Mark order cancelled while intentionally keeping payment lock until locked_until."""
        order = self._orders.get(order_id)
        if not order or order.status != "pending":
            return False
        order.status = "cancelled"
        order.updated_at = self._utc_now(now)
        return True

    def get_pending_orders(
        self,
        payment_method: str = "shopeepay",
        now: Optional[datetime] = None,
    ) -> list[Order]:
        current = self._utc_now(now)
        pending = [
            order
            for order in self._orders.values()
            if order.payment_method == payment_method
            and order.status == "pending"
            and (order.expires_at is None or self._utc_now(order.expires_at) > current)
        ]
        pending.sort(key=lambda o: o.created_at)
        return pending

    def complete_order(
        self,
        order_id: str,
        payment_ref: str = "",
        payment_method: str = "shopeepay",
        now: Optional[datetime] = None,
    ) -> Optional[Order]:
        order = self._orders.get(order_id)
        if not order or order.status != "pending" or order.payment_method != payment_method:
            return None
        current = self._utc_now(now)
        order.status = "paid"
        if payment_ref:
            order.payment_ref = payment_ref
        order.updated_at = current
        self.release_by_order(order_id)
        return order
