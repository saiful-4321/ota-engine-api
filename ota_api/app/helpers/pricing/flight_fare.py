"""
Turns a flight into the `fare` and `search` the pricing evaluator reads.

Only this file knows the flight dict's shape. Two kinds of flight come in:
  - a search result: fareBreakdown is the fare per passenger type, [] when it does not add up;
  - a booking: the segments the client sent, with the supplier's booked totals (booking_flight()).
Without a breakdown the totals are split evenly over the adults.
"""
import re
import threading
from itertools import groupby
from typing import Any, Callable, Dict, List, Optional

PAX_TYPE_CODES = {"ADT": "adult", "CNN": "child", "CHD": "child", "C": "child", "INF": "infant", "INS": "infant"}
CHILD_WITH_AGE = re.compile(r"C\d\d")      # C07 is a child of 7
BREAKDOWN_TOLERANCE = 1.0   # a client's fare breakdown must add up to the booked total within this


def passenger_type(code: Any) -> str:
    """adult, child or infant for an airline code (ADT, CNN, C07, INF, INS …); anything else pays an adult fare."""
    code = str(code or "").upper()
    return "child" if CHILD_WITH_AGE.fullmatch(code) else PAX_TYPE_CODES.get(code, "adult")


# ── Airport → country (ISO2), loaded once from the shared database ───────────

def _load_airport_countries() -> Dict[str, str]:
    from sqlalchemy import text
    from databases.database import OtaDbSession

    db = OtaDbSession()
    try:
        rows = db.execute(text(
            "SELECT a.iata_code, c.iso2 FROM airports a JOIN countries c ON c.id = a.country_id "
            "WHERE a.iata_code IS NOT NULL AND c.iso2 IS NOT NULL"
        )).fetchall()
        return {str(code).upper(): str(iso2).upper() for code, iso2 in rows}
    finally:
        db.close()


class AirportCountries:
    def __init__(self, loader: Callable[[], Dict[str, str]] = _load_airport_countries):
        self._loader = loader
        self._countries: Optional[Dict[str, str]] = None
        self._lock = threading.Lock()

    def country_of(self, airport: Optional[str]) -> Optional[str]:
        if not airport:
            return None
        if self._countries is None:
            with self._lock:
                if self._countries is None:
                    self._countries = self._loader()
        return self._countries.get(str(airport).upper())


airport_countries = AirportCountries()


# ── Small readers ────────────────────────────────────────────────────────────

def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _first(seg: Dict[str, Any], *keys: str) -> Any:
    """The first non-empty value among `keys` (suppliers and clients name the same field differently)."""
    for key in keys:
        if seg.get(key):
            return seg[key]
    return None


def _code(value: Any) -> Optional[str]:
    """'EK', {'code': 'EK'} → 'EK'."""
    if isinstance(value, dict):
        value = value.get("code") or value.get("Code")
    return str(value).strip().upper() if value else None


def _airport(seg: Dict[str, Any], *keys: str) -> Optional[str]:
    """The first of `keys` holding a 3-letter airport code (a date-time string is skipped)."""
    for key in keys:
        code = _code(seg.get(key))
        if code and len(code) == 3 and code.isalpha():
            return code
    return None


def pax_counts(adults: Any = 1, children: Any = 0, infants: Any = 0) -> Dict[str, int]:
    return {"adult": int(adults or 0), "child": int(children or 0), "infant": int(infants or 0)}


def _no_pax() -> Dict[str, Any]:
    return {"count": 0, "base_fare": 0, "tax_fare": 0}


# ── Fare ─────────────────────────────────────────────────────────────────────

def _adult_taxes(flight: Dict[str, Any]) -> Dict[str, float]:
    """Tax codes and amounts, taken as one adult's taxes (code-based commission reads these)."""
    taxes: Dict[str, float] = {}
    for row in flight.get("taxBreakdown") or []:
        code = str(row.get("code") or "").strip().upper()
        if code:
            taxes[code] = round(taxes.get(code, 0.0) + _number(row.get("amount")), 2)
    return taxes


def _known_taxes(row: Dict[str, Any]) -> Dict[str, float]:
    """One passenger's tax codes. {} when they are more than the tax itself: AIT leaves some of them out of its base."""
    taxes = row.get("taxes") if isinstance(row.get("taxes"), dict) else {}
    amounts = {str(code).strip().upper(): _number(amount) for code, amount in taxes.items()}
    fits = all(amount >= 0 for amount in amounts.values()) and sum(amounts.values()) <= _number(row.get("tax")) + BREAKDOWN_TOLERANCE
    return amounts if fits else {}


def _fare_from_breakdown(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    fare: Dict[str, Any] = {}
    for row in rows:
        pax_type = PAX_TYPE_CODES.get(str(row.get("type") or "").upper())
        if pax_type and pax_type not in fare:
            fare[pax_type] = {
                "count": int(row.get("count") or 0),
                "base_fare": _number(row.get("base")),
                "tax_fare": _number(row.get("tax")),
            }
            taxes = _known_taxes(row)
            if taxes:
                fare[pax_type]["taxes"] = taxes
    for pax_type in ("child", "infant"):
        fare.setdefault(pax_type, _no_pax())
    return fare


def _fare_from_totals(flight: Dict[str, Any], pax: Dict[str, int]) -> Dict[str, Any]:
    """No breakdown: with adults only the totals split evenly; with children or infants it is one block."""
    adults = max(1, pax.get("adult", 1))
    has_others = pax.get("child", 0) + pax.get("infant", 0) > 0
    count = 1 if has_others else adults
    return {
        "adult": {
            "count": count,
            "base_fare": round(_number(flight.get("baseFare")) / count, 2),
            "tax_fare": round(_number(flight.get("taxes")) / count, 2),
        },
        "child": _no_pax(),
        "infant": _no_pax(),
    }


def fare_from_flight(flight: Dict[str, Any], pax: Dict[str, int]) -> Dict[str, Any]:
    breakdown = [r for r in flight.get("fareBreakdown") or [] if isinstance(r, dict)]
    fare = _fare_from_breakdown(breakdown) if breakdown else {}
    if "adult" not in fare:
        # No breakdown, or one without adults (every booking has an adult): use the totals
        fare = _fare_from_totals(flight, pax)

    fare["taxes"] = _adult_taxes(flight)
    fare["currency"] = flight.get("currency")
    fare["segments"] = _segment_count(flight)
    return fare


# ── Search (what the rule conditions match on) ──────────────────────────────

def _legs(flight: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [leg for leg in flight.get("legs") or [] if isinstance(leg, dict)]


def _segment_count(flight: Dict[str, Any]) -> int:
    return sum(len(leg.get("segments") or []) for leg in _legs(flight))


def read_segment(seg: Dict[str, Any]) -> Dict[str, Any]:
    """One segment in the evaluator's terms; reads the search shape and the snake_case booking shape."""
    origin = _airport(seg, "origin", "departure")
    destination = _airport(seg, "destination", "arrival")
    carrier = _code(_first(seg, "airline", "marketing_carrier", "carrier_code"))
    operator = _code(_first(seg, "operatingAirline", "operating_carrier"))
    return {
        "marketing_carrier": carrier,
        "operating_carrier": operator or carrier,
        "flight_number": _first(seg, "flightNumber", "flight_number"),
        "rbd": _first(seg, "bookingCode", "bookingClass", "booking_class"),
        "cabin_class": _first(seg, "cabinClass", "cabin_class"),
        "origin_airport": origin,
        "destination_airport": destination,
        "origin_country": airport_countries.country_of(origin),
        "destination_country": airport_countries.country_of(destination),
    }


def flight_segments(flight: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Every segment of the flight. With more than one leg each segment carries its leg number;
    with one leg the evaluator works the legs out itself (a return splits in half).
    """
    legs = _legs(flight)
    segments = []
    for leg_index, leg in enumerate(legs):
        for seg in leg.get("segments") or []:
            if not isinstance(seg, dict):
                continue
            segment = read_segment(seg)
            if len(legs) > 1:
                segment["leg"] = leg_index
            segments.append(segment)
    return segments


def search_from_flight(flight: Dict[str, Any], trip_type: Optional[str], agency_id: Any) -> Dict[str, Any]:
    return {
        "supplier_id": flight.get("supplier_id"),
        "agency_id": agency_id,
        "journey_type": trip_type,
        "plating_carrier": _code(flight.get("validatingCarrier")),
        "fare_type": flight.get("fareType"),
        "currency": flight.get("currency"),
        "segments_data": flight_segments(flight),
    }


# ── Booking ──────────────────────────────────────────────────────────────────

def _breakdown_adds_up(rows: List[Dict[str, Any]], total: float) -> bool:
    if not rows:
        return False
    summed = sum(int(r.get("count") or 0) * (_number(r.get("base")) + _number(r.get("tax"))) for r in rows)
    return abs(summed - total) <= BREAKDOWN_TOLERANCE


def _leg_number(segment: Dict[str, Any]) -> Optional[int]:
    number = str(segment.get("leg") if segment.get("leg") is not None else "")
    return int(number) if number.isdigit() else None


def legs_of(segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    The flights put back into the legs the search gave them (`leg`), so a return of 1 flight out and 2 back stays that.
    Clients that don't send every leg number get one leg, and the evaluator works the legs out as before.
    """
    if any(_leg_number(segment) is None for segment in segments):
        return [{"segments": segments}]
    return [{"segments": list(flights)} for _, flights in groupby(segments, key=_leg_number)]


def _search_taxes(hints: Dict[str, Any], booked: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The tax codes the search gave for one adult. From the client, so not used when they are more than the tax itself."""
    taxes = [row for row in hints.get("adultTaxes") or [] if isinstance(row, dict)]
    amounts = [_number(row.get("amount")) for row in taxes]
    fits = all(amount >= 0 for amount in amounts) and sum(amounts) <= _number(booked.get("tax")) + BREAKDOWN_TOLERANCE
    return taxes if fits else []


def booking_flight(segments: List[Dict[str, Any]], booked: Dict[str, Any], hints: Dict[str, Any],
                   supplier_id: Any) -> Dict[str, Any]:
    """
    A flight dict for a booking or a re-price: the client's segments with the supplier's totals.
    The client's per passenger breakdown is used only when it adds up to the supplier's total.
    """
    total = _number(booked.get("total"))
    breakdown = [r for r in hints.get("fareBreakdown") or [] if isinstance(r, dict)]
    flight = {
        "legs": legs_of(segments),
        "baseFare": booked.get("base"),
        "taxes": booked.get("tax"),
        "taxBreakdown": _search_taxes(hints, booked) or booked.get("tax_breakdown") or [],
        "currency": booked.get("currency"),
        "supplier_id": supplier_id,
        "validatingCarrier": hints.get("validatingCarrier"),
        "fareType": _first(hints, "fareType", "fare_type"),
    }
    if _breakdown_adds_up(breakdown, total):
        flight["fareBreakdown"] = breakdown
    return flight


def trip_type_of(segments: List[Dict[str, Any]], asked: Optional[str]) -> str:
    """
    The trip type the search was made with, as long as these flights can be such a trip: rules pay by it, and it comes
    from the client. Otherwise what the flights themselves say.
    """
    asked = str(asked or "").strip().lower().replace("-", "_")
    legs = len(legs_of(segments))
    comes_home = infer_trip_type(segments) == "round_trip"
    numbered = all(_leg_number(segment) is not None for segment in segments)

    if asked == "one_way" and legs <= 1 and not comes_home:
        return asked
    if asked in ("round_trip", "multi_city") and (legs > 1 or (len(segments) > 1 and not numbered)):
        return asked
    if legs > 1 and not (legs == 2 and comes_home):
        return "multi_city"
    return "round_trip" if comes_home else "one_way"


def infer_trip_type(segments: List[Dict[str, Any]]) -> str:
    """Back where it started is a round trip (as the booking logger does)."""
    flat = flight_segments({"legs": [{"segments": segments}]})
    if len(flat) >= 2 and flat[0]["origin_airport"] and flat[0]["origin_airport"] == flat[-1]["destination_airport"]:
        return "round_trip"
    return "one_way"


def booking_pax(passengers: List[Any]) -> Dict[str, int]:
    """Passenger counts from booking passengers (one each) or re-price passengers (with a quantity)."""
    counts = pax_counts(0, 0, 0)
    for passenger in passengers:
        pax_type = passenger_type(getattr(passenger, "passenger_type", ""))
        counts[pax_type] += int(getattr(passenger, "quantity", 1) or 1)
    return counts
