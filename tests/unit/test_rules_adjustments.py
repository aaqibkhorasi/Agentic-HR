"""Adjustment rules: hours parsing, limits, reason, keys."""

from __future__ import annotations

import pytest

from rules.adjustments import (
    InvalidAdjustment,
    clean_reason,
    parse_delta,
    valid_employee_id,
    valid_idempotency_key,
    valid_leave_type,
)


@pytest.mark.parametrize(
    ("text", "cents"),
    [("8", 800), ("+8", 800), ("-8", -800), ("0.1", 10), ("-2.5", -250), ("400", 40000),
     ("-400.00", -40000), ("0.01", 1), (" 1.25 ", 125)],
)  # fmt: skip
def test_parse_delta_accepts(text: str, cents: int) -> None:
    assert parse_delta(text) == cents


@pytest.mark.parametrize(
    "bad",
    [
        "٨",
        "８",
        "\xa08",
        "0",
        "0.00",
        "-0",
        "1.234",
        "400.01",
        "-401",
        "abc",
        "",
        "1e2",
        "1,5",
        ".5",
        8,
        8.5,
        None,
    ],
)
def test_parse_delta_refuses(bad: object) -> None:
    with pytest.raises(InvalidAdjustment):
        parse_delta(bad)


def test_reason_is_stripped_and_bounded() -> None:
    assert clean_reason("  carry-over correction  ") == "carry-over correction"
    zero_width = "\u200b" * 12
    for bad in (
        None,
        "",
        "short",
        " " * 20,
        "x" * 301,
        "line\nbreak here ok",
        5,
        zero_width,
        "short\u200b\u200b\u200b\u200b\u200b\u200b",
        "fine reason \u202e text",
    ):
        with pytest.raises(InvalidAdjustment):
            clean_reason(bad)
    assert clean_reason("x" * 300) == "x" * 300
    assert clean_reason("x" * 10) == "x" * 10


def test_leave_type_key_and_employee_id() -> None:
    assert valid_leave_type("SICK") == "SICK"
    for bad in ("sick", "UNPAID", None):
        with pytest.raises(InvalidAdjustment):
            valid_leave_type(bad)
    assert valid_idempotency_key("adj-12345678") == "adj-12345678"
    for bad in ("short", "has space 123", "x" * 65, None):
        with pytest.raises(InvalidAdjustment):
            valid_idempotency_key(bad)
    assert valid_employee_id("e005") == "e005"
    for bad in ("a#b", "", "x" * 65, None):
        with pytest.raises(InvalidAdjustment):
            valid_employee_id(bad)
