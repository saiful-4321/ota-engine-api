"""
Offline entries: a ticket, refund, void or reissue the team did outside the system (on the airline's site or a GDS
terminal). Staff type the numbers in the back office (fin_offline_entries), a checker approves, and this posts
them through the same code as an online one, so the invoice, wallet, commission, markup and AIT come out the same.

  issue    makes the booking, passengers and tickets (gds_source OFFLINE), then settle_issue()
  refund   refund_tickets() on tickets already in the system, then keeps the refund like an online one
  void     reverse_tickets(): everything charged goes back, less our void fee
  reissue  adds the new tickets in place of the old (EXCHANGED), then charge_extra()

All amounts are BDT. Each entry posts once: a second approval of the same row finds `posted_at` and stops.
"""

import json
import re
import uuid
from typing import Any, Dict, List, Optional

from app.helpers.finance import approvals, booking, queue
from app.helpers.finance.journal import Context
from app.helpers.finance.money import BASE_CURRENCY, D, ZERO, q4, s4
from app.helpers.finance.store import Store, in_transaction, new_uuid
from app.helpers.finance.wallets import WalletError
from app.helpers.flight import outcomes, return_records

EVENT = "offline_entry"
MODEL = "App\\Modules\\Finance\\Models\\FinOfflineEntry"
SOURCE = "OFFLINE"
ALREADY_POSTED = "This refund or reissue is already in the books."
TICKET_KEYS = ("ticket_number", "old", "new")


def _refuse(message: str, code: str) -> None:
    raise WalletError(message, code=code, http_status=409)


def _json(value: Any) -> Dict[str, Any]:
    return json.loads(value) if isinstance(value, (str, bytes)) else (value or {})


def _amount(data: Dict[str, Any], key: str) -> Any:
    value = q4(D(data.get(key) or 0))
    if value < ZERO:
        _refuse(f"{key.replace('_', ' ').capitalize()} can't be below zero.", "below_zero")
    return value


# ── Ticket numbers ──────────────────────────────────────────────────────────

def _ticket_number(value: Any) -> str:
    """The 13 digits online tickets are stored with, so the same ticket is always the same number."""
    number = re.sub(r"[\s\u2010-\u2015-]", "", str(value or ""))
    if not re.fullmatch(r"[0-9]{13}", number):
        _refuse(f"'{value}' is not a ticket number. Send the entry again with the 13 digits of the ticket, "
                f"for example 1571234567890.", "bad_ticket_number")
    return number


def _clean_ticket(ticket: Any) -> Any:
    """One line of an entry: a number (refund), or a row with `ticket_number` (issue) or `old` and `new` (reissue)."""
    if not isinstance(ticket, dict):
        return _ticket_number(ticket)
    return {**ticket, **{key: _ticket_number(ticket[key]) for key in TICKET_KEYS if key in ticket}}


def _clean_tickets(data: Dict[str, Any]) -> Dict[str, Any]:
    tickets = [_clean_ticket(t) for t in data.get("tickets") or []]
    numbers = [n for t in tickets for n in ([t[k] for k in TICKET_KEYS if k in t] if isinstance(t, dict) else [t])]
    if len(numbers) != len(set(numbers)):
        _refuse("The same ticket number is in this entry twice. Send it again with each ticket once.", "ticket_twice")
    return {**data, "tickets": tickets}


# ── Issue ───────────────────────────────────────────────────────────────────

def _refuse_known_tickets(s: Store, numbers: List[str]) -> None:
    for number in numbers:
        if s.scalar("SELECT id FROM at_flight_tickets WHERE ticket_number = :n", n=number):
            _refuse(f"Ticket {number} is already in the system.", "ticket_exists")


def _new_booking(s: Store, e: Dict[str, Any], data: Dict[str, Any], gross: Any) -> int:
    now = s.now()
    return s.insert("at_bookings", {
        "uuid": new_uuid(), "code": f"BK-{uuid.uuid4().hex[:10].upper()}",
        "booking_reference": f"OF{uuid.uuid4().hex[:8].upper()}", "agency_id": e["agency_id"],
        "supplier_id": e["supplier_id"], "pnr_code": e["pnr"], "pnr": e["pnr"], "gds_source": SOURCE,
        "pcc": data.get("pcc"), "airline_code": data.get("airline_code"),
        "is_domestic": 1 if data.get("is_domestic") else 0, "status": "TICKETED",
        "booking_status": "TICKETED", "currency": BASE_CURRENCY, "total_amount": s4(gross), "booking_date": now,
        "issued_at": now, "created_by": e["created_by"], "created_at": now, "updated_at": now})


def _add_ticket(s: Store, booking_id: int, pnr: str, t: Dict[str, Any], airline: Optional[str]) -> None:
    now = s.now()
    first, _, last = str(t.get("passenger") or "").strip().partition(" ")
    passenger_id = s.insert("at_booking_passengers", {
        "uuid": new_uuid(), "booking_id": booking_id, "passenger_type": t.get("type") or "ADT",
        "first_name": first or "-", "last_name": last or "-", "created_at": now, "updated_at": now})
    base, tax = _amount(t, "base_fare"), _amount(t, "tax")
    s.insert("at_flight_tickets", {
        "uuid": new_uuid(), "booking_id": booking_id, "passenger_id": passenger_id,
        "ticket_number": t["ticket_number"], "pnr": pnr, "validating_carrier": airline, "status": "ISSUED",
        "ticket_status": "issued", "base_fare": s4(base), "tax_amount": s4(tax), "total_amount": s4(base + tax),
        "issue_date": now, "created_at": now, "updated_at": now})


def _earnings(data: Dict[str, Any], gross: Any) -> Dict[str, Any]:
    """What the staff typed, in the shape a live booking's pricing is kept (booking._booking_earnings)."""
    amounts = {"total_gross": gross, "supplier_commission": _amount(data, "supplier_commission"),
               "agent_commission": _amount(data, "agent_commission"), "agent_markup": _amount(data, "markup"),
               "total_ait": _amount(data, "ait")}
    for key in ("supplier_commission", "agent_commission"):
        if amounts[key] > gross:
            _refuse(f"The {key.replace('_', ' ')} is more than the fare.", "commission_too_high")
    return amounts


def _issue(s: Store, e: Dict[str, Any], data: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    tickets = data.get("tickets") or []
    if not tickets:
        _refuse("An offline ticket needs at least one ticket number.", "no_tickets")
    _refuse_known_tickets(s, [t["ticket_number"] for t in tickets])
    gross = sum((_amount(t, "base_fare") + _amount(t, "tax") for t in tickets), ZERO)
    earnings = _earnings(data, gross)

    booking_id = _new_booking(s, e, data, gross)
    for t in tickets:
        _add_ticket(s, booking_id, e["pnr"], t, data.get("airline_code"))
    pricing = {"charged": "net", "source": SOURCE, "amounts_bdt": {k: str(v) for k, v in earnings.items()}}
    s.insert("at_pricing_snapshots", {"uuid": new_uuid(), "booking_id": booking_id, "snapshot_type": "booking",
                                      "metadata": json.dumps({"pricing": pricing}), "created_at": s.now()})

    agency_pays = gross - earnings["agent_commission"] + earnings["agent_markup"] + earnings["total_ait"]
    result = booking.settle_issue(booking_id, int(e["agency_id"]), agency_pays, BASE_CURRENCY, ctx, store=s)
    return {**result, "booking_id": booking_id}


# ── Refund and reissue ─────────────────────────────────────────────────────

def _tickets(s: Store, booking_id: int, numbers: List[str], statuses=("ISSUED",)) -> List[Dict[str, Any]]:
    found = []
    for number in numbers:
        row = s.row("SELECT id, passenger_id, status, total_amount FROM at_flight_tickets WHERE booking_id = :b AND ticket_number = :n",
                    b=booking_id, n=number)
        if not row or str(row["status"]).upper() not in statuses:
            _refuse(f"Ticket {number} is not a {' or '.join(statuses).lower()} ticket of this booking.", "wrong_ticket")
        found.append({**row, "ticket_number": number})
    return found


def _set_status(s: Store, ticket_id: int, status: str) -> None:
    s.update("at_flight_tickets", ticket_id, {"status": status, "ticket_status": status.lower(), "updated_at": s.now()})


def _posted_once(result: Dict[str, Any]) -> Dict[str, Any]:
    """The same airline reference already posted (online or offline): roll back instead of adding it twice."""
    if result.get("status") == "already_posted":
        _refuse(ALREADY_POSTED, "already_posted")
    return result


def _refuse_while_checked(s: Store, booking_id: int, numbers: List[str]) -> None:
    for number in numbers:
        if outcomes.return_is_open(booking_id, number, (outcomes.UNKNOWN,), s):
            _refuse(f"The online void or refund of ticket {number} is still being checked with the airline. Wait for the "
                    f"result in Pending Outcomes, or the same refund could be paid twice.", "being_checked")


def _refuse_second_payment(s: Store, e: Dict[str, Any], tickets: List[Dict[str, Any]], further: bool) -> None:
    """The refund typed here may already be paid, or be waiting to be paid, from the online side."""
    numbers = {t["ticket_number"] for t in tickets}
    waiting = numbers & queue.tickets_waiting_for(s, "refund", int(e["booking_id"]))
    if waiting:
        _refuse(f"The online refund of ticket {', '.join(sorted(waiting))} is waiting in the Posting Queue. Post that one "
                f"instead, or the agency is paid twice.", "refund_waiting")
    before = booking.earlier_refunds(s, [int(t["id"]) for t in tickets])
    if any(booking.plain_reference(r["reference"]) == booking.plain_reference(e["reference"]) for r in before):
        _refuse(ALREADY_POSTED, "already_posted")
    if before and not further:
        _refuse(f"These tickets already have a refund ({', '.join(r['entry_no'] for r in before)}). If the airline sent "
                f"more money, send the entry again and tick \"This is a further refund\".", "refunded_before")


def _refund(s: Store, e: Dict[str, Any], data: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    numbers = list(data.get("tickets") or [])
    # A refunded ticket can get a second refund later (unused taxes), under its own airline reference
    tickets = _tickets(s, int(e["booking_id"]), numbers, statuses=("ISSUED", "REFUNDED"))
    _refuse_while_checked(s, int(e["booking_id"]), numbers)
    tax = _tax_part(data)
    _refuse_second_payment(s, e, tickets, bool(data.get("further_refund")))
    airline_cancelled = bool(data.get("airline_cancelled"))
    result = _posted_once(booking.refund_tickets(int(e["booking_id"]), numbers, _amount(data, "amount"), BASE_CURRENCY,
                                                 ctx, store=s, reference=e["reference"], tax=tax,
                                                 airline_cancelled=airline_cancelled))
    amounts = return_records.Refund(_amount(data, "amount"), kept=_amount(data, "airline_kept"), tax=tax or ZERO,
                                    reference=e["reference"], reason=e.get("note"), airline_cancelled=airline_cancelled)
    return_records.save_refund(s, int(e["booking_id"]), tickets, amounts, e.get("created_by"), "offline entry")
    return {**result, "booking_id": e["booking_id"]}


def _tax_part(data: Dict[str, Any]) -> Any:
    """The taxes in the refund, or None when staff left it empty: the airline gave one total."""
    if data.get("tax") in (None, ""):
        return None
    tax = _amount(data, "tax")
    if tax > _amount(data, "amount"):
        _refuse("The tax part is more than the refund.", "tax_too_high")
    return tax


def _void(s: Store, e: Dict[str, Any], data: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    """The airline voided the tickets outside: everything charged for them goes back, less our void fee."""
    booking_id, numbers = int(e["booking_id"]), list(data.get("tickets") or [])
    tickets = _tickets(s, booking_id, numbers)
    _refuse_while_checked(s, booking_id, numbers)
    result = _posted_once(booking.reverse_tickets(booking_id, numbers, False, ctx, store=s))
    return_records.save_void(s, booking_id, tickets, e["created_by"], "offline entry")
    return {**result, "booking_id": booking_id}


def _reissue(s: Store, e: Dict[str, Any], data: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    booking_id = int(e["booking_id"])
    swaps = data.get("tickets") or []
    old = _tickets(s, booking_id, [swap["old"] for swap in swaps])
    _refuse_known_tickets(s, [swap["new"] for swap in swaps])
    for ticket, swap in zip(old, swaps):
        s.insert("at_flight_tickets", {
            "uuid": new_uuid(), "booking_id": booking_id, "passenger_id": ticket["passenger_id"],
            "ticket_number": swap["new"], "original_ticket_id": ticket["id"], "status": "ISSUED",
            "ticket_status": "issued", "total_amount": s4(_amount(swap, "total")), "issue_date": s.now(),
            "created_at": s.now(), "updated_at": s.now()})
        _set_status(s, int(ticket["id"]), "EXCHANGED")
    result = _posted_once(booking.charge_extra(booking_id, _amount(data, "amount"), BASE_CURRENCY,
                                               [swap["old"] for swap in swaps], e["reference"], ctx, store=s,
                                               fare_difference=_amount(data, "fare_difference")))
    return {**result, "booking_id": booking_id}


KINDS = {"issue": _issue, "refund": _refund, "void": _void, "reissue": _reissue}


def post(entry_id: int, approval_request_id: Optional[int], ctx: Context, store: Optional[Store] = None) -> Dict[str, Any]:
    """Posts an approved offline entry, once."""
    def run(s: Store) -> Dict[str, Any]:
        e = s.row("SELECT * FROM fin_offline_entries WHERE id = :id" + s.lock(), id=entry_id)
        if not e:
            raise WalletError(f"Offline entry {entry_id} does not exist", code="no_offline_entry", http_status=404)
        if e["booking_id"]:
            booking.lock_booking(s, int(e["booking_id"]))
        approvals.require(s, approval_request_id, EVENT, "An offline entry needs its approval.", target=(MODEL, entry_id))
        if e["posted_at"]:
            return {"status": "already_posted", "booking_id": e["booking_id"]}
        if e["kind"] not in KINDS:
            _refuse(f"Unknown offline entry kind '{e['kind']}'.", "bad_kind")

        result = KINDS[e["kind"]](s, e, _clean_tickets(_json(e["data"])), ctx)
        s.update("fin_offline_entries", e["id"], {"booking_id": result["booking_id"], "result": json.dumps(result, default=str),
                                                  "posted_at": s.now(), "updated_at": s.now()})
        return result
    return in_transaction(store, run, ctx)
