from __future__ import annotations

import re


def validate_phone(phone: str) -> bool:
    digits = "".join(ch for ch in phone if ch.isdigit())
    return 8 < len(digits) < 16


def normalize_tax_id(value: str) -> str:
    value = value.strip()
    if not value:
        return value
    if not re.fullmatch(r"(?:[0-9]{10}|[0-9]{13}|[0-9]{8}-[0-9]{4})", value):
        raise ValueError("Enter a 13-digit Tax ID or a legacy 10-digit / 8-digit-4-digit TIN.")
    if len(set(value.replace("-", ""))) == 1 or value == "1234567890":
        raise ValueError("Tax ID appears invalid (trivial sequence).")
    return value
