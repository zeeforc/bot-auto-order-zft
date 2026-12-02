"""
Payment Provider Factory.

Berdasarkan PAYMENT_PROVIDER di .env, return provider yang aktif.
Supported: "janspayment", "shopeepay_web", "gopay_web", "pakasir", "tripay", "gopay"
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional

from config import settings
from .base import PaymentProvider
from .gopay_web import GoPayWebProvider
from .janspayment import JansPaymentProvider
from .shopeepay_web import ShopeePayWebProvider

logger = logging.getLogger(__name__)

_provider: Optional[PaymentProvider] = None
_janspayment_provider: Optional[JansPaymentProvider] = None
_shopeepay_provider: Optional[ShopeePayWebProvider] = None


def _persist_env_key(key: str, value: str) -> None:
    """Persist runtime setting to .env if file exists."""
    try:
        import dotenv

        env_path = Path(".env")
        if env_path.exists():
            dotenv.set_key(env_path, key, value)
            logger.info("[payment] ✅ %s updated in .env", key)
        else:
            logger.warning("[payment] .env file not found, runtime setting applied only.")
    except Exception as e:
        logger.error("[payment] Failed to write %s to .env: %s", key, e)


def get_active_provider_name() -> str:
    """Get the name of the currently active provider."""
    return getattr(
        settings,
        "_RUNTIME_PAYMENT_PROVIDER",
        getattr(settings, "PAYMENT_PROVIDER", "tripay"),
    ).lower()


def set_active_provider(name: str) -> None:
    """Set the active payment provider at runtime and save to .env."""
    global _provider
    normalized = name.strip().lower()
    setattr(settings, "_RUNTIME_PAYMENT_PROVIDER", normalized)
    setattr(settings, "PAYMENT_PROVIDER", normalized)
    _provider = None
    _persist_env_key("PAYMENT_PROVIDER", normalized)


def set_janspayment_api_key(api_key: str) -> None:
    """Update JansPayment API key at runtime and persist to .env."""
    global _provider, _janspayment_provider
    cleaned = api_key.strip()
    setattr(settings, "_RUNTIME_JANSPAYMENT_API_KEY", cleaned)
    setattr(settings, "JANSPAYMENT_API_KEY", cleaned)
    _janspayment_provider = None
    if get_active_provider_name() == "janspayment":
        _provider = None
    _persist_env_key("JANSPAYMENT_API_KEY", cleaned)


def set_shopeepay_cookie(cookie: str) -> None:
    """Update ShopeePay cookie at runtime and persist to .env."""
    global _provider, _shopeepay_provider
    cleaned = cookie.strip()
    setattr(settings, "_RUNTIME_SHOPEEPAY_COOKIE", cleaned)
    setattr(settings, "SHOPEEPAY_COOKIE", cleaned)
    _persist_env_key("SHOPEEPAY_COOKIE", cleaned)


def set_shopeepay_proxy(proxy_url: str) -> None:
    """Update ShopeePay proxy URL at runtime and persist to .env (empty string disables)."""
    cleaned = proxy_url.strip()
    setattr(settings, "_RUNTIME_SHOPEEPAY_PROXY_URL", cleaned)
    setattr(settings, "SHOPEEPAY_PROXY_URL", cleaned)
    _persist_env_key("SHOPEEPAY_PROXY_URL", cleaned)


def set_shopeepay_poll_interval(seconds: int) -> None:
    """Update ShopeePay polling interval (seconds) at runtime and persist to .env."""
    val = max(5, min(int(seconds), 60))
    setattr(settings, "_RUNTIME_SHOPEEPAY_POLL_INTERVAL_SECONDS", val)
    setattr(settings, "SHOPEEPAY_POLL_INTERVAL_SECONDS", val)
    _persist_env_key("SHOPEEPAY_POLL_INTERVAL_SECONDS", str(val))


def set_shopeepay_curl_config(parsed: dict[str, Any]) -> list[str]:
    """Apply parsed Copy-as-cURL values (URL, method, cookie, headers, body) at runtime + .env."""
    updated: list[str] = []

    url = (parsed.get("url") or "").strip()
    if url:
        setattr(settings, "_RUNTIME_SHOPEEPAY_API_URL", url)
        setattr(settings, "SHOPEEPAY_API_URL", url)
        _persist_env_key("SHOPEEPAY_API_URL", url)
        updated.append("API URL")

    method = (parsed.get("method") or "").strip().upper()
    if method in ("GET", "POST"):
        setattr(settings, "_RUNTIME_SHOPEEPAY_HTTP_METHOD", method)
        setattr(settings, "SHOPEEPAY_HTTP_METHOD", method)
        _persist_env_key("SHOPEEPAY_HTTP_METHOD", method)
        updated.append(f"Method ({method})")

    cookie = (parsed.get("cookie") or "").strip()
    if cookie:
        set_shopeepay_cookie(cookie)
        updated.append(f"Cookie ({len(cookie)} chars)")

    extra_headers = parsed.get("extra_headers")
    if isinstance(extra_headers, dict) and extra_headers:
        headers_json = json.dumps(extra_headers, ensure_ascii=False)
        setattr(settings, "_RUNTIME_SHOPEEPAY_EXTRA_HEADERS", headers_json)
        setattr(settings, "SHOPEEPAY_EXTRA_HEADERS", headers_json)
        _persist_env_key("SHOPEEPAY_EXTRA_HEADERS", headers_json)
        updated.append(f"Headers ({', '.join(extra_headers.keys())})")

    body = (parsed.get("body") or "").strip()
    if body:
        setattr(settings, "_RUNTIME_SHOPEEPAY_REQUEST_BODY", body)
        setattr(settings, "SHOPEEPAY_REQUEST_BODY", body)
        _persist_env_key("SHOPEEPAY_REQUEST_BODY", body)
        updated.append("Request Body + Token")

    return updated


def get_janspayment_provider() -> Optional[JansPaymentProvider]:
    """Get singleton JansPaymentProvider (auto re-init if API key or base URL changed)."""
    global _janspayment_provider

    base_url = getattr(settings, "JANSPAYMENT_BASE_URL", "https://janspayment.com") or "https://janspayment.com"
    api_key = getattr(
        settings,
        "_RUNTIME_JANSPAYMENT_API_KEY",
        getattr(settings, "JANSPAYMENT_API_KEY", ""),
    )
    webhook_secret = getattr(settings, "JANSPAYMENT_WEBHOOK_SECRET", "")
    callback_url = getattr(settings, "JANSPAYMENT_CALLBACK_URL", "")

    if not api_key:
        logger.warning("[payment] JansPayment belum di-configure (JANSPAYMENT_API_KEY kosong)")
        _janspayment_provider = None
        return None

    if (
        _janspayment_provider is not None
        and _janspayment_provider.api_key == api_key
        and _janspayment_provider.base_url == base_url.rstrip("/")
        and _janspayment_provider.webhook_secret == webhook_secret
        and _janspayment_provider.callback_url == callback_url
    ):
        return _janspayment_provider

    _janspayment_provider = JansPaymentProvider(
        base_url=base_url,
        api_key=api_key,
        webhook_secret=webhook_secret,
        callback_url=callback_url,
    )
    logger.info("[payment] ✅ JansPaymentProvider initialized (base_url=%s)", base_url)
    return _janspayment_provider


def get_shopeepay_provider() -> ShopeePayWebProvider:
    """Get singleton ShopeePayWebProvider."""
    global _shopeepay_provider
    if _shopeepay_provider is None:
        _shopeepay_provider = ShopeePayWebProvider()
        logger.info("[payment] ✅ ShopeePayWebProvider initialized")
    return _shopeepay_provider


def get_active_provider() -> Optional[PaymentProvider]:
    """Get singleton payment provider berdasarkan config.

    Returns:
        PaymentProvider instance, atau None jika belum di-configure.
    """
    global _provider

    provider_name = get_active_provider_name()

    if provider_name == "janspayment":
        _provider = get_janspayment_provider()
        return _provider
    if provider_name == "shopeepay_web":
        _provider = get_shopeepay_provider()
        return _provider

    if _provider is not None:
        return _provider

    if provider_name == "pakasir":
        _provider = _init_pakasir()
    elif provider_name == "tripay":
        _provider = _init_tripay()
    elif provider_name == "gopay":
        _provider = _init_gopay()
    elif provider_name == "gopay_web":
        _provider = GoPayWebProvider()
    else:
        logger.error("[payment] Unknown PAYMENT_PROVIDER: %s", provider_name)
        return None

    return _provider


def _init_pakasir() -> Optional[PaymentProvider]:
    """Initialize Pakasir provider (v2)."""
    base_url = getattr(settings, "PAKASIR_BASE_URL", "")
    project_slug = getattr(settings, "PAKASIR_PROJECT_SLUG", "")
    api_key = getattr(settings, "PAKASIR_API_KEY", "")
    method = getattr(settings, "PAKASIR_PAYMENT_METHOD", "qris")
    webhook_secret = getattr(settings, "PAKASIR_WEBHOOK_SECRET", "")

    if not project_slug or not api_key:
        logger.warning("[payment] Pakasir belum di-configure (missing slug/api_key)")
        return None

    from .pakasir import PakasirProvider
    provider = PakasirProvider(
        base_url=base_url or "https://app.pakasir.com",
        project_slug=project_slug,
        api_key=api_key,
        payment_method=method,
        webhook_secret=webhook_secret,
    )
    logger.info(
        "[payment] ✅ PakasirProvider initialized v2 (project=%s, method=%s)",
        project_slug, method,
    )
    return provider


def _init_tripay() -> Optional[PaymentProvider]:
    """Initialize Tripay provider (wrapped as PaymentProvider interface)."""
    from .tripay import get_tripay_client
    tripay = get_tripay_client()

    if not tripay:
        return None

    # Wrap TripayClient ke PaymentProvider interface
    from .tripay_adapter import TripayAdapter
    adapter = TripayAdapter(tripay)
    logger.info("[payment] ✅ TripayAdapter initialized")
    return adapter


def _init_gopay() -> Optional[PaymentProvider]:
    """Initialize GoPay Custom QRIS provider (local EMVCo generation)."""
    static_qris = getattr(settings, "GOPAY_STATIC_QRIS", "")

    if not static_qris:
        logger.warning(
            "[payment] GoPay belum di-configure (GOPAY_STATIC_QRIS kosong). "
            "Isi dengan full EMVCo string dari QRIS statis merchant GoPay."
        )
        return None

    from .gopay_qris import GopayProvider
    provider = GopayProvider(static_qris=static_qris)
    logger.info("[payment] ✅ GopayProvider initialized (qris_len=%s)", len(static_qris))
    return provider

