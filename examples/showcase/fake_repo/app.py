"""Tiny sample billing module inside the fake acme-payments demo repo."""

from __future__ import annotations

DEFAULT_CURRENCY = "USD"


def calculate_checkout_total(subtotal_cents: int, tax_rate: float = 0.0825) -> int:
    """Return total checkout amount in integer cents."""
    if subtotal_cents < 0:
        raise ValueError("subtotal_cents must be non-negative")
    return round(subtotal_cents * (1.0 + tax_rate))
