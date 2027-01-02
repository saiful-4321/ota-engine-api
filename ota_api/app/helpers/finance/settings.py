"""
app/helpers/finance/settings.py

Number settings staff change in the back office (Finance settings, table fin_settings).
"""

from decimal import Decimal, InvalidOperation

from app.helpers.finance.store import Store


def amount(store: Store, key: str, default: Decimal) -> Decimal:
    """The saved number; `default` when nothing, or something that is not a number, is saved."""
    value = store.scalar("SELECT value FROM fin_settings WHERE " + store.q("key") + " = :k", k=key)
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return default
    return number if number.is_finite() else default
