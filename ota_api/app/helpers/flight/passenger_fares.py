"""
app/helpers/flight/passenger_fares.py

One adult's, child's and infant's fare on a booking, in BDT: {"adult": {"base": 35000, "tax": 5000}, "infant": …}.
Saved with the tickets at issue, so a void or refund of one passenger returns what that passenger paid.
"""

from decimal import Decimal
from typing import Any, Dict, List, Optional

from app.helpers.flight.logger import to_bdt
from app.helpers.pricing.flight_fare import passenger_type

TOLERANCE = Decimal("1")      # rounding, per passenger


def passenger_fares(quote: Dict[str, Any], snapshot: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """From the live quote; else as priced at booking; {} when neither covers every passenger (then shares are equal)."""
    counts = _passenger_counts((snapshot or {}).get("passenger_types") or [])
    live = (quote.get("context") or {}).get("passenger_fares") or {}
    if _covers(live, counts) and _adds_up(live, quote.get("amount")):
        return _fares(live, lambda amount: to_bdt(amount, quote.get("currency")))

    pricing = (snapshot or {}).get("pricing") or {}
    booked = {pax_type: {"count": fare["count"], "base": fare["base_fare"], "tax": fare.get("tax_fare") or 0}
              for pax_type, fare in ((pricing.get("inputs") or {}).get("fare") or {}).items()
              if isinstance(fare, dict) and fare.get("count")}
    if _covers(booked, counts):
        rate = Decimal(str(pricing.get("rate_to_bdt") or 1))
        return _fares(booked, lambda amount: Decimal(str(amount)) * rate)
    return {}


def _passenger_counts(passenger_types: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for row in passenger_types:
        pax_type = passenger_type(row["Code"])
        counts[pax_type] = counts.get(pax_type, 0) + int(row["Quantity"])
    return counts


def _covers(fares: Dict[str, Dict[str, Any]], counts: Dict[str, int]) -> bool:
    return bool(counts) and {pax_type: int(fare["count"]) for pax_type, fare in fares.items()} == counts


def _adds_up(fares: Dict[str, Dict[str, Any]], total: Any) -> bool:
    people = sum(int(fare["count"]) for fare in fares.values())
    summed = sum(int(fare["count"]) * (Decimal(str(fare["base"])) + Decimal(str(fare["tax"]))) for fare in fares.values())
    return abs(summed - Decimal(str(total or 0))) <= TOLERANCE * people


def _fares(fares: Dict[str, Dict[str, Any]], in_bdt: Any) -> Dict[str, Dict[str, str]]:
    return {pax_type: {part: str(round(in_bdt(fare[part]), 2)) for part in ("base", "tax")}
            for pax_type, fare in fares.items()}


def add_fare(fares: Dict[str, Dict[str, Any]], pax_type: str, count: int, base: float, tax: float) -> None:
    """Adds `count` passengers paying base + tax each; passengers of one type with different fares get the average."""
    before = fares.get(pax_type) or {"count": 0, "base": 0.0, "tax": 0.0}
    people = before["count"] + count
    fares[pax_type] = {"count": people, "base": (before["base"] * before["count"] + base * count) / people,
                       "tax": (before["tax"] * before["count"] + tax * count) / people}
