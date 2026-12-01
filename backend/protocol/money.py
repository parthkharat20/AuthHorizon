"""Exact integer minor-unit (cents) arithmetic and conservation invariants."""

from decimal import Decimal, InvalidOperation
from typing import Union

NumberLike = Union[int, float, str, Decimal]


def to_cents(value: NumberLike, *, allow_zero: bool = True) -> int:
    """Convert a major-unit currency amount (e.g., 29.99 or '29.99') into exact integer cents.

    Rejects booleans, non-finite values, negatives, and sub-cent precision (>2 decimals)
    such as 0.335 to prevent IEEE-754 rounding drift.
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Invalid currency amount: {value!r}")
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Unparseable currency amount: {value!r}") from exc

    if not dec.is_finite():
        raise ValueError(f"Non-finite currency amount: {value!r}")

    scaled = dec * Decimal(100)
    if scaled != scaled.to_integral_value():
        raise ValueError(
            f"Sub-cent fractional precision rejected ({value!r}); amounts must be exact cents"
        )

    cents = int(scaled)
    if cents < 0 or (not allow_zero and cents == 0):
        raise ValueError(f"Currency amount out of bounds: {cents} cents")
    return cents


def cents_to_dollars(cents: int) -> float:
    """Derive a clean two-decimal float view from canonical integer cents for UI/JSON display."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError(f"Expected integer cents, got {cents!r}")
    return float(Decimal(cents) / Decimal(100))


def format_cents(cents: int) -> str:
    """Format canonical integer cents as a fixed two-decimal currency string (e.g., '90.00')."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError(f"Expected integer cents, got {cents!r}")
    return f"{Decimal(cents) / Decimal(100):.2f}"


def assert_monetary_conservation(
    total_cents: int,
    captured_cents: int,
    held_cents: int,
    voided_cents: int,
) -> None:
    """Enforce Split-Link conservation invariant: captured + held + voided == total."""
    fields = {
        "total_cents": total_cents,
        "captured_cents": captured_cents,
        "held_cents": held_cents,
        "voided_cents": voided_cents,
    }
    for name, val in fields.items():
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"Monetary field '{name}' must be a non-negative integer: {val!r}")
    if captured_cents + held_cents + voided_cents != total_cents:
        raise ValueError(
            f"Monetary conservation violated: captured({captured_cents}) + "
            f"held({held_cents}) + voided({voided_cents}) != total({total_cents})"
        )
