"""
app/helpers/agency/bookings.py

An agency's own bookings, and its sub agencies', as the agent portal shows them. Read only. Money: what the
agency pays (at_bookings.total_amount) and the airline's fare and taxes. What we earn, the supplier account and
the PCC are never in the answer.
"""

import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.helpers.agency import cancellation, requests
from app.helpers.finance.store import Store, finance_transaction
from app.helpers.flight.access import Caller

ON_HOLD = ("on_hold", "confirmed", "pending_ticketing")     # a PNR without a ticket (back office: awaitsTicket)
GROUPS = {"on_hold": ON_HOLD, "ticketed": ("ticketed", "reissued", "partial_refunded"),
          "closed": ("cancelled", "voided", "refunded", "expired", "failed")}

_COLUMNS = ("b.id, b.code, b.booking_reference, b.pnr_code, b.airline_pnr, b.airline_code, b.journey_type, b.currency, "
            "b.base_fare, b.tax_amount, b.total_amount, b.payment_status, b.is_refundable, b.contact_email, "
            "b.contact_phone, b.booking_date, b.issued_at, b.ticketing_time_limit, b.agency_id, "
            "LOWER(COALESCE(NULLIF(b.booking_status, ''), b.status)) AS status, a.name AS agency_name")
_STATUS = "LOWER(COALESCE(NULLIF(b.booking_status, ''), b.status))"
_FROM = "FROM at_bookings b LEFT JOIN agencies a ON a.id = b.agency_id"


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
        return {"bookings": _with_parts(store, rows), "total": int(total), "page": number, "per_page": size,
                "counts": {"total": sum(counts.values()),
                           **{name: sum(counts.get(s, 0) for s in group) for name, group in GROUPS.items()}}}


_FLIGHT_STANDS = "COALESCE(UPPER(s.segment_status), '') NOT IN ('CANCELLED', 'EXCHANGED')"
_MOST_URGENT = "b.ticketing_time_limit IS NULL, b.ticketing_time_limit, b.id DESC"
_NEXT_FLIGHT = (f"SELECT MIN(s.departure_datetime) FROM at_booking_segments s WHERE s.booking_id = b.id "
                f"AND {_FLIGHT_STANDS} AND s.departure_datetime > :now")


def _own(caller: Caller) -> Tuple[str, Dict[str, Any]]:
    names, params = _in("agency", sorted(caller.agency_ids))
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
        names, values = _in("status", GROUPS.get(status, (status,)))
        sql += f" AND {_STATUS} IN ({names})"
        params.update(values)
    if airline:
        sql += (" AND (b.airline_code = :airline OR EXISTS (SELECT 1 FROM at_booking_segments s "
                "WHERE s.booking_id = b.id AND s.airline_code = :airline))")
        params["airline"] = airline
    if upcoming:
        names, values = _in("flying", GROUPS["ticketed"])
        sql += f" AND {_STATUS} IN ({names}) AND ({_NEXT_FLIGHT}) IS NOT NULL"
        params.update(values, now=now)
    return sql, params


# ── One booking ──────────────────────────────────────────────────────────────

def details(caller: Caller, booking_id: int) -> Dict[str, Any]:
    with finance_transaction() as store:
        booking = _with_parts(store, [find(store, caller, booking_id)])[0]
        booking["requests"] = requests.of_booking(store, booking_id)
        booking["may_ask"] = requests.may_ask(store, booking)
        booking["may_cancel"] = cancellation.may_cancel(store, caller, booking)
        return booking


def find(store: Store, caller: Caller, booking_id: int, lock: bool = False) -> Dict[str, Any]:
    """The booking when it is the caller's. The same refusal for one that doesn't exist: ids can't be guessed."""
    own, params = _own(caller)
    row = store.row(f"SELECT {_COLUMNS} {_FROM} WHERE b.id = :id AND {own}{store.lock() if lock else ''}",
                    id=booking_id, **params)
    if row is None:
        raise PermissionError("You do not have access to this booking")
    return row


def tickets_of(store: Store, booking_ids: Iterable[int]) -> List[Dict[str, Any]]:
    names, params = _in("booking", booking_ids)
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
    names, params = _in("booking", ids)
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
    names, params = _in("booking", booking_ids)
    return store.rows(
        "SELECT s.booking_id, s.airline_code, s.flight_number, s.operating_carrier, s.aircraft_code, s.origin, s.destination, "
        "s.departure_datetime AS departure_at, s.arrival_datetime AS arrival_at, s.terminal_departure, s.terminal_arrival, "
        "s.departure_city_name AS origin_city, s.arrival_city_name AS destination_city, s.cabin_class, s.booking_class, "
        "s.fare_basis, s.duration_minutes, s.stop_quantity, s.baggage_allowance, s.segment_status "
        f"FROM at_booking_segments s WHERE s.booking_id IN ({names}) AND {which} ORDER BY s.departure_datetime, s.id",
        **params)


def _airline_names(store: Store, segments: List[Dict[str, Any]]) -> Dict[str, str]:
    codes = sorted({s["airline_code"] for s in segments if s["airline_code"]})
    if not codes:
        return {}
    names, params = _in("code", codes)
    return {r["iata_code"]: r["name"] for r in
            store.rows(f"SELECT iata_code, name FROM airlines WHERE iata_code IN ({names}) AND deleted_at IS NULL", **params)}


def _in(name: str, values: Iterable[Any]) -> Tuple[str, Dict[str, Any]]:
    params = {f"{name}_{i}": value for i, value in enumerate(values)}
    return ", ".join(f":{key}" for key in params) or "NULL", params
