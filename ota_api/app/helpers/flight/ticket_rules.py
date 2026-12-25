"""
app/helpers/flight/ticket_rules.py

Only a live (ISSUED) ticket of this PNR's booking in our records may be voided, refunded or reissued. Checked
before the supplier is called and before any money moves, for everyone: agencies, our staff and background jobs.

`snapshot` is logger.get_booking_snapshot(pnr). Refusals are ValueErrors (HTTP 400), worded for the agent.
"""

import re
from typing import Any, Dict, Optional


def ticket_digits(number: Any) -> str:
    """The number as the airline knows it: 157-1234567890 and 157 1234567890 are 1571234567890."""
    return re.sub(r"[\s-]", "", str(number or ""))


def recorded_number(snapshot: Optional[Dict[str, Any]], ticket_number: str) -> Optional[str]:
    """The ticket's number exactly as this booking keeps it (our records and the books are matched on it)."""
    wanted = ticket_digits(ticket_number)
    return next((n for n in (snapshot or {}).get("ticket_statuses") or {} if ticket_digits(n) == wanted), None)


def assert_live_ticket(snapshot: Optional[Dict[str, Any]], ticket_number: str, action: str,
                       allow_pending: bool = False) -> str:
    """
    Returns the ticket's number as recorded. `action` is "voided", "refunded" or "reissued".
    A REISSUE_PENDING ticket passes only with `allow_pending` (the retry of its own reissue): its itinerary was
    already changed, and a reissue record and a wallet hold wait for that retry.
    """
    number = recorded_number(snapshot, ticket_number)
    if number is None:
        raise ValueError(f"Ticket {ticket_number} is not on this booking in our records, so it can't be {action}. "
                         f"Check the ticket number, or contact support.")
    status = str(snapshot["ticket_statuses"][number] or "").upper()
    if status == "ISSUED" or (status == "REISSUE_PENDING" and allow_pending):
        return number
    if status == "REISSUE_PENDING":
        raise ValueError(f"Ticket {ticket_number} has a reissue in progress, so it can't be {action}. Finish it with "
                         f"\"Retry reissue\" (or have the pending reissue resolved) first.")
    raise ValueError(f"Ticket {ticket_number} is {status.lower() or 'not issued'}, so it can't be {action}.")


def assert_voidable(snapshot: Optional[Dict[str, Any]], ticket_number: str) -> str:
    number = assert_live_ticket(snapshot, ticket_number, "voided")
    _refuse_reissued(snapshot, number)
    return number


def _refuse_reissued(snapshot: Dict[str, Any], number: str) -> None:
    """
    Blocked for now: voiding a reissued ticket pays back the original sale too, and BSP hasn't answered yet whether
    the airline reopens the old ticket. To lift the block, remove this check (and AtFlightTicket::isReissued, back office).
    """
    if number in (snapshot.get("reissued_tickets") or []):
        raise ValueError(f"Ticket {number} was reissued, so it can't be voided here. Contact support.")
