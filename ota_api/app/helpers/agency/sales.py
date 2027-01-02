"""
app/helpers/agency/sales.py

The agency's sales report: every booking it ticketed between two dates, with what the customer pays, what the agency
paid us and what is left for it. Read only.

What the agency paid is the sum of its own wallet entries for the tickets, so it always agrees with the wallet statement.
Voids, refunds, reissues and fees that came later are in it, whatever their date.
"""

import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from app.helpers.agency.bookings import in_list, tickets_of
from app.helpers.finance.journal import AGENCY_WALLETS
from app.helpers.finance.money import D, ZERO
from app.helpers.finance.paylater import PAY_LATER_RECEIVABLE
from app.helpers.finance.store import Store, finance_transaction
from app.helpers.flight.access import Caller

LONGEST_DAYS = 366

SOLD, REISSUED, PARTLY_RETURNED, REFUNDED, VOIDED = "sold", "reissued", "partly_returned", "refunded", "voided"

# By the ticket first: a split PNR moves a ticket to a new booking, and its older entries keep the first one.
# The receivable is the part of a pay-later ticket that is still to be paid.
_SALES = """
SELECT b.id, b.code, b.pnr_code, b.airline_code, b.customer_price, m.sold_at, m.paid
  FROM (SELECT COALESCE(t.booking_id, l.booking_id, e.booking_id) AS booking_id,
               MIN(CASE WHEN e.event_type = 'ticket_issue' THEN e.created_at END) AS sold_at,
               SUM(l.debit) - SUM(l.credit) AS paid
          FROM fin_journal_lines l
          JOIN fin_journal_entries e ON e.id = l.entry_id
          LEFT JOIN at_flight_tickets t ON t.id = l.ticket_id
         WHERE l.agency_id = :agency AND l.account_id IN (:wallets, :receivable)
         GROUP BY COALESCE(t.booking_id, l.booking_id, e.booking_id)) m
  JOIN at_bookings b ON b.id = m.booking_id
 WHERE b.agency_id = :agency AND b.deleted_at IS NULL AND m.sold_at >= :first AND m.sold_at < :after
 ORDER BY m.sold_at DESC, b.id DESC
"""


def report(caller: Caller, first: datetime.date, last: datetime.date, number: int = 1, size: int = 20) -> Dict[str, Any]:
    """Newest sale first. The totals are of all the dates, not of the page."""
    if last < first:
        raise ValueError("The last date can't be before the first.")
    if (last - first).days >= LONGEST_DAYS:
        raise ValueError("Choose a year at the most.")
    with finance_transaction() as store:
        sales = _sales(store, caller.agency_id, first, last)
        page = sales[(number - 1) * size:number * size]
        _add_trip(store, page)
        return {"sales": [_shown(sale) for sale in page], "totals": _totals(sales),
                "total": len(sales), "page": number, "per_page": size}


def _sales(store: Store, agency_id: int, first: datetime.date, last: datetime.date) -> List[Dict[str, Any]]:
    sales = store.rows(_SALES, agency=agency_id, wallets=store.account_id(AGENCY_WALLETS),
                       receivable=store.account_id(PAY_LATER_RECEIVABLE), first=first, after=last + datetime.timedelta(days=1))
    tickets = tickets_of(store, [sale["id"] for sale in sales])
    for sale in sales:
        sale["tickets"] = [t for t in tickets if t["booking_id"] == sale["id"] and t["status"] != "exchanged"]
        sale["state"] = _state(sale["tickets"])
        sale["profit"] = _profit(sale)
    return sales


def _state(tickets: List[Dict[str, Any]]) -> str:
    live = [t for t in tickets if t["is_live"]]
    if not live:
        return REFUNDED if any(t["status"] == "refunded" for t in tickets) else VOIDED
    if len(live) < len(tickets):
        return PARTLY_RETURNED
    return REISSUED if any(t["is_reissued"] for t in live) else SOLD


def _profit(sale: Dict[str, Any]) -> Optional[Decimal]:
    """
    None when we can't know it: the agency kept no customer price, or the tickets changed after the sale. What the agency
    gave back to its customer, or took extra, is between the two of them.
    """
    if sale["customer_price"] is None or sale["state"] != SOLD:
        return None
    return D(sale["customer_price"]) - D(sale["paid"])


def _totals(sales: List[Dict[str, Any]]) -> Dict[str, Any]:
    known = [sale["profit"] for sale in sales if sale["profit"] is not None]
    return {"bookings": len(sales), "tickets": sum(len(sale["tickets"]) for sale in sales),
            "paid": _text(sum((D(sale["paid"]) for sale in sales), ZERO)),
            "profit": _text(sum(known, ZERO)), "profit_known_for": len(known)}


def _add_trip(store: Store, sales: List[Dict[str, Any]]) -> None:
    """The passengers, airports and airline of these bookings."""
    names, params = in_list("booking", [sale["id"] for sale in sales])
    people = store.rows(f"SELECT booking_id, first_name, last_name FROM at_booking_passengers "
                        f"WHERE booking_id IN ({names}) AND deleted_at IS NULL ORDER BY id", **params)
    flights = store.rows(f"SELECT booking_id, airline_code, origin, destination FROM at_booking_segments WHERE booking_id IN ({names}) "
                         f"AND COALESCE(UPPER(segment_status), '') <> 'EXCHANGED' ORDER BY departure_datetime, id", **params)
    for sale in sales:
        sale["passengers"] = [f"{p['first_name'] or ''} {p['last_name'] or ''}".strip() for p in people if p["booking_id"] == sale["id"]]
        trip = [f for f in flights if f["booking_id"] == sale["id"]]
        sale["route"] = _route(trip)
        # Most suppliers leave the airline of the booking empty.
        sale["airline_code"] = sale["airline_code"] or (trip[0]["airline_code"] if trip else None)


def _route(flights: List[Dict[str, Any]]) -> List[str]:
    """DAC, DOH, LHR. An airport where the next flight also starts is there once."""
    airports: List[str] = []
    for flight in flights:
        for airport in (flight["origin"], flight["destination"]):
            if airport and (not airports or airports[-1] != airport):
                airports.append(airport)
    return airports


def _shown(sale: Dict[str, Any]) -> Dict[str, Any]:
    return {"booking_id": sale["id"], "code": sale["code"], "pnr": sale["pnr_code"], "airline": sale["airline_code"],
            "sold_at": sale["sold_at"], "state": sale["state"], "passengers": sale["passengers"], "route": sale["route"],
            "tickets": [t["ticket_number"] for t in sale["tickets"]],
            "customer_price": _text(sale["customer_price"]), "paid": _text(sale["paid"]), "profit": _text(sale["profit"])}


def _text(amount: Any) -> Optional[str]:
    return None if amount is None else f"{D(amount):.2f}"
