"""
Configuration settings untuk Bot Auto Order
Konfigurasi env, token, api keys
"""
import os
from dotenv import load_dotenv

load_dotenv()

# Telegram Configuration
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_WEBHOOK_URL = os.getenv("TELEGRAM_WEBHOOK_URL", "")

# Database Configuration
DATABASE_URL = os.getenv("DATABASE_URL", "")
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")

# Tripay Configuration
TRIPAY_API_KEY = os.getenv("TRIPAY_API_KEY", "")
TRIPAY_API_SECRET = os.getenv("TRIPAY_API_SECRET", "")
TRIPAY_MERCHANT_CODE = os.getenv("TRIPAY_MERCHANT_CODE", "")

# Application Configuration
DEBUG = os.getenv("DEBUG", "False").lower() == "true"
ENVIRONMENT = os.getenv("ENVIRONMENT", "development")

# Admin Configuration
ADMIN_IDS: list[int] = [
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()
]

# Payment Configuration
QRIS_METHOD = os.getenv("QRIS_METHOD", "QRIS")  # Default: QRIS (no fee)
PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "tripay")  # tripay / pakasir

# Pakasir Configuration
PAKASIR_BASE_URL = os.getenv("PAKASIR_BASE_URL", "https://app.pakasir.com")
PAKASIR_PROJECT_SLUG = os.getenv("PAKASIR_PROJECT_SLUG", "")
PAKASIR_API_KEY = os.getenv("PAKASIR_API_KEY", "")
PAKASIR_PAYMENT_METHOD = os.getenv("PAKASIR_PAYMENT_METHOD", "qris")
PAKASIR_WEBHOOK_SECRET = os.getenv("PAKASIR_WEBHOOK_SECRET", "")

# Webhook Configuration
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
WEBHOOK_PORT = int(os.getenv("WEBHOOK_PORT", "8080"))

# Store Contact (untuk pesan delivery/support)
STORE_CONTACT = os.getenv("STORE_CONTACT", "@zoroaze")

# GoPay Custom QRIS (MacroDroid Mode)
GOPAY_STATIC_QRIS = os.getenv("GOPAY_STATIC_QRIS", "")
GOPAY_WEBHOOK_SECRET = os.getenv("GOPAY_WEBHOOK_SECRET", "")

# GoBiz Web API / GoPay Gateway (Auto-Refresh Mode)
GOBIZ_API_URL = os.getenv("GOBIZ_API_URL", "")
GOPAY_GATEWAY_URL = os.getenv("GOPAY_GATEWAY_URL", "http://127.0.0.1:3000")
GOPAY_GATEWAY_API_KEY = os.getenv("GOPAY_GATEWAY_API_KEY", "")

# JansPayment Configuration
JANSPAYMENT_BASE_URL = os.getenv("JANSPAYMENT_BASE_URL", "https://janspayment.com")
JANSPAYMENT_API_KEY = os.getenv("JANSPAYMENT_API_KEY", "")
JANSPAYMENT_WEBHOOK_SECRET = os.getenv("JANSPAYMENT_WEBHOOK_SECRET", "")
JANSPAYMENT_CALLBACK_URL = os.getenv("JANSPAYMENT_CALLBACK_URL", "")
JANSPAYMENT_POLL_INTERVAL_SECONDS = int(os.getenv("JANSPAYMENT_POLL_INTERVAL_SECONDS", "5"))

# ShopeePay Static QRIS & Web Portal Configuration
SHOPEEPAY_STATIC_QRIS = os.getenv("SHOPEEPAY_STATIC_QRIS", "")
SHOPEEPAY_API_URL = os.getenv("SHOPEEPAY_API_URL", "")
SHOPEEPAY_HTTP_METHOD = os.getenv("SHOPEEPAY_HTTP_METHOD", "GET")
SHOPEEPAY_REQUEST_BODY = os.getenv("SHOPEEPAY_REQUEST_BODY", "")
SHOPEEPAY_COOKIE = os.getenv("SHOPEEPAY_COOKIE", "")
SHOPEEPAY_EXTRA_HEADERS = os.getenv("SHOPEEPAY_EXTRA_HEADERS", "")
SHOPEEPAY_PROXY_URL = os.getenv("SHOPEEPAY_PROXY_URL", "")
SHOPEEPAY_TRANSACTIONS_PATH = os.getenv("SHOPEEPAY_TRANSACTIONS_PATH", "")
SHOPEEPAY_AMOUNT_FIELD = os.getenv("SHOPEEPAY_AMOUNT_FIELD", "")
SHOPEEPAY_AMOUNT_DIVISOR = float(os.getenv("SHOPEEPAY_AMOUNT_DIVISOR", "1"))
SHOPEEPAY_TIME_FIELD = os.getenv("SHOPEEPAY_TIME_FIELD", "")
SHOPEEPAY_STATUS_FIELD = os.getenv("SHOPEEPAY_STATUS_FIELD", "")
SHOPEEPAY_SUCCESS_STATUSES = os.getenv(
    "SHOPEEPAY_SUCCESS_STATUSES",
    "success,completed,paid,settlement,settled,1,2,3",
)
SHOPEEPAY_TX_ID_FIELD = os.getenv("SHOPEEPAY_TX_ID_FIELD", "")
SHOPEEPAY_LOCK_MINUTES = int(os.getenv("SHOPEEPAY_LOCK_MINUTES", "5"))
SHOPEEPAY_COOLDOWN_MINUTES = int(os.getenv("SHOPEEPAY_COOLDOWN_MINUTES", "1"))
SHOPEEPAY_POLL_INTERVAL_SECONDS = int(os.getenv("SHOPEEPAY_POLL_INTERVAL_SECONDS", "7"))
SHOPEEPAY_DISCOUNT_MIN_AMOUNT = int(os.getenv("SHOPEEPAY_DISCOUNT_MIN_AMOUNT", "10000"))
SHOPEEPAY_MAX_DISCOUNT_PCT = int(os.getenv("SHOPEEPAY_MAX_DISCOUNT_PCT", "15"))
SHOPEEPAY_COLLISION_OFFSETS = os.getenv("SHOPEEPAY_COLLISION_OFFSETS", "-500,-200,500,-1000")
SHOPEEPAY_SMALL_AMOUNT_OFFSETS = os.getenv("SHOPEEPAY_SMALL_AMOUNT_OFFSETS", "100,200,500")
SHOPEEPAY_SESSION_ALERT_COOLDOWN_SECONDS = int(
    os.getenv("SHOPEEPAY_SESSION_ALERT_COOLDOWN_SECONDS", "900")
)

if not BOT_TOKEN:
    raise ValueError("Token Telegram bot tidak ditemukan! Pastikan sudah di-set di file .env")