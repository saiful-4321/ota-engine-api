"""
What our records keep when tickets are given back: the refund with its amounts, the ticket and booking status,
the status history and the audit event. Online and offline refunds save through here, so they look the same.
"""

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from app.helpers.finance.money import ZERO, s4, split
from app.helpers.finance.store import Store, new_uuid

LIVE = ("ISSUED", "REISSUE_PENDING")


@dataclass
class Refund:
    """In BDT. `kept` is what the airline did not return; `tax` is the part of `amount` that is taxes."""
    amount: Decimal
    kept: Decimal = ZERO
    tax: Decimal = ZERO
    reference: Optional[str] = None
    reason: Optional[str] = None
    remarks: Optional[str] = None
    airline_cancelled: bool = False


def save_refund(s: Store, booking_id: int, tickets: List[Dict[str, Any]], refund: Refund, actor_id: Any,
                source: str) -> None:
    """`tickets`: rows with id, ticket_number and total_amount. `source` is shown in the history (API, offline)."""
    now = s.now()
    refund_id = s.insert("at_refunds", {
        "uuid": new_uuid(), "booking_id": booking_id, "type": "refund",
        "refund_type": "INVOLUNTARY" if refund.airline_cancelled else "VOLUNTARY",
        "status": "COMPLETED", "supplier_reference": refund.reference, "reason": refund.reason,
        "remarks": refund.remarks, "actioned_by": _number(actor_id), "processed_at": now, "created_at": now,
        "updated_at": now})
    _save_items(s, refund_id, tickets, refund)
    set_ticket_status(s, tickets, "REFUNDED")
    left = live_tickets(s, booking_id)
    _close(s, booking_id, "REFUND", "PARTIAL_REFUNDED" if left else "REFUNDED", tickets, actor_id, source,
           {"amount": str(refund.amount), "tax": str(refund.tax), "kept_by_airline": str(refund.kept),
            "reference": refund.reference, "airline_cancelled": refund.airline_cancelled})


def save_void(s: Store, booking_id: int, tickets: List[Dict[str, Any]], actor_id: Any, source: str) -> None:
    set_ticket_status(s, tickets, "VOIDED", voided_at=s.now())
    left = live_tickets(s, booking_id)
    _close(s, booking_id, "VOID", None if left else "VOIDED", tickets, actor_id, source, {})


def set_ticket_status(s: Store, tickets: Sequence[Dict[str, Any]], status: str, **more: Any) -> None:
    for ticket in tickets:
        s.update("at_flight_tickets", int(ticket["id"]),
                 {"status": status, "ticket_status": status, "updated_at": s.now(), **more})


def live_tickets(s: Store, booking_id: int) -> List[str]:
    rows = s.rows("SELECT ticket_number, status FROM at_flight_tickets WHERE booking_id = :b", b=booking_id)
    return [r["ticket_number"] for r in rows if str(r["status"] or "").upper() in LIVE]


def _save_items(s: Store, refund_id: int, tickets: List[Dict[str, Any]], refund: Refund) -> None:
    """Each ticket's part follows its own fare: an infant's ticket gets an infant's part."""
    fares = [Decimal(str(t.get("total_amount") or 0)) for t in tickets]
    weights = fares if all(fare > 0 for fare in fares) else [Decimal(1)] * len(tickets)
    parts = zip(tickets, split(refund.amount, weights), split(refund.kept, weights), split(refund.tax, weights))
    for ticket, amount, kept, tax in parts:
        s.insert("at_refund_items", {"refund_id": refund_id, "ticket_id": ticket["id"], "refund_amount": s4(amount),
                                     "penalty_amount": s4(kept), "tax_refund_amount": s4(tax), "created_at": s.now()})


def _close(s: Store, booking_id: int, event: str, status: Optional[str], tickets: List[Dict[str, Any]], actor_id: Any,
           source: str, details: Dict[str, Any]) -> None:
    """The booking takes `status` (None keeps the one it has), and the change is written down."""
    old = s.scalar("SELECT status FROM at_bookings WHERE id = :id", id=booking_id)
    if status and status != str(old or "").upper():
        s.update("at_bookings", booking_id, {"status": status, "booking_status": status, "updated_at": s.now()})
        s.insert("at_booking_status_history", {"booking_id": booking_id, "old_status": old, "new_status": status,
                                               "remarks": f"{event} via {source}", "created_at": s.now()})
    s.insert("at_audit_events", {
        "booking_id": booking_id, "event_type": event, "old_value": old, "new_value": status or old,
        "details": json.dumps({"tickets": [t["ticket_number"] for t in tickets], "source": source, **details}),
        "actor_type": "USER" if actor_id else "SYSTEM", "actor_id": str(actor_id) if actor_id else None,
        "created_at": s.now()})


def _number(actor_id: Any) -> Optional[int]:
    return int(actor_id) if actor_id and str(actor_id).isdigit() else None
