"""
app/helpers/agency/bookings.py

An agency's own bookings, and its sub agencies', as the agent portal shows them. Read only. Money: what the
agency pays and the airline's fare and taxes. What we earn, the supplier account and
the PCC are never in the answer.
"""

import datetime
import json
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.helpers.agency import cancellation, issuing, requests, selling_price
from app.helpers.finance.money import BASE_CURRENCY, q2
from app.helpers.finance.pricing import TIER_PLATFORM
from app.helpers.finance.store import Store, finance_transaction
from app.helpers.flight.access import Caller

ON_HOLD = ("on_hold", "confirmed", "pending_ticketing")     # a PNR without a ticket (back office: awaitsTicket)
GROUPS = {"on_hold": ON_HOLD, "ticketed": ("ticketed", "reissued", "partial_refunded"),
          "closed": ("cancelled", "voided", "refunded", "expired", "failed")}

# A booking's amounts are saved in BDT. Its own currency column is the supplier's (INR for some), so it is not shown.
_COLUMNS = ("b.id, b.code, b.booking_reference, b.pnr_code, b.airline_pnr, b.airline_code, b.journey_type, "
            f"'{BASE_CURRENCY}' AS currency, b.base_fare, b.tax_amount, b.total_amount, b.payment_status, "
            "b.is_refundable, b.contact_email, "
            "b.contact_phone, b.booking_date, b.issued_at, b.ticketing_time_limit, b.agency_id, "
            "LOWER(COALESCE(NULLIF(b.booking_status, ''), b.status)) AS status, a.name AS agency_name, "
            "u.name AS booked_by")
_STATUS = "LOWER(COALESCE(NULLIF(b.booking_status, ''), b.status))"
# Somebody of the agency itself: the name of our own staff is not told
_FROM = ("FROM at_bookings b LEFT JOIN agencies a ON a.id = b.agency_id "
         "LEFT JOIN users u ON u.id = b.created_by AND u.agency_id = b.agency_id")


# ── List ─────────────────────────────────────────────────────────────────────

def page(caller: Caller, search: str = "", status: str = "", airline: str = "", upcoming: bool = False,
         number: int = 1, size: int = 10) -> Dict[str, Any]:
    with finance_transaction() as store:
        own, params = _own(caller)
        counts = {r["status"]: int(r["n"]) for r in
                  store.rows(f"SELECT {_STATUS} AS status, COUNT(*) AS n {_FROM} WHERE {own} GROUP BY {_STATUS}", **params)}
        where, more = _filters(search.strip(), status, airline.strip().upper(), upcoming, store.now())
        params.update(more)
        total = store.scalar(f"SELECT COUNT(*) {_FROM} WHERE {own}{where}", **params)
        order = f"({_NEXT_FLIGHT}), b.id" if upcoming else _MOST_URGENT if status == "on_hold" else "b.id DESC"
        rows = store.rows(f"SELECT {_COLUMNS} {_FROM} WHERE {own}{where} ORDER BY {order} LIMIT :size OFFSET :skip",
                          **params, size=size, skip=(number - 1) * size)
        _show_own_price(store, caller, rows)
        return {"bookings": _with_parts(store, rows), "total": int(total), "page": number, "per_page": size,
                "counts": {"total": sum(counts.values()),
                           **{name: sum(counts.get(s, 0) for s in group) for name, group in GROUPS.items()}}}


_FLIGHT_STANDS = "COALESCE(UPPER(s.segment_status), '') NOT IN ('CANCELLED', 'EXCHANGED')"
_MOST_URGENT = "b.ticketing_time_limit IS NULL, b.ticketing_time_limit, b.id DESC"
_NEXT_FLIGHT = (f"SELECT MIN(s.departure_datetime) FROM at_booking_segments s WHERE s.booking_id = b.id "
                f"AND {_FLIGHT_STANDS} AND s.departure_datetime > :now")


def _own(caller: Caller) -> Tuple[str, Dict[str, Any]]:
    names, params = in_list("agency", sorted(caller.agency_ids))
    return f"b.deleted_at IS NULL AND b.agency_id IN ({names})", params


def _filters(search: str, status: str, airline: str, upcoming: bool, now: datetime.datetime) -> Tuple[str, Dict[str, Any]]:
    sql, params = "", {}
    if search:
        sql += (" AND (b.pnr_code LIKE :find OR b.airline_pnr LIKE :find OR b.booking_reference LIKE :find OR b.code LIKE :find"
                " OR EXISTS (SELECT 1 FROM at_booking_passengers p WHERE p.booking_id = b.id"
                " AND (p.first_name LIKE :find OR p.last_name LIKE :find))"
                " OR EXISTS (SELECT 1 FROM at_flight_tickets t WHERE t.booking_id = b.id AND t.ticket_number LIKE :find))")
        params["find"] = f"%{search}%"
    if status:
        names, values = in_list("status", GROUPS.get(status, (status,)))
        sql += f" AND {_STATUS} IN ({names})"
        params.update(values)
    if airline:
        sql += (" AND (b.airline_code = :airline OR EXISTS (SELECT 1 FROM at_booking_segments s "
                "WHERE s.booking_id = b.id AND s.airline_code = :airline))")
        params["airline"] = airline
    if upcoming:
        names, values = in_list("flying", GROUPS["ticketed"])
        sql += f" AND {_STATUS} IN ({names}) AND ({_NEXT_FLIGHT}) IS NOT NULL"
        params.update(values, now=now)
    return sql, params


# ── One booking ──────────────────────────────────────────────────────────────

def details(caller: Caller, booking_id: int) -> Dict[str, Any]:
    with finance_transaction() as store:
        booking = _with_parts(store, [find(store, caller, booking_id)])[0]
        _show_own_price(store, caller, [booking])
        booking["price_lines"] = _price_lines(store, booking)
        _add_flight_changes(store, booking)
        booking["requests"] = requests.of_booking(store, booking_id)
        booking["may_ask"] = requests.may_ask(store, booking)
        booking["may_cancel"] = cancellation.may_cancel(store, caller, booking)
        booking["customer_price"] = selling_price.of_booking(store, caller, booking)
        booking["may_issue"] = issuing.may_issue(store, caller, booking)
        return booking


def find(store: Store, caller: Caller, booking_id: int, lock: bool = False) -> Dict[str, Any]:
    """The booking when it is the caller's. The same refusal for one that doesn't exist: ids can't be guessed."""
    own, params = _own(caller)
    row = store.row(f"SELECT {_COLUMNS} {_FROM} WHERE b.id = :id AND {own}{store.lock() if lock else ''}",
                    id=booking_id, **params)
    if row is None:
        raise PermissionError("You do not have access to this booking")
    return row


def _show_own_price(store: Store, caller: Caller, bookings: List[Dict[str, Any]]) -> None:
    """
    A sub agency pays its main agency's price: the amount held in its own wallet. The total saved on the booking is
    what the main agency pays us, which a sub agency doesn't see.
    """
    names, params = in_list("booking", [b["id"] for b in bookings if b["agency_id"] == caller.agency_id])
    held = store.rows(
        f"SELECT booking_id, amount FROM fin_booking_wallet_entries WHERE booking_id IN ({names}) AND agency_id = :agency "
        "AND tier <> :platform AND action = 'hold' AND event = 'booking' ORDER BY id",
        **params, agency=caller.agency_id, platform=TIER_PLATFORM)
    price = {row["booking_id"]: q2(row["amount"]) for row in held}       # the last one: a hold can be corrected
    for booking in bookings:
        booking["total_amount"] = price.get(booking["id"], booking["total_amount"])


def _price_lines(store: Store, booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    """What stands between the airline's fare with taxes and the price of the agency. One line when the parts don't add up."""
    rest = _money(booking["total_amount"]) - _money(booking["base_fare"]) - _money(booking["tax_amount"])
    parts = store.rows(
        "SELECT c.component_type AS type, c.code, c.direction, c.amount FROM at_pricing_components c "
        "WHERE c.pricing_snapshot_id = (SELECT MAX(s.id) FROM at_pricing_snapshots s WHERE s.booking_id = :id "
        "AND s.snapshot_type = 'booking') AND (c.scope = 'customer' OR c.component_type = 'fee') ORDER BY c.id", id=booking["id"])
    lines = [{"label": _PRICE_LABELS.get(p["code"] or p["type"], "Other charge"),
              "amount": q2(p["amount"]) * (-1 if p["direction"] == "credit" else 1)} for p in parts]
    rounding = rest - sum(line["amount"] for line in lines)
    if abs(rounding) > Decimal("0.05"):
        lines = [{"label": "AIT and other charges" if rest > 0 else "Discount", "amount": rest}]
    elif lines:
        max(lines, key=lambda line: abs(line["amount"]))["amount"] += rounding       # so that the page adds up
    return [{**line, "amount": f"{line['amount']:.2f}"} for line in lines if line["amount"]]


_PRICE_LABELS = {"commission": "Your commission", "markup": "Service charge", "AIT": "Advance income tax (AIT)", "fee": "Payment charge"}


def _money(value: Any) -> Decimal:
    return Decimal(str(value or 0))


def _add_flight_changes(store: Store, booking: Dict[str, Any]) -> None:
    """The last thing the airline changed on each flight (saved by the back office), with the times before it."""
    rows = store.rows("SELECT segment_id, kind, old FROM at_flight_changes WHERE booking_id = :id "
                      "AND kind IN ('changed', 'cancelled') ORDER BY id", id=booking["id"])
    last = {r["segment_id"]: r for r in rows}
    for segment in booking["segments"]:
        change = last.get(segment["id"])
        old = json.loads(change["old"]) if change and isinstance(change["old"], str) else (change or {}).get("old")
        segment["change"] = {"kind": change["kind"], "flight": f"{old['carrier']} {old['flight_number']}",
                             "departure_at": old["departure"], "arrival_at": old["arrival"]} if change else None


def tickets_of(store: Store, booking_ids: Iterable[int]) -> List[Dict[str, Any]]:
    names, params = in_list("booking", booking_ids)
    rows = store.rows(f"SELECT booking_id, passenger_id, ticket_number, LOWER(status) AS status, issue_date, "
                      f"original_ticket_id FROM at_flight_tickets WHERE booking_id IN ({names}) "
                      f"AND ticket_number IS NOT NULL ORDER BY id", **params)
    return [{"booking_id": r["booking_id"], "passenger_id": r["passenger_id"], "ticket_number": r["ticket_number"],
             "status": r["status"], "issued_at": r["issue_date"], "is_live": r["status"] == "issued",
             "is_reissued": bool(r["original_ticket_id"])} for r in rows]


# ── Parts ────────────────────────────────────────────────────────────────────

def _with_parts(store: Store, bookings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not bookings:
        return []
    ids = [b["id"] for b in bookings]
    names, params = in_list("booking", ids)
    segments = _flights(store, ids, _FLIGHT_STANDS)
    closed = [b["id"] for b in bookings if b["status"] in GROUPS["closed"]]
    without = set(closed) - {s["booking_id"] for s in segments}
    if without:                                          # a cancelled booking still shows the flights it had
        segments += _flights(store, without, "COALESCE(UPPER(s.segment_status), '') <> 'EXCHANGED'")
    passengers = store.rows(
        "SELECT id, booking_id, COALESCE(NULLIF(type, ''), passenger_type) AS type, is_lead, title, first_name, last_name, "
        "gender, COALESCE(dob, date_of_birth) AS date_of_birth, nationality, passport_number, passport_expiry, email, phone, "
        f"frequent_flyer_number FROM at_booking_passengers WHERE booking_id IN ({names}) AND deleted_at IS NULL ORDER BY id",
        **params)
    tickets = tickets_of(store, ids)
    airlines = _airline_names(store, segments)
    for segment in segments:
        segment["airline_name"] = airlines.get(segment["airline_code"])
    for booking in bookings:
        for name, rows in (("segments", segments), ("passengers", passengers), ("tickets", tickets)):
            booking[name] = [r for r in rows if r["booking_id"] == booking["id"]]
    return bookings


def _flights(store: Store, booking_ids: Iterable[int], which: str) -> List[Dict[str, Any]]:
    names, params = in_list("booking", booking_ids)
    return store.rows(
        "SELECT s.id, s.booking_id, s.airline_code, s.flight_number, s.operating_carrier, s.aircraft_code, s.origin, s.destination, "
        "s.departure_datetime AS departure_at, s.arrival_datetime AS arrival_at, s.terminal_departure, s.terminal_arrival, "
        "s.departure_city_name AS origin_city, s.arrival_city_name AS destination_city, s.cabin_class, s.booking_class, "
        "s.fare_basis, s.duration_minutes, s.stop_quantity, s.baggage_allowance, s.segment_status "
        f"FROM at_booking_segments s WHERE s.booking_id IN ({names}) AND {which} ORDER BY s.departure_datetime, s.id",
        **params)


def trips_of(store: Store, booking_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Per booking, for a list: who flies, the airports on the way and the airline of the first flight."""
    names, params = in_list("booking", booking_ids)
    people = store.rows(f"SELECT booking_id, first_name, last_name FROM at_booking_passengers "
                        f"WHERE booking_id IN ({names}) AND deleted_at IS NULL ORDER BY id", **params)
    flights = store.rows(f"SELECT booking_id, airline_code, origin, destination FROM at_booking_segments WHERE booking_id IN ({names}) "
                         f"AND COALESCE(UPPER(segment_status), '') <> 'EXCHANGED' ORDER BY departure_datetime, id", **params)
    trips = {}
    for booking_id in booking_ids:
        own = [f for f in flights if f["booking_id"] == booking_id]
        trips[booking_id] = {
            "passengers": [f"{p['first_name'] or ''} {p['last_name'] or ''}".strip() for p in people if p["booking_id"] == booking_id],
            "route": route(own), "airline": own[0]["airline_code"] if own else None}
    return trips


def route(flights: List[Dict[str, Any]]) -> List[str]:
    """DAC, DOH, LHR. An airport where the next flight also starts is there once."""
    airports: List[str] = []
    for flight in flights:
        for airport in (flight["origin"], flight["destination"]):
            if airport and (not airports or airports[-1] != airport):
                airports.append(airport)
    return airports


def _airline_names(store: Store, segments: List[Dict[str, Any]]) -> Dict[str, str]:
    codes = sorted({s["airline_code"] for s in segments if s["airline_code"]})
    if not codes:
        return {}
    names, params = in_list("code", codes)
    return {r["iata_code"]: r["name"] for r in
            store.rows(f"SELECT iata_code, name FROM airlines WHERE iata_code IN ({names}) AND deleted_at IS NULL", **params)}


def in_list(name: str, values: Iterable[Any]) -> Tuple[str, Dict[str, Any]]:
    params = {f"{name}_{i}": value for i, value in enumerate(values)}
    return ", ".join(f":{key}" for key in params) or "NULL", params
