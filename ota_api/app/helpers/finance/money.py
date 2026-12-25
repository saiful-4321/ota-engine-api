"""
Exact money arithmetic for the finance module. Never use float for money.

Amounts are kept to 4 decimals (the precision of every money column), rounded half away from
zero — the same rule as the back office's BookingWalletService::round().
"""

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, List, Sequence

ZERO = Decimal("0")
Q4 = Decimal("0.0001")
Q2 = Decimal("0.01")
BASE_CURRENCY = "BDT"


def D(value: Any) -> Decimal:
    """Decimal from str / int / Decimal / float (floats go through str to avoid binary noise)."""
    if value is None or value == "":
        return ZERO
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def q4(value: Any) -> Decimal:
    return D(value).quantize(Q4, rounding=ROUND_HALF_UP)


def q2(value: Any) -> Decimal:
    return D(value).quantize(Q2, rounding=ROUND_HALF_UP)


def s4(value: Any) -> str:
    """String form for SQL parameters."""
    return str(q4(value))


def split(total: Any, weights: Sequence[Any]) -> List[Decimal]:
    """
    Splits `total` across `weights` (4 dp). The parts always add up to the total exactly: the
    rounding remainder goes to the last part that has a weight. All weights zero / missing mean an equal split.
    """
    total = q4(total)
    n = len(weights)
    if n == 0:
        return []
    w = [D(x) if D(x) > 0 else ZERO for x in weights]
    if sum(w) == 0:
        w = [Decimal(1)] * n
    weight_sum = sum(w)
    parts = [q4(total * x / weight_sum) for x in w]
    last = max(i for i, x in enumerate(w) if x > 0)
    parts[last] += total - sum(parts, ZERO)
    return parts
