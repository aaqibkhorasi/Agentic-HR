"""Rules for an HR balance adjustment: the hours, the reason and the keys.

Hours arrive as a signed decimal string and are stored as integers (hours x 100).
Parsing uses Decimal, never a float, so 0.1 hours is exactly 10.
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from rules.policy import LEAVE_TYPES

MAX_ADJUSTMENT: Final = 40000  # 400 hours, as hours x 100
MIN_REASON: Final = 10
MAX_REASON: Final = 300

_HOURS: Final = re.compile(r"[+-]?\d{1,4}(\.\d{1,2})?", re.ASCII)
# Bidirectional embeddings, overrides and isolates: they change how stored text displays.
_BIDI: Final = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_KEY: Final = re.compile(r"[A-Za-z0-9_-]{8,64}")
_EMPLOYEE_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")


class InvalidAdjustment(ValueError):
    """The adjustment input is not acceptable. The message is safe to show to HR."""


def parse_delta(value: Any) -> int:
    """A signed decimal string with at most two decimals, as non-zero hours x 100."""
    text = value.strip(" \t\r\n") if isinstance(value, str) else ""
    if not _HOURS.fullmatch(text):
        raise InvalidAdjustment("hours must be a decimal number with at most two decimals")
    try:
        cents = int(Decimal(text) * 100)
    except InvalidOperation as exc:  # pragma: no cover - the pattern already ruled it out
        raise InvalidAdjustment("hours must be a decimal number") from exc
    if cents == 0:
        raise InvalidAdjustment("hours must not be zero")
    if abs(cents) > MAX_ADJUSTMENT:
        raise InvalidAdjustment("hours must be between -400 and 400")
    return cents


def clean_reason(value: Any) -> str:
    if not isinstance(value, str):
        raise InvalidAdjustment("reason is required")
    text = value.strip()
    if any(unicodedata.category(ch) == "Cc" or ch in _BIDI for ch in text):
        raise InvalidAdjustment("reason must not contain control characters")
    visible = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    if len(visible.strip()) < MIN_REASON:
        raise InvalidAdjustment(f"reason must be at least {MIN_REASON} characters")
    if len(text) > MAX_REASON:
        raise InvalidAdjustment(f"reason must be at most {MAX_REASON} characters")
    return text


def valid_leave_type(value: Any) -> str:
    if not isinstance(value, str) or value not in LEAVE_TYPES:
        raise InvalidAdjustment("leave_type is not a known leave type")
    return value


def valid_idempotency_key(value: Any) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise InvalidAdjustment("idempotency_key must be 8 to 64 letters, digits, - or _")
    return value


def valid_employee_id(value: Any) -> str:
    if not isinstance(value, str) or not _EMPLOYEE_ID.fullmatch(value):
        raise InvalidAdjustment("employee id is not valid")
    return value
