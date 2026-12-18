"""Hours are stored as integers (hours x 100) and shown as exact decimal strings."""

from __future__ import annotations


def hours(value: int) -> str:
    sign = "-" if value < 0 else ""
    whole, cents = divmod(abs(value), 100)
    return f"{sign}{whole}.{cents:02d}"
