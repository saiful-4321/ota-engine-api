"""
app/utils/flight/exchange_segments.py

Segment-wise exchange: which booked flights a reissue replaces.

The caller names the replaced flights by route and date (`ExchangeQuoteRequest.replaced_segments`,
supplier-neutral: {origin, destination, departure_date, carrier?, flight_number?}). Each supplier
service and the booking log match them against their own view of the itinerary with `matches()`;
flights that match nothing are kept.
"""

from typing import Any, Dict, Iterable, List, Optional


def _code(value: Any) -> str:
    return str(value or "").strip().upper()


def _date(value: Any) -> str:
    """'2026-12-20', '2026-12-20T10:30:00' or '2026-12-20 10:30' → '2026-12-20'."""
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 else text


def _flight_no(value: Any) -> str:
    digits = "".join(c for c in str(value or "") if c.isdigit())
    return digits.lstrip("0") or digits


def matches(wanted: Dict[str, Any], origin: Any, destination: Any, departure_date: Any,
            carrier: Any = None, flight_number: Any = None) -> bool:
    """True when a booked flight is the replaced flight `wanted` (carrier / flight number only checked when both sides have them)."""
    if _code(wanted.get("origin")) != _code(origin) or _code(wanted.get("destination")) != _code(destination):
        return False
    if _date(wanted.get("departure_date")) != _date(departure_date):
        return False
    if _code(wanted.get("carrier")) and _code(carrier) and _code(wanted.get("carrier")) != _code(carrier):
        return False
    if _flight_no(wanted.get("flight_number")) and _flight_no(flight_number) \
            and _flight_no(wanted.get("flight_number")) != _flight_no(flight_number):
        return False
    return True


def any_match(replaced: Optional[Iterable[Dict[str, Any]]], **flight: Any) -> bool:
    return any(matches(w, **flight) for w in (replaced or []))


def unmatched(replaced: Optional[Iterable[Dict[str, Any]]], flights: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Replaced flights that are not in `flights` (dicts with origin / destination / departure_date / carrier / flight_number)."""
    return [w for w in (replaced or []) if not any(matches(w, **f) for f in flights)]


def describe(seg: Dict[str, Any]) -> str:
    return f"{_code(seg.get('origin'))}-{_code(seg.get('destination'))} {_date(seg.get('departure_date'))}"
