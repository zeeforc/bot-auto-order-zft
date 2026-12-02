"""Pluggable ShopeePay Web Portal Payment Provider."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shlex
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from dateutil import parser as date_parser

from config import settings
from .base import CallbackData, PaymentProvider, PaymentResult
from .qris_utils import build_dynamic_qris

logger = logging.getLogger(__name__)

_WIB = timezone(timedelta(hours=7))

_DEFAULT_TRANSACTIONS_PATHS = (
    "data.transactions",
    "data.transaction_list",
    "data.tx_list",
    "data.list",
    "data.items",
    "data.records",
    "data.orders",
    "transactions",
    "transaction_list",
    "list",
    "items",
    "records",
    "data",
)

_DEFAULT_AMOUNT_FIELDS = (
    "amount",
    "gross_amount",
    "total_amount",
    "net_amount",
    "paid_amount",
    "transaction_amount",
    "nominal",
    "value",
)

_DEFAULT_TIME_FIELDS = (
    "created_at",
    "create_time",
    "createTime",
    "transaction_time",
    "paid_at",
    "timestamp",
    "ctime",
    "time",
    "updated_at",
)

_DEFAULT_STATUS_FIELDS = (
    "status",
    "tx_status",
    "transaction_status",
    "state",
    "order_status",
)

_DEFAULT_TX_ID_FIELDS = (
    "tx_id",
    "transaction_id",
    "transactionId",
    "trx_id",
    "id",
    "reference_id",
    "order_sn",
    "sn",
    "ref_id",
)

_DEBIT_KEYWORDS = {
    "debit",
    "out",
    "outgoing",
    "withdraw",
    "withdrawal",
    "refund",
    "payout",
    "cashout",
    "transfer_out",
    "expense",
}

_SESSION_ERROR_KEYWORDS = (
    "unauthorized",
    "unauthenticated",
    "session expired",
    "session_expired",
    "token expired",
    "not login",
    "not_login",
    "login required",
    "please login",
    "invalid cookie",
    "cookie expired",
    "captcha",
    "forbidden",
    "access denied",
)


def _get_nested(obj: Any, dot_path: str) -> Any:
    current = obj
    for part in dot_path.split("."):
        if not part:
            continue
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return None
    return current


def parse_indonesian_amount(raw: Any, divisor: float = 1.0) -> Optional[int]:
    """Parse amount from int/float/string (including Indonesian Rp formatting) and apply divisor."""
    if raw is None or isinstance(raw, bool):
        return None

    divisor_val = float(divisor) if divisor else 1.0
    if divisor_val <= 0:
        divisor_val = 1.0

    if isinstance(raw, (int, float)):
        val = float(raw) / divisor_val
        return int(round(val))

    text = str(raw).strip()
    if not text:
        return None

    # Strip currency prefix & whitespace
    cleaned = re.sub(r"(?i)^(rp\.?|idr)\s*", "", text).strip()
    cleaned = cleaned.replace(" ", "")
    if not cleaned:
        return None

    negative = cleaned.startswith("-")
    if negative:
        cleaned = cleaned[1:]

    # Keep only digits, dots, commas
    if not re.fullmatch(r"[\d.,]+", cleaned):
        digits_match = re.search(r"[\d.,]+", cleaned)
        if not digits_match:
            return None
        cleaned = digits_match.group(0)

    if "." in cleaned and "," in cleaned:
        last_dot = cleaned.rfind(".")
        last_comma = cleaned.rfind(",")
        if last_comma > last_dot:
            # 10.000,00 -> dot thousands, comma decimal
            normalized = cleaned.replace(".", "").replace(",", ".")
        else:
            # 10,000.00 -> comma thousands, dot decimal
            normalized = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            normalized = cleaned.replace(",", ".")
        else:
            normalized = cleaned.replace(",", "")
    elif "." in cleaned:
        parts = cleaned.split(".")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            normalized = cleaned
        else:
            normalized = cleaned.replace(".", "")
    else:
        normalized = cleaned

    try:
        numeric = float(normalized)
    except ValueError:
        return None

    if negative:
        numeric = -numeric

    return int(round(numeric / divisor_val))


def parse_shopee_timestamp(raw: Any) -> Optional[datetime]:
    """Parse Unix seconds, Unix ms (> 1e11), or ISO-8601 timestamp into UTC datetime."""
    if raw is None or isinstance(raw, bool):
        return None

    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=_WIB).astimezone(timezone.utc)
        return raw.astimezone(timezone.utc)

    if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip().isdigit()):
        num = float(raw)
        if num <= 0:
            return None
        if num > 1e11:
            num = num / 1000.0
        return datetime.fromtimestamp(num, tz=timezone.utc)

    text = str(raw).strip()
    if not text:
        return None

    try:
        dt = date_parser.isoparse(text)
    except (ValueError, TypeError):
        try:
            dt = date_parser.parse(text)
        except (ValueError, TypeError):
            return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_WIB)
    return dt.astimezone(timezone.utc)


def detect_session_expiry(
    status_code: int,
    headers: Optional[dict[str, str]] = None,
    body_text: str = "",
    parsed_json: Any = None,
) -> tuple[bool, str]:
    """Detect whether HTTP response indicates expired session / login / CAPTCHA."""
    if 300 <= status_code < 400:
        return True, f"HTTP redirect {status_code} (kemungkinan redirect ke halaman login)"

    if status_code in (401, 403, 429):
        return True, f"HTTP {status_code} (unauthorized / forbidden / rate-limited)"

    lower_headers = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    content_type = lower_headers.get("content-type", "")
    body_sample = (body_text or "").lstrip()
    body_lower = body_sample[:1000].lower()

    if "text/html" in content_type or body_lower.startswith("<!doctype html") or body_lower.startswith("<html"):
        return True, "Response HTML diterima (halaman login atau CAPTCHA)"

    if parsed_json is None and body_sample.startswith("{"):
        try:
            parsed_json = json.loads(body_text)
        except Exception:
            parsed_json = None

    if isinstance(parsed_json, dict):
        code_val = parsed_json.get("error_code", parsed_json.get("code", parsed_json.get("error")))
        msg_parts = [
            str(parsed_json.get("message", "")),
            str(parsed_json.get("msg", "")),
            str(parsed_json.get("error_msg", "")),
            str(parsed_json.get("err_msg", "")),
            str(parsed_json.get("error", "")) if isinstance(parsed_json.get("error"), str) else "",
        ]
        combined = " ".join(msg_parts).lower()

        if any(kw in combined for kw in _SESSION_ERROR_KEYWORDS):
            return True, f"API error: {combined.strip()[:120]}"

        if code_val in (401, 403, "401", "403", "UNAUTHORIZED", "SESSION_EXPIRED"):
            return True, f"API error code={code_val}"

    return False, ""


def _extract_tx_list(data: Any, transactions_path: str = "") -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]

    if not isinstance(data, dict):
        return []

    if transactions_path:
        val = _get_nested(data, transactions_path)
        if isinstance(val, list):
            return [item for item in val if isinstance(item, dict)]
        return []

    for path in _DEFAULT_TRANSACTIONS_PATHS:
        val = _get_nested(data, path)
        if isinstance(val, list):
            return [item for item in val if isinstance(item, dict)]

    return []


def _first_present(item: dict[str, Any], configured: str, fallbacks: tuple[str, ...]) -> Any:
    if configured:
        val = _get_nested(item, configured) if "." in configured else item.get(configured)
        if val is not None:
            return val
    for field in fallbacks:
        if field in item and item[field] is not None:
            return item[field]
    return None


def parse_shopee_transactions(
    data: Any,
    transactions_path: str = "",
    amount_field: str = "",
    amount_divisor: float = 1.0,
    time_field: str = "",
    status_field: str = "",
    success_statuses: str = "success,completed,paid,settlement,settled,1,2,3",
    tx_id_field: str = "",
) -> list[dict[str, Any]]:
    """Parse raw ShopeePay portal response into normalized incoming transactions."""
    raw_list = _extract_tx_list(data, transactions_path=transactions_path)
    allowed_statuses = {
        s.strip().lower() for s in (success_statuses or "").split(",") if s.strip()
    }

    parsed: list[dict[str, Any]] = []
    for item in raw_list:
        # 1. Skip outgoing / debit / withdraw / refund transactions
        direction_raw = (
            item.get("type")
            or item.get("direction")
            or item.get("tx_type")
            or item.get("transaction_type")
            or item.get("flow")
            or item.get("debit_credit")
            or ""
        )
        direction_str = str(direction_raw).strip().lower()
        if direction_str and any(kw in direction_str for kw in _DEBIT_KEYWORDS):
            continue

        # 2. Filter by status if status field exists
        raw_status = _first_present(item, status_field, _DEFAULT_STATUS_FIELDS)
        if raw_status is not None and allowed_statuses:
            status_norm = str(raw_status).strip().lower()
            if status_norm not in allowed_statuses:
                continue

        # 3. Parse amount
        raw_amount = _first_present(item, amount_field, _DEFAULT_AMOUNT_FIELDS)
        amount = parse_indonesian_amount(raw_amount, divisor=amount_divisor)
        if amount is None or amount <= 0:
            continue

        # 4. Parse timestamp
        raw_time = _first_present(item, time_field, _DEFAULT_TIME_FIELDS)
        ts = parse_shopee_timestamp(raw_time)

        # 5. Extract tx_id or generate SHA-256 fingerprint
        raw_tx_id = _first_present(item, tx_id_field, _DEFAULT_TX_ID_FIELDS)
        if raw_tx_id is not None and str(raw_tx_id).strip():
            tx_id = str(raw_tx_id).strip()
        else:
            fingerprint_src = json.dumps(item, sort_keys=True, default=str)
            tx_id = hashlib.sha256(fingerprint_src.encode("utf-8")).hexdigest()[:24]

        parsed.append(
            {
                "tx_id": tx_id,
                "amount": amount,
                "timestamp": ts,
                "status": str(raw_status) if raw_status is not None else "",
                "raw": item,
            }
        )

    return parsed


_CURL_KEEP_HEADERS = {
    "user-agent",
    "origin",
    "referer",
    "authorization",
    "x-csrftoken",
    "x-csrf-token",
    "x-token",
    "x-timestamp-ms",
    "x-sap-ri",
    "x-sap-sec",
}


def parse_curl_command(curl_text: str) -> dict[str, Any]:
    """Extract URL, HTTP method, cookie, browser headers, and body template from Copy-as-cURL."""
    cleaned = re.sub(r"\\\r?\n", " ", (curl_text or "").strip())
    if not cleaned:
        raise ValueError("Teks cURL kosong.")

    tokens = shlex.split(cleaned)
    if not tokens:
        raise ValueError("Format cURL tidak valid.")

    url = ""
    method = ""
    cookie = ""
    extra_headers: dict[str, str] = {}
    body = ""

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "curl":
            i += 1
            continue
        if tok in ("-X", "--request") and i + 1 < len(tokens):
            method = tokens[i + 1].upper()
            i += 2
            continue
        if tok == "--url" and i + 1 < len(tokens):
            url = tokens[i + 1]
            i += 2
            continue
        if tok in ("-H", "--header") and i + 1 < len(tokens):
            raw_hdr = tokens[i + 1]
            if ":" in raw_hdr:
                name, val = raw_hdr.split(":", 1)
                name_clean = name.strip()
                val_clean = val.strip()
                name_lower = name_clean.lower()
                if name_lower == "cookie":
                    cookie = val_clean
                elif name_lower in _CURL_KEEP_HEADERS and val_clean:
                    if name_lower == "x-timestamp-ms":
                        extra_headers[name_clean] = "{timestamp_ms}"
                    else:
                        extra_headers[name_clean] = val_clean
            i += 2
            continue
        if tok in ("-b", "--cookie") and i + 1 < len(tokens):
            cookie = tokens[i + 1].strip()
            i += 2
            continue
        if tok in ("-A", "--user-agent") and i + 1 < len(tokens):
            extra_headers["User-Agent"] = tokens[i + 1].strip()
            i += 2
            continue
        if tok in ("-e", "--referer") and i + 1 < len(tokens):
            extra_headers["Referer"] = tokens[i + 1].strip()
            i += 2
            continue
        if tok in ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode") and i + 1 < len(tokens):
            body = tokens[i + 1]
            if not method:
                method = "POST"
            i += 2
            continue
        if tok.startswith(("http://", "https://")) and not url:
            url = tok
            i += 1
            continue
        i += 1

    if not url and not cookie and not body:
        raise ValueError("Tidak ditemukan URL, Cookie, atau Body dari cURL tersebut.")

    if not method:
        method = "POST" if body else "GET"

    if body:
        body = re.sub(r'("startTime"\s*:\s*)\d+', r"\g<1>{start_ts}", body)
        body = re.sub(r'("endTime"\s*:\s*)\d+', r"\g<1>{end_ts}", body)
        body = re.sub(r'("start_time"\s*:\s*)\d+', r"\g<1>{start_ts}", body)
        body = re.sub(r'("end_time"\s*:\s*)\d+', r"\g<1>{end_ts}", body)

    return {
        "url": url,
        "method": method,
        "cookie": cookie,
        "extra_headers": extra_headers,
        "body": body,
    }


class ShopeePayWebProvider(PaymentProvider):
    """ShopeePay Static QRIS + Pluggable Web Portal Poller Provider."""

    CLAIMED_TTL_SECONDS = 24 * 60 * 60

    def __init__(self) -> None:
        self._claimed_tx_ids: dict[str, float] = {}

    @property
    def name(self) -> str:
        return "ShopeePay QRIS"

    def _get_static_qris(self) -> str:
        return getattr(
            settings,
            "_RUNTIME_SHOPEEPAY_STATIC_QRIS",
            getattr(settings, "SHOPEEPAY_STATIC_QRIS", ""),
        )

    def _get_cookie(self) -> str:
        return getattr(
            settings,
            "_RUNTIME_SHOPEEPAY_COOKIE",
            getattr(settings, "SHOPEEPAY_COOKIE", ""),
        )

    def _prune_claimed(self) -> None:
        now = time.time()
        expired = [
            tx_id
            for tx_id, ts in self._claimed_tx_ids.items()
            if now - ts > self.CLAIMED_TTL_SECONDS
        ]
        for tx_id in expired:
            del self._claimed_tx_ids[tx_id]

    def is_claimed(self, tx_id: str) -> bool:
        self._prune_claimed()
        return tx_id in self._claimed_tx_ids

    def mark_claimed(self, tx_id: str) -> None:
        self._prune_claimed()
        if tx_id:
            self._claimed_tx_ids[tx_id] = time.time()

    async def create_payment(
        self,
        order_id: str,
        amount: int,
        product_name: str = "",
        user_id: int = 0,
    ) -> PaymentResult:
        static_qris = self._get_static_qris()
        if not static_qris:
            return PaymentResult(
                success=False,
                error="SHOPEEPAY_STATIC_QRIS belum dikonfigurasi di .env",
            )

        try:
            qris_string = build_dynamic_qris(static_qris, int(amount), force_dynamic=True)
            return PaymentResult(
                success=True,
                reference=order_id,
                merchant_ref=order_id,
                qr_string=qris_string,
                checkout_url="",
                amount=int(amount),
                fee=0,
                total_amount=int(amount),
                payment_method="shopeepay",
            )
        except Exception as e:
            logger.error("[shopeepay] Failed to build dynamic QRIS: %s", e)
            return PaymentResult(success=False, error=str(e))

    async def create_deposit(self, user_id: int, amount: int) -> PaymentResult:
        return PaymentResult(
            success=False,
            error="Deposit belum didukung via ShopeePay QRIS. Gunakan JansPayment atau Pakasir.",
        )

    async def verify_callback(self, data: dict[str, Any]) -> CallbackData | None:
        return None

    async def cancel_transaction(self, order_id: str, amount: int = 0) -> bool:
        return True

    @staticmethod
    def _get_setting(attr: str, default: Any = "") -> Any:
        runtime_val = getattr(settings, f"_RUNTIME_{attr}", None)
        if runtime_val is not None:
            return runtime_val
        return getattr(settings, attr, default)

    async def fetch_recent_transactions(self) -> dict[str, Any]:
        """Fetch and parse recent incoming transactions from ShopeePay portal endpoint."""
        api_url = str(self._get_setting("SHOPEEPAY_API_URL", "")).strip()
        if not api_url:
            return {
                "ok": False,
                "transactions": [],
                "session_expired": False,
                "error": "SHOPEEPAY_API_URL belum dikonfigurasi.",
            }

        method = str(self._get_setting("SHOPEEPAY_HTTP_METHOD", "GET")).strip().upper() or "GET"
        cookie = self._get_cookie().strip()
        extra_headers_raw = str(self._get_setting("SHOPEEPAY_EXTRA_HEADERS", "")).strip()
        proxy_url = str(self._get_setting("SHOPEEPAY_PROXY_URL", "")).strip() or None
        request_body_raw = str(self._get_setting("SHOPEEPAY_REQUEST_BODY", ""))

        headers: dict[str, str] = {
            "Accept": "application/json, text/plain, */*",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
        }
        if cookie:
            headers["Cookie"] = cookie

        now_ms = str(int(time.time() * 1000))
        if extra_headers_raw:
            try:
                extra = json.loads(extra_headers_raw)
                if isinstance(extra, dict):
                    existing_lower = {k.lower(): k for k in headers}
                    for k, v in extra.items():
                        key_str = str(k)
                        val_str = str(v).replace("{timestamp_ms}", now_ms)
                        prev_key = existing_lower.get(key_str.lower())
                        if prev_key and prev_key != key_str:
                            del headers[prev_key]
                        headers[key_str] = val_str
            except Exception as e:
                logger.warning("[shopeepay] Invalid SHOPEEPAY_EXTRA_HEADERS JSON: %s", e)

        end_ts = int(time.time())
        start_ts = end_ts - 3600

        try:
            client_kwargs: dict[str, Any] = {
                "follow_redirects": False,
                "timeout": 20.0,
            }
            if proxy_url:
                client_kwargs["proxy"] = proxy_url

            async with httpx.AsyncClient(**client_kwargs) as client:
                if method == "POST":
                    body_str = (
                        request_body_raw.replace("{start_ts}", str(start_ts))
                        .replace("{end_ts}", str(end_ts))
                    )
                    if body_str.strip():
                        try:
                            json_body = json.loads(body_str)
                            response = await client.post(api_url, headers=headers, json=json_body)
                        except json.JSONDecodeError:
                            response = await client.post(api_url, headers=headers, content=body_str)
                    else:
                        response = await client.post(api_url, headers=headers)
                else:
                    response = await client.get(api_url, headers=headers)

            parsed_json = None
            try:
                parsed_json = response.json()
            except Exception:
                parsed_json = None

            expired, reason = detect_session_expiry(
                status_code=response.status_code,
                headers=dict(response.headers),
                body_text=response.text,
                parsed_json=parsed_json,
            )
            if expired:
                logger.warning("[shopeepay] Session expired detected: %s", reason)
                return {
                    "ok": False,
                    "transactions": [],
                    "session_expired": True,
                    "error": reason,
                }

            if response.status_code >= 400 or parsed_json is None:
                return {
                    "ok": False,
                    "transactions": [],
                    "session_expired": False,
                    "error": f"HTTP {response.status_code}: {response.text[:200]}",
                }

            txs = parse_shopee_transactions(
                parsed_json,
                transactions_path=getattr(settings, "SHOPEEPAY_TRANSACTIONS_PATH", ""),
                amount_field=getattr(settings, "SHOPEEPAY_AMOUNT_FIELD", ""),
                amount_divisor=float(getattr(settings, "SHOPEEPAY_AMOUNT_DIVISOR", 1)),
                time_field=getattr(settings, "SHOPEEPAY_TIME_FIELD", ""),
                status_field=getattr(settings, "SHOPEEPAY_STATUS_FIELD", ""),
                success_statuses=getattr(
                    settings,
                    "SHOPEEPAY_SUCCESS_STATUSES",
                    "success,completed,paid,settlement,settled,1,2,3",
                ),
                tx_id_field=getattr(settings, "SHOPEEPAY_TX_ID_FIELD", ""),
            )
            return {
                "ok": True,
                "transactions": txs,
                "session_expired": False,
                "error": "",
            }

        except Exception as e:
            logger.error("[shopeepay] fetch_recent_transactions error: %s", e)
            return {
                "ok": False,
                "transactions": [],
                "session_expired": False,
                "error": str(e),
            }

    def match_transaction(
        self,
        expected_amount: int,
        created_after: datetime,
        transactions: list[dict[str, Any]],
        clock_skew_seconds: int = 90,
    ) -> Optional[dict[str, Any]]:
        """Match an unclaimed incoming transaction by exact amount and timestamp window."""
        if created_after.tzinfo is None:
            created_utc = created_after.replace(tzinfo=_WIB).astimezone(timezone.utc)
        else:
            created_utc = created_after.astimezone(timezone.utc)

        min_time = created_utc - timedelta(seconds=clock_skew_seconds)

        for tx in transactions:
            tx_id = tx.get("tx_id", "")
            if not tx_id or self.is_claimed(tx_id):
                continue
            if tx.get("amount") != int(expected_amount):
                continue

            tx_time = tx.get("timestamp")
            if tx_time is not None:
                if tx_time.tzinfo is None:
                    tx_time_utc = tx_time.replace(tzinfo=_WIB).astimezone(timezone.utc)
                else:
                    tx_time_utc = tx_time.astimezone(timezone.utc)
                if tx_time_utc < min_time:
                    continue

            return tx

        return None
