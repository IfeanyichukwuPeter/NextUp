"""Naira <-> kobo conversion and consistent currency formatting.

All money is stored as an integer number of kobo. Conversions always use
Decimal so no binary floating point rounding can slip into amounts.
"""

from decimal import Decimal, InvalidOperation

KOBO_PER_NAIRA = Decimal("100")
TWO_DECIMAL_PLACES = Decimal("0.01")


def _coerce_naira(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("Enter a valid naira amount.")
    if isinstance(value, float):
        raise ValueError("Use Decimal, not float, for naira amounts.")
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, str):
        try:
            amount = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError("Enter a valid naira amount.") from exc
    else:
        raise ValueError("Enter a valid naira amount.")

    if not amount.is_finite():
        raise ValueError("Enter a finite naira amount.")
    if amount < 0:
        raise ValueError("Amount cannot be negative.")
    if amount.as_tuple().exponent < -2:
        raise ValueError("Amount can have at most 2 decimal places.")
    return amount


def naira_to_kobo(value):
    """Convert a naira amount to an integer number of kobo."""
    amount = _coerce_naira(value)
    return int(amount * KOBO_PER_NAIRA)


def kobo_to_naira(kobo):
    """Convert an integer kobo amount to a two-decimal Decimal naira value."""
    if isinstance(kobo, bool) or not isinstance(kobo, int):
        raise ValueError("Kobo must be an integer.")
    if kobo < 0:
        raise ValueError("Kobo amount cannot be negative.")
    return (Decimal(kobo) / KOBO_PER_NAIRA).quantize(TWO_DECIMAL_PLACES)


def format_naira(kobo):
    """Format integer kobo as naira, e.g. 1500000 -> ₦15,000.00."""
    return f"₦{kobo_to_naira(kobo):,.2f}"
