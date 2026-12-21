"""
The sales policies at work: search hides a closed flight, and booking, issuing and exchanging refuse it.
Cancelling, voiding and refunding never ask the policies: a customer can always get out.
"""

from typing import Any, Dict, List, Optional

from app.helpers.common import write_log
from app.helpers.finance.store import local_now
from app.helpers.flight_policy.evaluator import Decision, Policy, decide
from app.helpers.flight_policy.store import policy_store
from app.helpers.flight_policy.trip import Trip
from app.helpers.pricing.flight_fare import airport_countries, read_segment
from app.utils.flight.errors import PolicyBlockedError


# ── Trips ────────────────────────────────────────────────────────────────────

def trip_moment(seg: Dict[str, Any], side: str) -> Any:
    """Local time at the airport: {"departure": {"date", "time"}} from a search, or one date-time field."""
    point = seg.get(side)
    if isinstance(point, dict) and point.get("date"):
        return f"{str(point['date'])[:10]} {point['time']}" if point.get("time") else None
    for key in (f"{side}_datetime", f"{side}_date_time", f"{side}_at", f"{side}DateTime", f"{side}_time"):
        if seg.get(key):
            return seg[key]
    return None


def _trip_segment(seg: Dict[str, Any], leg: Any) -> Dict[str, Any]:
    """A flight as a search result or a client sends it, in the words of the policies."""
    return {**read_segment(seg), "leg": leg, "stops": seg.get("stops"),
            "departure_at": trip_moment(seg, "departure"), "arrival_at": trip_moment(seg, "arrival")}


def trip_of_flight(flight: Dict[str, Any]) -> Trip:
    segments = [_trip_segment(seg, index)
                for index, leg in enumerate(flight.get("legs") or []) if isinstance(leg, dict)
                for seg in leg.get("segments") or [] if isinstance(seg, dict)]
    return _trip(segments, flight.get("validatingCarrier"))


def trip_of_segments(segments: List[Dict[str, Any]], plating_carrier: Optional[str] = None) -> Trip:
    return _trip([_trip_segment(seg, seg.get("leg")) for seg in segments], plating_carrier)


def _trip(segments: List[Dict[str, Any]], plating_carrier: Any) -> Trip:
    return Trip({"segments": segments, "plating_carrier": plating_carrier}, airport_countries.country_of)


# ── Search ───────────────────────────────────────────────────────────────────

def sellable_flights(flights: List[Dict[str, Any]], agency_id: Optional[int]) -> List[Dict[str, Any]]:
    """The flights this agency may buy."""
    policies = policy_store.get()
    if not policies:
        return flights
    return [f for f in flights if _decide(policies, trip_of_flight(f), f.get("supplier_id"), agency_id).allowed]


# ── Booking, issuing, exchanging ─────────────────────────────────────────────

def refuse_closed_trip(step: str, segments: List[Dict[str, Any]], plating_carrier: Optional[str],
                       supplier_id: Optional[int], agency_id: Optional[int]) -> None:
    """Raises PolicyBlockedError when this trip may not be sold now."""
    decision = _decide(policy_store.get(fresh=True), trip_of_segments(segments, plating_carrier), supplier_id, agency_id)
    if decision.allowed:
        return
    write_log(f"[Policy] {step} refused for agency {agency_id}: policy #{decision.policy_id} \"{decision.policy_name}\"",
              source="flight_policy.service", type="warning")
    raise PolicyBlockedError(_message(decision), policy_id=decision.policy_id,
                             suggested_airlines=decision.suggested_airlines)


def refuse_closed_issue(booking: Optional[Dict[str, Any]], validating_carrier: Optional[str]) -> None:
    """The flight may have been closed after it was booked. A PNR we have no record of cannot be checked."""
    if booking:
        refuse_closed_trip("Ticket issue", booking["segments"], validating_carrier or booking["airline_code"],
                           booking["supplier_id"], booking["agency_id"])


def refuse_closed_exchange(booking: Optional[Dict[str, Any]], replaced: Optional[List[Dict[str, Any]]],
                           new: List[Dict[str, Any]]) -> None:
    if booking:
        refuse_closed_trip("Exchange", _after_exchange(booking["segments"], replaced, new), booking["airline_code"],
                           booking["supplier_id"], booking["agency_id"])


def _after_exchange(booked: List[Dict[str, Any]], replaced: Optional[List[Dict[str, Any]]],
                   new: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The whole trip once the exchange is done: the booked flights that stay, then the new ones."""
    if replaced:
        gone = {(str(r.get("origin")).upper(), str(r.get("destination")).upper(), str(r.get("departure_date"))[:10])
                for r in replaced}
        kept = [s for s in booked if (s["origin"], s["destination"], str(s["departure_at"])[:10]) not in gone]
    else:
        kept = [s for s in booked if s["departure_at"] and s["departure_at"] < local_now()]
    return sorted(kept + new, key=lambda s: str(trip_moment(s, "departure") or "")[:16].replace("T", " "))


def _decide(policies: List[Policy], trip: Trip, supplier_id: Any, agency_id: Any) -> Decision:
    return decide(policies, trip, int(supplier_id) if supplier_id else None, int(agency_id) if agency_id else None,
                  today=local_now().date().isoformat())


def _message(decision: Decision) -> str:
    message = "This flight is closed for sale by our sales policy."
    if decision.suggested_airlines:
        message += f" Please try {', '.join(decision.suggested_airlines)} instead."
    return message
