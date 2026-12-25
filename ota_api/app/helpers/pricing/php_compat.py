"""
Small helpers that behave like the PHP functions the back office pricing engine uses.

The engine must give the same money as the back office to the last poisha, so rounding and
"is this empty" follow PHP rules here, not Python's.
"""
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable, List

_NUMERIC = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")
_LEADING_NUMBER = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")


def php_round(value: float, places: int = 2) -> float:
    """PHP 8.4 round(): half away from zero, on the number as it prints (round(1.005, 2) == 1.01)."""
    exponent = Decimal(1).scaleb(-places)
    return float(Decimal(repr(float(value))).quantize(exponent, rounding=ROUND_HALF_UP))


def is_empty(value: Any) -> bool:
    """PHP empty(): None, False, 0, 0.0, '', '0' and empty lists/dicts are empty."""
    if value is None or value is False:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value == 0
    if isinstance(value, str):
        return value == "" or value == "0"
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return False


def filled(values: Iterable[Any]) -> List[Any]:
    """PHP array_filter() without a callback: drop the empty ones."""
    return [v for v in values if not is_empty(v)]


def unique(values: Iterable[Any]) -> List[Any]:
    """PHP array_unique() then array_values(): first occurrence kept, order kept."""
    seen = []
    for v in values:
        if v not in seen:
            seen.append(v)
    return seen


def as_list(value: Any) -> List[Any]:
    """A list as given, or [value] for a single value."""
    return list(value) if isinstance(value, (list, tuple)) else [value]


def first(value: Any) -> Any:
    """PHP reset() on a list, or the value itself; None when empty."""
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def last(value: Any) -> Any:
    """PHP end() on a list, or the value itself; None when empty."""
    if isinstance(value, (list, tuple)):
        return value[-1] if value else None
    return value


def text(value: Any) -> str:
    """PHP (string) cast for the values conditions hold."""
    if value is None or value is False:
        return ""
    if value is True:
        return "1"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def lower_trim(value: Any) -> str:
    return text(value).strip().lower()


def is_numeric(value: Any) -> bool:
    """PHP is_numeric() for ints, floats and numeric strings."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        return bool(_NUMERIC.match(value.strip()))
    return False


def to_float(value: Any) -> float:
    """PHP (float) cast: numbers and numeric strings, anything else 0."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = _LEADING_NUMBER.match(value.strip())
        return float(match.group(0)) if match else 0.0
    if isinstance(value, (list, tuple, dict)):
        return 1.0 if value else 0.0  # PHP (float) of an array
    return 0.0


def to_int(value: Any) -> int:
    return int(to_float(value))
