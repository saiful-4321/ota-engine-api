"""
app/helpers/agency/requests.py

An agency asks our staff to issue, void, refund or reissue a booking (table at_after_sales_requests). Our staff see
it in the back office's Ticket Requests and do the job there. The rules are the same as the back office's
AfterSalesRequestService: change both together.

Every step is also kept with its time in at_after_sales_request_events, which the agency follows in the portal.

`tell_staff` = 1 asks the back office scheduler (flights:tell-staff-requests, every minute) to send our staff the notice.
"""

import datetime
import json
from typing import Any, Dict, List, Optional

from app.helpers.finance import audit
from app.helpers.finance.journal import AGENCY_WALLETS, Context
from app.helpers.finance.money import D
from app.helpers.finance.paylater import PAY_LATER_RECEIVABLE
from app.helpers.finance.store import Store, finance_transaction, new_uuid
from app.helpers.flight.access import Caller
from config import OTA_VOID_CUTOFF

TYPES = ("issue", "void", "refund", "reissue")
OPEN = ("pending", "in_progress", "quoted", "accepted")
NEW_SALES = ("issue", "reissue")
REQUEST_MODEL = "App\\Modules\\Flight\\Models\\AfterSalesRequest"

# What a finished void or refund moved in the agency's wallet. A refund on the day of issue can be done as a void.
MONEY_BACK = ("void", "void_fee", "refund", "refund_fee")
RETURNS = ("void", "refund")

_COLUMNS = ("r.id, r.uuid, r.booking_id, r.type, r.tickets, r.note, r.status, r.quote_amount, r.answer, r.created_at, "
            "r.updated_at, r.resolved_at, u.name AS requested_by_name")
_FROM = "FROM at_after_sales_requests r LEFT JOIN users u ON u.id = r.requested_by"


# ── What the agency does ─────────────────────────────────────────────────────

def create(caller: Caller, booking_id: int, kind: str, tickets: List[str], note: Optional[str]) -> Dict[str, Any]:
    from app.helpers.agency import bookings      # bookings shows requests, so it imports this module
    tickets = list(dict.fromkeys(tickets))
    with finance_transaction() as store:
        booking = bookings.find(store, caller, booking_id, lock=True)       # one request at a time per booking
        booking["tickets"] = bookings.tickets_of(store, [booking_id])
        assert_can_ask(store, booking, kind, tickets)
        if _is_open(store, booking_id, kind):
            raise ValueError(f"A {kind} request for this booking is already open.")
        now = store.now()
        request_id = store.insert("at_after_sales_requests", {
            "uuid": new_uuid(), "booking_id": booking_id, "agency_id": booking["agency_id"], "type": kind,
            "tickets": None if kind == "issue" else json.dumps(tickets), "note": note or None, "status": "pending",
            "requested_by": int(caller.user_id), "tell_staff": 1, "created_at": now, "updated_at": now})
        _add_step(store, request_id, "pending", now)
        audit.record(store, audit.CREATED, REQUEST_MODEL, request_id, "The agency asked for this in the agent portal",
                     {"type": kind, "tickets": tickets, "status": "pending"}, Context.from_caller(caller, channel="agent_portal"))
        return _one(store, "r.id = :id", id=request_id)


def accept(caller: Caller, request_uuid: str) -> Dict[str, Any]:
    """The agency agrees to the price of its reissue, or to what it gets back from its refund."""
    return _move(caller, request_uuid, ("quoted",), {"status": "accepted", "tell_staff": 1})


def cancel(caller: Caller, request_uuid: str) -> Dict[str, Any]:
    return _move(caller, request_uuid, ("pending", "quoted"), {"status": "cancelled", "tell_staff": 0}, ends=True)


def _move(caller: Caller, request_uuid: str, allowed: tuple, values: Dict[str, Any], ends: bool = False) -> Dict[str, Any]:
    from app.helpers.agency import bookings
    with finance_transaction() as store:
        request = store.row(f"SELECT id, booking_id, status, quote_amount FROM at_after_sales_requests "
                            f"WHERE uuid = :uuid{store.lock()}", uuid=request_uuid)
        if request is None:
            raise PermissionError("You do not have access to this request")
        bookings.find(store, caller, request["booking_id"])
        if request["status"] not in allowed:
            raise ValueError(f"This request is {request['status'].replace('_', ' ')} now, so it can't be changed that way.")
        now = store.now()
        store.update("at_after_sales_requests", request["id"],
                     {**values, "updated_at": now, **({"resolved_at": now} if ends else {})})
        _add_step(store, request["id"], values["status"], now)
        audit.record(store, audit.UPDATED, REQUEST_MODEL, request["id"], f"The agency {values['status']} it in the agent portal",
                     {"status": {"old": request["status"], "new": values["status"]}, "quote_amount": request["quote_amount"]},
                     Context.from_caller(caller, channel="agent_portal"))
        return _one(store, "r.id = :id", id=request["id"])


def close_issued(caller: Caller, booking_id: int) -> None:
    """The agency issued the ticket itself, so our staff have nothing left to do for its issue request."""
    with finance_transaction() as store:
        states = ", ".join(f"'{s}'" for s in OPEN)
        rows = store.rows(f"SELECT id, status FROM at_after_sales_requests WHERE booking_id = :id AND type = 'issue' "
                          f"AND status IN ({states}){store.lock()}", id=booking_id)
        for request in rows:
            now = store.now()
            store.update("at_after_sales_requests", request["id"],
                         {"status": "done", "tell_staff": 0, "resolved_at": now, "updated_at": now})
            _add_step(store, request["id"], "done", now)
            audit.record(store, audit.UPDATED, REQUEST_MODEL, request["id"], "Closed: the agency issued the ticket itself",
                         {"status": {"old": request["status"], "new": "done"}},
                         Context.from_caller(caller, channel="agent_portal"))


def _add_step(store: Store, request_id: int, status: str, when: datetime.datetime) -> None:
    store.insert("at_after_sales_request_events", {"request_id": request_id, "status": status, "created_at": when})


# ── What the agency sees ─────────────────────────────────────────────────────

def page(caller: Caller, show: str = "open", kind: str = "", number: int = 1, size: int = 20) -> Dict[str, Any]:
    """Those that wait for the agency's answer first, then the newest. `open` and `to_answer` count all kinds."""
    from app.helpers.agency.bookings import in_list, trips_of
    agencies, own = in_list("agency", sorted(caller.agency_ids))
    states = ", ".join(f"'{s}'" for s in OPEN)
    source = f"{_FROM} JOIN at_bookings b ON b.id = r.booking_id WHERE b.agency_id IN ({agencies})"
    where = f"AND r.status {'NOT IN' if show == 'closed' else 'IN'} ({states}){' AND r.type = :kind' if kind else ''}"
    params = {**own, **({"kind": kind} if kind else {})}
    with finance_transaction() as store:
        total = store.scalar(f"SELECT COUNT(*) {source} {where}", **params)
        rows = store.rows(f"SELECT {_COLUMNS}, b.pnr_code {source} {where} "
                          f"ORDER BY CASE WHEN r.status = 'quoted' THEN 0 ELSE 1 END, r.updated_at DESC, r.id DESC "
                          f"LIMIT :size OFFSET :skip", **params, size=size, skip=(number - 1) * size)
        counts = store.row(f"SELECT COUNT(*) AS open, SUM(CASE WHEN r.status = 'quoted' THEN 1 ELSE 0 END) AS to_answer "
                           f"{source} AND r.status IN ({states})", **own)
        trips = trips_of(store, [row["booking_id"] for row in rows])
        found = [{**request, "passengers": trips[request["booking_id"]]["passengers"], "route": trips[request["booking_id"]]["route"]}
                 for request in _followed(store, rows)]
        return {"requests": found, "total": int(total), "page": number, "per_page": size,
                "open": int(counts["open"]), "to_answer": int(counts["to_answer"] or 0)}


def of_booking(store: Store, booking_id: int) -> List[Dict[str, Any]]:
    return _followed(store, store.rows(f"SELECT {_COLUMNS} {_FROM} WHERE r.booking_id = :id ORDER BY r.id DESC",
                                       id=booking_id))


def _followed(store: Store, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """These requests with the steps they reached and, when a void or refund is done, the money that came back."""
    from app.helpers.agency.bookings import in_list
    if not rows:
        return []
    names, params = in_list("request", [r["id"] for r in rows])
    steps = store.rows(f"SELECT request_id, status, amount, created_at FROM at_after_sales_request_events "
                       f"WHERE request_id IN ({names}) ORDER BY id", **params)
    shown = [_shown(r) for r in rows]
    finished = [r for r in shown if r["status"] == "done" and r["type"] in RETURNS]
    money_back = _money_back(store, finished) if finished else {}
    for request in shown:
        request["steps"] = [{"status": s["status"], "at": s["created_at"], "amount": _text(s["amount"])}
                            for s in steps if s["request_id"] == request["id"]]
        request["returned"] = _returned(request, money_back) if request in finished else None
    return shown


def _money_back(store: Store, requests: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per ticket of these requests: what came back to its agency's wallet, after our fee, and when."""
    from app.helpers.agency.bookings import in_list
    tickets, params = in_list("ticket", {number for request in requests for number in request["tickets"]})
    events, event_params = in_list("event", MONEY_BACK)
    rows = store.rows(f"SELECT t.ticket_number, SUM(l.credit) - SUM(l.debit) AS amount, MAX(e.created_at) AS at "
                      f"FROM fin_journal_lines l JOIN fin_journal_entries e ON e.id = l.entry_id "
                      f"JOIN at_flight_tickets t ON t.id = l.ticket_id JOIN at_bookings b ON b.id = t.booking_id "
                      f"WHERE t.ticket_number IN ({tickets}) AND e.event_type IN ({events}) AND l.agency_id = b.agency_id "
                      f"AND l.account_id IN (:wallets, :receivable) GROUP BY t.ticket_number",
                      wallets=store.account_id(AGENCY_WALLETS), receivable=store.account_id(PAY_LATER_RECEIVABLE),
                      **params, **event_params)
    return {row["ticket_number"]: row for row in rows}


def _returned(request: Dict[str, Any], money_back: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The money of all tickets of the request; None when nothing came back."""
    found = [money_back[number] for number in request["tickets"] if number in money_back]
    if not found:
        return None
    return {"amount": _text(sum(D(row["amount"]) for row in found)), "at": max(as_time(row["at"]) for row in found)}


def may_ask(store: Store, booking: Dict[str, Any]) -> Dict[str, Any]:
    """Per kind of request: whether the agency may send one now, why not, and for a void until when."""
    live = [t["ticket_number"] for t in booking["tickets"] if t["is_live"]]
    answer = {}
    for kind in TYPES:
        tickets = live if kind != "void" else [t["ticket_number"] for t in _voidable(store, booking)] or live
        reason = None
        try:
            assert_can_ask(store, booking, kind, [] if kind == "issue" else tickets)
            if _is_open(store, booking["id"], kind):
                reason = "Already asked: our team is on it."
        except ValueError as exc:
            reason = str(exc)
        answer[kind] = {"allowed": reason is None, "reason": reason}
    until = void_deadline(booking, [t["ticket_number"] for t in _voidable(store, booking)])
    answer["void"].update(until=until, tickets=[t["ticket_number"] for t in _voidable(store, booking)])
    return answer


def void_deadline(booking: Dict[str, Any], tickets: List[str]) -> Optional[datetime.datetime]:
    """The cut-off (Dhaka time) on the day the first of these live tickets was issued."""
    issued = [as_time(t["issued_at"]) for t in booking["tickets"]
              if t["is_live"] and t["ticket_number"] in tickets and t["issued_at"]]
    if not issued:
        return None
    hour, minute = (int(part) for part in OTA_VOID_CUTOFF.split(":")[:2])
    return min(issued).replace(hour=hour, minute=minute, second=0, microsecond=0)


# ── Rules ────────────────────────────────────────────────────────────────────

def assert_can_ask(store: Store, booking: Dict[str, Any], kind: str, tickets: List[str]) -> None:
    from app.helpers.agency.bookings import ON_HOLD
    if kind not in TYPES:
        raise ValueError("Unknown request.")
    if kind in NEW_SALES and not _agency_may_sell(store, booking["agency_id"]):
        raise ValueError("Your agency is not active, so no new ticket can be issued. Please contact us.")
    live = {t["ticket_number"]: t for t in booking["tickets"] if t["is_live"]}
    if kind == "issue":
        if live or not booking["pnr_code"] or booking["status"] not in ON_HOLD:
            raise ValueError("Only a booking on hold, with a PNR and no ticket yet, can be issued.")
        return

    if not tickets or set(tickets) - set(live):
        raise ValueError("Choose tickets of this booking that are issued.")
    if kind != "void":
        return
    if any(live[number]["is_reissued"] for number in tickets):
        raise ValueError("A reissued ticket can't be voided. Ask for a refund instead.")
    deadline = void_deadline(booking, tickets)
    if deadline and store.now() > deadline:
        raise ValueError(f"The time to void these tickets has passed ({OTA_VOID_CUTOFF} on the day of issue). "
                         f"Ask for a refund instead.")


def _voidable(store: Store, booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Live tickets, not reissued, whose own void time is still open."""
    open_ones = []
    for ticket in booking["tickets"]:
        deadline = void_deadline(booking, [ticket["ticket_number"]])
        if ticket["is_live"] and not ticket["is_reissued"] and (deadline is None or store.now() <= deadline):
            open_ones.append(ticket)
    return open_ones


def _agency_may_sell(store: Store, agency_id: Optional[int]) -> bool:
    """The agency, and its main agency, are active: a new ticket is charged to them."""
    row = store.row("SELECT a.status, a.parent_agency_id, p.status AS parent_status FROM agencies a "
                    "LEFT JOIN agencies p ON p.id = a.parent_agency_id WHERE a.id = :id", id=agency_id)
    active = lambda status: str(status or "").lower() == "active"
    return bool(row) and active(row["status"]) and (not row["parent_agency_id"] or active(row["parent_status"]))


def _is_open(store: Store, booking_id: int, kind: str) -> bool:
    states = ", ".join(f"'{s}'" for s in OPEN)
    return bool(store.scalar(f"SELECT COUNT(*) FROM at_after_sales_requests WHERE booking_id = :id AND type = :kind "
                             f"AND status IN ({states})", id=booking_id, kind=kind))


def staff_are_issuing(store: Store, booking_id: int) -> bool:
    return bool(store.scalar("SELECT COUNT(*) FROM at_after_sales_requests WHERE booking_id = :id AND type = 'issue' "
                             "AND status = 'in_progress'", id=booking_id))


def _one(store: Store, where: str, **params) -> Dict[str, Any]:
    return _shown(store.row(f"SELECT {_COLUMNS} {_FROM} WHERE {where}", **params))


def _shown(row: Dict[str, Any]) -> Dict[str, Any]:
    tickets = row["tickets"]
    return {**row, "tickets": json.loads(tickets) if isinstance(tickets, str) else tickets or [],
            "quote_amount": _text(row["quote_amount"]),
            "is_open": row["status"] in OPEN}


def _text(amount: Any) -> Optional[str]:
    return None if amount is None else f"{D(amount):.2f}"


def as_time(value: Any) -> datetime.datetime:
    return value if isinstance(value, datetime.datetime) else datetime.datetime.fromisoformat(str(value))
