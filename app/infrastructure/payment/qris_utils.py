"""Universal EMVCo QRIS TLV & CRC-16/CCITT-FALSE utilities (pure Python)."""
from __future__ import annotations

import io
from typing import Any

import qrcode


def calculate_crc16_ccitt(payload: str | bytes) -> str:
    """Calculate CRC-16/CCITT-FALSE (poly=0x1021, init=0xFFFF) as 4-char uppercase hex.

    Test vector: calculate_crc16_ccitt("123456789") == "29B1".
    """
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def parse_tlv(payload: str) -> list[tuple[str, str]]:
    """Parse an EMVCo QRIS TLV payload into a list of (tag, value) tuples."""
    if not isinstance(payload, str) or not payload:
        raise ValueError("Payload QRIS kosong.")

    tags: list[tuple[str, str]] = []
    idx = 0
    total_len = len(payload)

    while idx < total_len:
        if idx + 4 > total_len:
            raise ValueError(f"TLV header terpotong di offset {idx}.")

        tag = payload[idx : idx + 2]
        len_str = payload[idx + 2 : idx + 4]
        if not len_str.isdigit():
            raise ValueError(f"Panjang TLV tidak valid pada tag '{tag}': '{len_str}'.")

        val_len = int(len_str)
        val_start = idx + 4
        val_end = val_start + val_len
        if val_end > total_len:
            raise ValueError(
                f"Nilai TLV tag '{tag}' melebihi panjang payload (butuh {val_len}, sisa {total_len - val_start})."
            )

        value = payload[val_start:val_end]
        tags.append((tag, value))
        idx = val_end

    return tags


def serialize_tlv(tags: list[tuple[str, str]]) -> str:
    """Serialize (tag, value) pairs back into an EMVCo TLV string."""
    parts: list[str] = []
    for tag, value in tags:
        if len(tag) != 2:
            raise ValueError(f"Tag TLV harus 2 karakter: '{tag}'.")
        val_len = len(value)
        if val_len > 99:
            raise ValueError(f"Panjang nilai TLV maksimal 99 karakter untuk tag '{tag}'.")
        parts.append(f"{tag}{val_len:02d}{value}")
    return "".join(parts)


def build_dynamic_qris(static_qris: str, amount: int, force_dynamic: bool = True) -> str:
    """Build dynamic EMVCo QRIS from static QRIS by injecting Tag 54 and recalculating CRC16."""
    if not isinstance(static_qris, str):
        raise ValueError("Static QRIS harus berupa string.")

    cleaned = static_qris.strip()
    if len(cleaned) < 50:
        raise ValueError(
            "String QRIS statis tidak valid (minimal 50 karakter EMVCo QRIS)."
        )

    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        raise ValueError("Nominal QRIS harus berupa integer > 0.")

    tags = parse_tlv(cleaned)
    tag_dict = dict(tags)
    if tag_dict.get("00") != "01":
        raise ValueError("Format QRIS tidak valid: Tag 00 harus bernilai '01'.")

    new_tags: list[tuple[str, str]] = []
    has_tag_01 = False

    for tag, value in tags:
        if tag in ("54", "63"):
            continue
        if tag == "01":
            has_tag_01 = True
            new_val = "12" if force_dynamic else value
            new_tags.append((tag, new_val))
        else:
            new_tags.append((tag, value))

    if not has_tag_01 and force_dynamic:
        insert_idx = 1 if new_tags and new_tags[0][0] == "00" else 0
        new_tags.insert(insert_idx, ("01", "12"))

    tag_54 = ("54", str(amount))
    insert_pos = len(new_tags)
    for i, (tag, _) in enumerate(new_tags):
        if tag == "58":
            insert_pos = i
            break
    else:
        for i, (tag, _) in enumerate(new_tags):
            if tag == "59":
                insert_pos = i
                break

    new_tags.insert(insert_pos, tag_54)

    body = serialize_tlv(new_tags) + "6304"
    crc = calculate_crc16_ccitt(body)
    return body + crc


def verify_qris_crc(qris_string: str) -> bool:
    """Verify EMVCo QRIS CRC-16/CCITT-FALSE checksum (Tag 63)."""
    if not isinstance(qris_string, str):
        return False
    cleaned = qris_string.strip()
    if len(cleaned) < 8 or cleaned[-8:-4] != "6304":
        return False

    provided_crc = cleaned[-4:].upper()
    try:
        int(provided_crc, 16)
    except ValueError:
        return False

    expected_crc = calculate_crc16_ccitt(cleaned[:-4])
    return provided_crc == expected_crc


def extract_qris_info(qris_string: str) -> dict[str, Any]:
    """Extract summary fields (type, merchant_name, merchant_city, amount, crc_valid) from QRIS."""
    cleaned = (qris_string or "").strip()
    crc_valid = verify_qris_crc(cleaned)
    try:
        tags = dict(parse_tlv(cleaned))
    except ValueError:
        return {
            "type": "unknown",
            "merchant_name": "",
            "merchant_city": "",
            "amount": None,
            "crc_valid": False,
        }

    tag_01 = tags.get("01", "")
    if tag_01 == "12":
        qris_type = "dynamic"
    elif tag_01 == "11":
        qris_type = "static"
    else:
        qris_type = tag_01 or "unknown"

    amount_raw = tags.get("54")
    amount: Optional[int | float] = None
    if amount_raw is not None:
        if amount_raw.isdigit():
            amount = int(amount_raw)
        else:
            try:
                amount = float(amount_raw)
            except ValueError:
                amount = None

    return {
        "type": qris_type,
        "merchant_name": tags.get("59", ""),
        "merchant_city": tags.get("60", ""),
        "amount": amount,
        "crc_valid": crc_valid,
    }


def generate_qr_bytes(data: str) -> bytes:
    """Generate PNG bytes for a QR code containing the given EMVCo QRIS string."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()
