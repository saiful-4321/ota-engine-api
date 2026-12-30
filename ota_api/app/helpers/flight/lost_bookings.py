"""
app/helpers/flight/lost_bookings.py

Bookings whose answer was lost: the airline may have made the PNR, but we don't have it (or have the PNR
and could not save it). No supplier can be asked by passenger name, so a person looks at the airline:

  keep()       the wallet hold stays and the case goes to Pending Outcomes (operation "book")
  save_found() staff found the PNR: it is read from the airline, compared with what was asked, and saved
  not_made()   there is no booking at the airline: the hold is given back

While a case is open, or a booking is live, the same passengers can't be booked on the same flights again
(refuse_second_booking).
The passengers' documents are kept only until the case is closed.
"""

import hashlib
import json
import re
from typing import Any, Dict, List, Optional

from app.helpers.common import write_log
from app.helpers.finance import booking as money
from app.helpers.finance import hooks as money_hooks
from app.helpers.finance.journal import Context
from app.helpers.finance.store import Store, finance_transaction
from app.helpers.flight import outcomes
from app.helpers.flight.booking_lock import one_at_a_time
from app.helpers.flight.logger import _extract_segment_fields, get_booking_snapshot
from app.models.flight_schemas import FlightBookingRequest, PNRDetailsRequest
from app.utils.flight import format_pnr_details_response
from app.utils.flight.errors import BookingBusyError

BOOKED = "booked"
_SOURCE = "flight.lost_bookings"


# ── What was asked ───────────────────────────────────────────────────────────

def _letters(text: Any) -> str:
    return re.sub(r"[^A-Z]", "", str(text or "").upper())


def _number(text: Any) -> str:
    """"BG 0435" and "435" are the same flight number."""
    digits = re.search(r"(\d+)\D*$", str(text or ""))
    return digits.group(1).lstrip("0") if digits else ""


def _asked_flights(request: FlightBookingRequest) -> List[Dict[str, str]]:
    flights = []
    for index, segment in enumerate(request.flight_segments):
        f = _extract_segment_fields(segment, index)
        flights.append({"airline": str(f.get("carrier_code") or ""), "number": _number(f.get("flight_number")),
                        "origin": str(f.get("origin") or "").upper(), "destination": str(f.get("destination") or "").upper(),
                        "departure": str(f.get("departure_at") or "")[:16].replace("T", " ")})
    return flights


def _asked_passengers(request: FlightBookingRequest) -> List[str]:
    return [f"{p.last_name}/{p.first_name}".upper() for p in request.passengers]


def refuse_second_booking(request: FlightBookingRequest, agency_id: int) -> None:
    """The airline may already hold these seats: a second PNR for the same people is a duplicate booking."""
    with finance_transaction() as s:
        rows = s.rows(f"SELECT payload FROM {outcomes.TABLE} WHERE operation = :op AND agency_id = :a "
                      "AND status IN (:unknown, :manual)",
                      op=outcomes.LOST_BOOKING, a=agency_id, unknown=outcomes.UNKNOWN, manual=outcomes.MANUAL)
        live = _live_booking_of(s, request, agency_id)
    if live:
        raise BookingBusyError(f"These passengers are already booked on these flights: PNR {live}. Look in your bookings. "
                               f"To book them again, cancel that booking first.")
    asked = (sorted(_asked_passengers(request)), _asked_flights(request))
    for row in rows:
        case = json.loads(row["payload"] or "{}")
        if (sorted(case.get("passengers") or []), case.get("flights")) == asked:
            raise BookingBusyError("The airline gave no clear answer to your last booking of these passengers on these "
                                   "flights. Our team is checking it. Do not book again until you hear from us.")


def trip_key(request: FlightBookingRequest, agency_id: int) -> str:
    """The same people on the same flights for the same agency."""
    trip = [agency_id, sorted(_asked_passengers(request)), _asked_flights(request)]
    return hashlib.sha256(json.dumps(trip).encode()).hexdigest()


def _live_booking_of(s: Store, request: FlightBookingRequest, agency_id: int) -> Optional[str]:
    """The PNR of the agency's live booking of these people on these flights, or None."""
    flights = _asked_flights(request)
    if not flights or not flights[0]["departure"]:
        return None
    rows = s.rows(
        "SELECT DISTINCT b.id, b.pnr_code FROM at_bookings b JOIN at_booking_segments g ON g.booking_id = b.id "
        "WHERE b.agency_id = :a AND g.departure_datetime LIKE :day AND UPPER(b.status) NOT IN "
        "('CANCELLED', 'VOIDED', 'REFUNDED', 'EXPIRED', 'FAILED')", a=agency_id, day=flights[0]["departure"][:10] + "%")
    people = sorted(_letters(name) for name in _asked_passengers(request))
    for row in rows:
        if _people_on(s, row["id"]) == people and _flights_on(s, row["id"]) == _flight_keys(flights):
            return row["pnr_code"]
    return None


def _people_on(s: Store, booking_id: int) -> List[str]:
    rows = s.rows("SELECT first_name, last_name FROM at_booking_passengers WHERE booking_id = :b", b=booking_id)
    return sorted(_letters(f"{row['last_name']}{row['first_name']}") for row in rows)


def _flights_on(s: Store, booking_id: int) -> List[tuple]:
    rows = s.rows("SELECT flight_number AS number, origin, destination, departure_datetime AS departure FROM at_booking_segments "
                  "WHERE booking_id = :b AND COALESCE(segment_status, '') NOT IN ('EXCHANGED', 'CANCELLED')", b=booking_id)
    return _flight_keys(rows)


def _flight_keys(flights: List[Dict[str, Any]]) -> List[tuple]:
    return sorted((_number(f["number"]), str(f["origin"]).upper(), str(f["destination"]).upper(), str(f["departure"])[:10])
                  for f in flights)


# ── Keeping a case ───────────────────────────────────────────────────────────

def keep(request: FlightBookingRequest, *, supplier_code: str, supplier_id: Optional[int], agency_id: int,
         reservation: Optional[str], ctx: Context, error: Any, pnr: Optional[str] = None) -> None:
    """Never raises: the request is already failing, and the hold must stay whatever happens here."""
    if reservation:
        money_hooks.safely("Keep booking hold", money.keep_reservation, reservation)
    try:
        payload = {"request": request.dict(), "reservation": reservation, "ctx": ctx.to_dict(),
                   "passengers": _asked_passengers(request), "flights": _asked_flights(request)}
    except Exception as exc:
        payload = {"reservation": reservation}
        write_log(f"Lost booking kept without its details: {exc}", source=_SOURCE, type="error")
    outcomes.record_unknown(
        outcomes.LOST_BOOKING, pnr=pnr or "", booking_id=None, agency_id=agency_id, supplier_code=supplier_code,
        supplier_id=supplier_id, payload=payload, error=error, status=outcomes.MANUAL)
    write_log(f"BOOKING NEEDS A PERSON — agency {agency_id}, {supplier_code}, PNR {pnr or 'not known'}: {error}. "
              f"The wallet hold is kept.", source=_SOURCE, type="critical")


# ── Closing a case ───────────────────────────────────────────────────────────

def _open_case(outcome_id: int) -> Dict[str, Any]:
    row = outcomes.get_row(outcome_id)
    if row["operation"] != outcomes.LOST_BOOKING:
        raise ValueError("This is not a booking case.")
    if row["status"] not in outcomes.OPEN_STATUSES:
        raise ValueError(f"This case is already closed ({row['status']}).")
    return row


def _close(row: Dict[str, Any], case: Dict[str, Any], status: str, resolution: Dict[str, Any], **columns: Any) -> None:
    kept = {key: value for key, value in case.items() if key != "request"}
    with finance_transaction() as s:
        now = s.now()
        s.update(outcomes.TABLE, int(row["id"]), {
            "status": status, "payload": json.dumps(kept, default=str), "resolution": json.dumps(resolution, default=str),
            "resolved_at": now, "updated_at": now, **columns})


def _booked_passengers(booking: Dict[str, Any]) -> List[str]:
    people = booking.get("passengers") or booking.get("travelers") or []
    return [_letters(p.get("name") or f"{p.get('lastName') or ''}{p.get('firstName') or ''}") for p in people]


def _booked_flights(booking: Dict[str, Any]) -> List[Dict[str, str]]:
    flights = []
    for f in booking.get("itinerary") or []:
        dep, arr = f.get("departure") or {}, f.get("arrival") or {}
        flights.append({"number": _number(f.get("flightNumber")), "origin": f.get("origin") or dep.get("code"),
                        "destination": f.get("destination") or arr.get("code"),
                        "date": str(f.get("departureDate") or dep.get("date") or "")[:10]})
    return flights


def _difference(request: FlightBookingRequest, booking: Dict[str, Any]) -> Optional[str]:
    """Why this PNR is not the booking that was asked for, or None when it is."""
    asked = [{"number": f["number"], "origin": f["origin"], "destination": f["destination"], "date": f["departure"][:10]}
             for f in _asked_flights(request)]
    if _booked_flights(booking) != asked:
        return "its flights are not the ones that were asked for"
    people = _booked_passengers(booking)
    if len(people) > len(request.passengers):
        return "it has more passengers than were asked for"
    for passenger in request.passengers:
        first, last = _letters(passenger.first_name), _letters(passenger.last_name)
        match = next((p for p in people if last in p and first in p), None)
        if match is not None:
            people.remove(match)
        elif passenger.passenger_type != "INF":      # a lap infant is not always listed as a traveller
            return f"passenger {passenger.last_name}/{passenger.first_name} is not on it"
    return "it has a passenger who was not asked for" if people else None


@one_at_a_time
def save_found(found: PNRDetailsRequest, outcome_id: int, actor_id: Any = None) -> Dict[str, Any]:
    """Saves the PNR staff found at the airline as the booking the agency asked for, and gives it the hold."""
    from app.helpers.flight.operations import booked_price, record_booking      # operations imports this module

    row = _open_case(outcome_id)
    case = json.loads(row["payload"] or "{}")
    if not case.get("request"):
        raise ValueError("The details of this booking were not kept. Cancel the PNR at the airline and close the case.")
    if get_booking_snapshot(found.pnr):
        raise ValueError(f"PNR {found.pnr} is already in our system.")

    request, ctx = FlightBookingRequest(**case["request"]), Context.from_dict(case.get("ctx"))
    svc = outcomes.service_of(row)
    details = svc.get_pnr_details(found)
    formatted = format_pnr_details_response(svc.integration_provider, details)
    if formatted.get("status") != "success":
        raise ValueError(f"The airline does not show PNR {found.pnr}: {formatted.get('message') or 'no answer'}.")
    problem = _difference(request, formatted.get("booking") or {})
    if problem:
        raise ValueError(f"PNR {found.pnr} was not saved: {problem}.")

    price_check, saved = record_booking(svc, request, details, int(row["agency_id"]), ctx.actor_id)
    snapshot = get_booking_snapshot(found.pnr) if saved else None
    if not snapshot:
        raise ValueError(f"PNR {found.pnr} could not be saved in our records. The case stays open.")
    booking_id = int(snapshot["booking_id"])
    if case.get("reservation"):
        money_hooks.safely("Attach booking hold", money.attach, case["reservation"], booking_id, found.pnr, None,
                           booked=booked_price(snapshot), ctx=ctx)
    _close(row, case, BOOKED, {"status": BOOKED, "by": actor_id, "price_verified": price_check["verified"]},
           pnr=found.pnr, booking_id=booking_id)
    write_log(f"Lost booking {row['id']} found as PNR {found.pnr} by {actor_id}", source=_SOURCE, type="info")
    return {"id": int(row["id"]), "status": BOOKED, "pnr": found.pnr, "booking_id": booking_id,
            "ticketable": price_check["verified"]}


def not_made(outcome_id: int, note: str, actor_id: Any = None) -> Dict[str, Any]:
    """Staff looked at the airline: there is no booking (any more). The agency gets its hold back."""
    note = str(note or "").strip()
    if not note:
        raise ValueError("Say how you checked that there is no booking.")
    row = _open_case(outcome_id)
    case = json.loads(row["payload"] or "{}")
    if case.get("reservation"):
        money.cancel_reservation(case["reservation"], "No booking at the airline", Context.from_dict(case.get("ctx")))
    _close(row, case, outcomes.RELEASED, {"status": outcomes.RELEASED, "note": note[:2000], "by": actor_id})
    write_log(f"Lost booking {row['id']} closed by {actor_id}, no booking at the airline: {note}",
              source=_SOURCE, type="info")
    return {"id": int(row["id"]), "status": outcomes.RELEASED}
