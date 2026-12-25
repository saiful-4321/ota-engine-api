"""
What happened, also when nothing went wrong, for the "Booking Story" page of the panel:

  request   somebody searched, booked, issued …, with the answer and how long it took
  money     a wallet hold, release, charge or refund
  status    a booking or ticket changed

Money and status are sent only after their database transaction is saved: what was rolled back never happened.
"""

import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Optional

from sqlalchemy import event
from sqlalchemy.orm import Session, object_session

from app.models.otadb.AtAuditEvent import AtAuditEvent
from app.services.monitoring.masking import mask_text, safe_context
from app.services.monitoring.reporter import RequestErrors, add_request, current_request
from app.services.monitoring.sender import ErrorSender
from config import APP_ENV, MONITORING_TOKEN, MONITORING_URL

Activity = Dict[str, Any]
WATCHED = re.compile(r"/api/v\d+/(flights|finance/postings)\b(?!/jobs/)")
WHO = ("request_id", "user_id", "user_name", "agency_id", "booking_id", "pnr", "supplier")
PENDING = "monitoring_activities"        # kept on the database session until it commits

REQUESTS = {
    "search": "Search", "price": "Check the price", "book": "Book", "pnr/details": "Open the PNR",
    "pnr/cancel": "Cancel the PNR", "ticket/status": "Check the tickets", "ticket/issue": "Issue the ticket",
    "ticket/void": "Void the ticket", "ticket/refund/quote": "Ask the refund amount", "ticket/refund": "Refund the ticket",
    "ticket/exchange/quote": "Ask the reissue price", "ticket/exchange": "Reissue the ticket", "seats/map": "Open the seat map",
    "finance/postings": "Money entry from the back office",
}
PASSENGERS = (("adult", "adults"), ("child", "children"), ("infant", "infants"))
MONEY = {"hold": "Wallet hold", "release": "Hold released", "capture": "Wallet charged from the hold",
         "debit": "Wallet charged", "credit": "Wallet credited"}
# Only these: the details of an audit row can also hold passenger names
STATUS_DETAILS = ("pnr", "new_pnr", "supplier", "tickets", "old_tickets", "new_tickets", "segments", "action", "error",
                  "reason", "remarks", "deadline", "amount", "amount_collected", "penalty", "currency")


class ActivitySender(ErrorSender):
    PATH, FIELD = "activities", "activities"


activity_sender = ActivitySender(MONITORING_URL, MONITORING_TOKEN, "log/monitoring_waiting_activities.log")


# ── Requests ─────────────────────────────────────────────────────────────
def report_request(page: RequestErrors, status: Optional[int], refusal: str = "") -> None:
    """One finished request. `refusal` is what we answered when it failed."""
    path = page.scope.get("path", "")
    if not activity_sender.enabled or not WATCHED.match(path) or page.scope.get("method") == "GET":
        return
    try:
        took = time.monotonic() - page.started
        activity_sender.send([_activity(
            "request", _request_title(path, page.body), failed=not status or status >= 400, status_code=status,
            duration_ms=int(took * 1000), detail={"answer": mask_text(refusal)[:2000]} if refusal else None,
            occurred_at=(datetime.now(timezone.utc) - timedelta(seconds=took)).isoformat())])
    except Exception:
        pass        # monitoring must never break the work it watches


def _request_title(path: str, body: bytes) -> str:
    name = path.split("/", 3)[-1].strip("/")
    name = name[len("flights/"):] if name.startswith("flights/") else name
    title = REQUESTS.get(name) or name.replace("/", " ").replace("-", " ").replace("_", " ").capitalize()
    return f"{title} {_trip(json.loads(body))}" if name == "search" and body else title


def _trip(search: Dict[str, Any]) -> str:
    """DAC-DXB 2027-01-10, back 2027-01-20, 2 adults 1 child"""
    legs = search.get("segments") or [search]
    trip = ", ".join(f"{leg.get('origin')}-{leg.get('destination')} {leg.get('departure_date') or ''}".strip() for leg in legs)
    if search.get("return_date"):
        trip += f", back {search['return_date']}"
    people = [f"{search[many]} {one if search[many] == 1 else many}" for one, many in PASSENGERS if search.get(many)]
    return f"{trip}, {' '.join(people)}" if people else trip


# ── Money and status ─────────────────────────────────────────────────────
def money_moved(db: Session, *, action: str, amount: Any, reason: str, booking_id: Optional[int], agency_id: int,
                tier: str, note: Optional[str]) -> None:
    title = f"{MONEY.get(action, action)}: {Decimal(str(amount)):,.2f} BDT for {reason.replace('_', ' ')}"
    _when_saved(db, "money", title, booking_id=booking_id, agency_id=agency_id,
                detail={"action": action, "amount": str(amount), "reason": reason, "wallet_of": tier, "note": note})


@event.listens_for(AtAuditEvent, "after_insert")
def _status_changed(_mapper, _connection, row: AtAuditEvent) -> None:
    details = {key: value for key, value in (row.details or {}).items() if key in STATUS_DETAILS and value}
    failed = details.get("action") == "TICKET_FAILED"
    title = "Ticketing failed" if failed else str(row.event_type).replace("_", " ").capitalize()
    if row.new_value and row.new_value != row.old_value:
        title += f": {row.old_value} → {row.new_value}" if row.old_value else f": {row.new_value}"
    _when_saved(object_session(row), "status", title, booking_id=row.booking_id, pnr=details.get("pnr"), failed=failed,
                detail=details)


def _when_saved(db: Optional[Session], kind: str, title: str, **data: Any) -> None:
    if db is None or not activity_sender.enabled:
        return
    try:
        db.info.setdefault(PENDING, []).append(_activity(kind, title, **data))
    except Exception:
        pass


@event.listens_for(Session, "after_commit")
def _saved(db: Session) -> None:
    activities = db.info.pop(PENDING, None)
    if not activities:
        return
    page = current_request.get()
    if page is not None:        # a new booking has no PNR in its request, so the request learns it here
        for activity in activities:
            page.booking.update({key: activity[key] for key in ("pnr", "booking_id") if activity.get(key)})
    activity_sender.send(activities)


@event.listens_for(Session, "after_rollback")
def _undone(db: Session) -> None:
    db.info.pop(PENDING, None)


def _activity(kind: str, title: str, detail: Optional[Dict[str, Any]] = None, failed: bool = False, **data: Any) -> Activity:
    page, info = current_request.get(), {"supplier": None}
    if page is not None:
        add_request(info, {}, page)
        info.update({key: value for key, value in page.booking.items() if not info.get(key)})
    return {
        "uuid": str(uuid.uuid4()), "environment": APP_ENV, "kind": kind, "title": mask_text(title)[:500], "failed": failed,
        "occurred_at": datetime.now(timezone.utc).isoformat(), "operation": info.get("path"),
        "detail": safe_context({key: value for key, value in (detail or {}).items() if value}),
        **{name: info.get(name) for name in WHO},
        **{key: value for key, value in data.items() if value is not None},
    }
