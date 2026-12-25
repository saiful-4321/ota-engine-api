"""
app/helpers/flight/ticket_check.py

Compares our tickets with the airline's, at night (scheduler: `flight:job ticket-check`). It only reads and
returns the differences: the back office raises an alert for each, and a person decides. No ticket and no
money is changed here.

Each PNR is read once a night (Redis). A failed or unclear answer is counted, never reported as a difference.
When a supplier does not answer, its other PNRs are left for the next run.
"""

import datetime
from typing import Any, Dict, List, Optional

from app.helpers.common import write_log
from app.helpers.finance.store import local_now
from app.helpers.flight import booking_records as records
from app.helpers.flight import outcomes
from app.helpers.flight.registry import resolve_booking_supplier
from app.helpers.flight.ticket_rules import ticket_digits
from app.utils.redis_utils import RedisHelper

CHANGED_WITHIN = datetime.timedelta(days=14)
SETTLED_AFTER = datetime.timedelta(hours=1)        # the airline's list may trail a fresh issue or void
ONCE_A_NIGHT = datetime.timedelta(hours=20)

# The differences
NOT_RECORDED = "not_recorded"      # the airline has a live ticket that we don't have
STILL_LIVE = "still_live"          # void, refunded or exchanged here, live at the airline
NOT_LIVE = "not_live"              # issued here, void, refunded or exchanged at the airline
NOT_LISTED = "not_listed"          # issued here, not on the airline's list

CLOSED_HERE = ("VOIDED", "VOID", "REFUNDED", "EXCHANGED")
CLOSED_WORDS = ("VOID", "REFUND", "EXCHANG", "CANCEL")


class UnclearAnswer(Exception):
    """The supplier answered, but not with the PNR's tickets."""


def compare(limit: int = 20) -> Dict[str, Any]:
    """Reads up to `limit` PNRs. `differences` has one line per ticket."""
    counts = {"checked": 0, "failed": 0, "unclear": 0, "skipped": 0}
    differences: List[Dict[str, Any]] = []
    redis, silent = RedisHelper(), set()
    now = local_now()

    for booking in records.recently_ticketed(now - CHANGED_WITHIN, now - SETTLED_AFTER):
        if counts["checked"] >= limit:
            break
        supplier = booking["supplier_code"] or booking["supplier_id"]
        if not supplier or supplier in silent or not _is_turn(booking, redis):
            continue
        counts["checked"] += 1
        try:
            found = _differences(booking)
            counts["skipped"] += found is None
            differences += found or []
        except UnclearAnswer as exc:
            counts["unclear"] += 1
            _warn(booking, exc)
        except Exception as exc:
            silent.add(supplier)
            counts["failed"] += 1
            _warn(booking, exc)
    return {**counts, "differences": differences}


def _is_turn(booking: Dict[str, Any], redis: RedisHelper) -> bool:
    return redis.set_if_absent(f"flight:ticket_check:{booking['booking_id']}", 1, ONCE_A_NIGHT.total_seconds())


def _warn(booking: Dict[str, Any], exc: Exception) -> None:
    write_log(f"[TicketCheck] {booking['pnr']}: {exc}", source="flight.ticket_check.compare", type="warning")


def _differences(booking: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """None: this booking can't be compared now."""
    if outcomes.is_open(booking["booking_id"]):
        return None        # already waiting for the airline's answer or for a person
    svc = resolve_booking_supplier(booking["supplier_code"], booking["supplier_id"], system_job=True)
    if booking["pcc"] and svc.config.pcc and booking["pcc"] != svc.config.pcc:
        return None        # we would be asking the wrong office

    answer = svc.ticket_status(booking["pnr"])
    errors = (answer.get("booking") or {}).get("errors")
    if errors:
        raise UnclearAnswer(f"The supplier answered with errors: {str(errors)[:300]}")

    ours = {ticket_digits(number): str(status or "").upper() for number, status in booking["tickets"].items()}
    theirs = {ticket_digits(t["ticket_number"]): t for t in answer["tickets"]}
    unknown = [number for number, t in theirs.items() if t["live"] and number not in ours]
    elsewhere = records.known_tickets(unknown) if unknown else set()       # moved to another booking by a split

    found = [_line(booking, number, NOT_RECORDED, None, theirs[number]) for number in unknown if number not in elsewhere]
    for number, status in ours.items():
        kind = _difference(status, theirs.get(number), getattr(svc, "TICKET_LIST_LAGS", False) is True)
        if kind:
            found.append(_line(booking, number, kind, status, theirs.get(number)))
    return found


def _difference(status: str, ticket: Optional[Dict[str, Any]], list_lags: bool) -> Optional[str]:
    """`status` is ours, `ticket` is the airline's. A reissue in progress is left out."""
    if status in CLOSED_HERE:
        return STILL_LIVE if ticket and ticket["live"] else None
    if status != "ISSUED":
        return None
    if ticket is None:
        return None if list_lags else NOT_LISTED
    return NOT_LIVE if _is_closed(ticket) else None


def _is_closed(ticket: Dict[str, Any]) -> bool:
    """Not live alone is not enough: a flown ticket is not live either. Travelport gives no word for the status."""
    if ticket["live"]:
        return False
    word = str(ticket.get("status") or "").upper()
    return not word or any(closed in word for closed in CLOSED_WORDS)


def _line(booking: Dict[str, Any], number: str, kind: str, ours: Optional[str],
          ticket: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {"booking_id": booking["booking_id"], "pnr": booking["pnr"], "ticket_number": number, "kind": kind,
            "our_status": ours, "airline_status": (ticket or {}).get("status")}
