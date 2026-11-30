-- =====================================================================
-- Migration 007: Payment Amount Locks, Order Expiry, Payable Amount & Offset
-- Target  : PostgreSQL 14+ / Supabase
-- =====================================================================

-- 1. Extend orders table
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payable_amount BIGINT;

UPDATE orders
   SET payable_amount = total_price
 WHERE payable_amount IS NULL;

ALTER TABLE orders ADD COLUMN IF NOT EXISTS price_offset BIGINT NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;

-- Partial indexes for fast pending order checks & expiry cleanup
CREATE INDEX IF NOT EXISTS idx_orders_user_method_pending
    ON orders (user_id, payment_method)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_orders_method_payable_pending
    ON orders (payment_method, payable_amount, created_at)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_orders_expires_pending
    ON orders (expires_at)
    WHERE status = 'pending' AND expires_at IS NOT NULL;

-- 2. Create payment_amount_locks table (atomic 1 amount = 1 active queue per method)
CREATE TABLE IF NOT EXISTS payment_amount_locks (
    payment_method VARCHAR(32) NOT NULL,
    amount         BIGINT      NOT NULL CHECK (amount > 0),
    order_id       VARCHAR(64) NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    user_id        BIGINT      NOT NULL,
    locked_until   TIMESTAMPTZ NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (payment_method, amount)
);

CREATE INDEX IF NOT EXISTS idx_payment_amount_locks_order_id
    ON payment_amount_locks (order_id);

CREATE INDEX IF NOT EXISTS idx_payment_amount_locks_method_until
    ON payment_amount_locks (payment_method, locked_until);
