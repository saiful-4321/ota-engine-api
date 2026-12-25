"""
app/helpers/agency/cancellation.py

An agency gives up a booking on hold in the agent portal: the seats go back to the airline and the money held for it
is free again. A booking with a ticket is never cancelled here; it needs a void or refund request.
"""

from typing import Any, Dict, Optional

from app.helpers.agency.access import CANCEL
from app.helpers.finance.store import Store, finance_transaction
from app.helpers.flight.access import Caller, Directory
from app.models.flight_schemas import CancelItineraryRequest


def may_cancel(store: Store, caller: Caller, booking: Dict[str, Any]) -> Dict[str, Any]:
    reason = _refusal(store, booking)
    if reason is None and not Directory(store.db).has_permission(int(caller.user_id), CANCEL):
        reason = "You don't have the right to cancel. Ask your agency's admin."
    return {"allowed": reason is None, "reason": reason}


def cancel(caller: Caller, booking_id: int) -> str:
    """Returns the PNR that is gone. The supplier is asked for live tickets first (operations.cancel_pnr)."""
    from app.helpers.agency import bookings      # bookings shows what may be cancelled, so it imports this module
    from app.helpers.flight import operations
    with finance_transaction() as store:
        booking = bookings.find(store, caller, booking_id)
        booking["tickets"] = bookings.tickets_of(store, [booking_id])
        reason = _refusal(store, booking)
    if reason:
        raise ValueError(reason)

    answer = operations.cancel_pnr(CancelItineraryRequest(pnr=booking["pnr_code"]), None, caller)
    if answer.get("status") != "success":
        raise ValueError("The airline did not cancel this booking. Please try again, or ask our team.")
    return booking["pnr_code"]


def _refusal(store: Store, booking: Dict[str, Any]) -> Optional[str]:
    from app.helpers.agency.bookings import ON_HOLD
    if booking["status"] not in ON_HOLD or not booking["pnr_code"] or any(t["is_live"] for t in booking["tickets"]):
        return "Only a booking on hold, without a ticket, can be cancelled here."
    if store.scalar("SELECT COUNT(*) FROM at_after_sales_requests WHERE booking_id = :id AND type = 'issue' "
                    "AND status = 'in_progress'", id=booking["id"]):
        return "Our team is issuing this ticket now. Please call us if it must stop."
    return None
