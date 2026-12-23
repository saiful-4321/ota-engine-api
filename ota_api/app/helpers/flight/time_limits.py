"""
app/helpers/flight/time_limits.py

Keeps the airline's time limit of unticketed bookings up to date. Airlines often add it to the PNR some
minutes or hours after the booking and may move it later, so the scheduler (`flight:job time-limits`, every
10 minutes) reads those PNRs again. It only reads: nothing changes at the supplier.

A PNR the supplier no longer has (or without any flight left) becomes EXPIRED here and its wallet hold is
released, but only when the supplier clearly says so twice, SHORT_WAIT apart. A failed read never counts.

To save supplier calls each PNR waits between two looks (`_wait`), kept in Redis. When a supplier does not
answer, its other PNRs are left for the next run.
"""

import datetime
from typing import Any, Dict, Optional

from app.helpers.common import write_log
from app.helpers.finance import booking as money
from app.helpers.finance import hooks as money_hooks
from app.helpers.finance.journal import Context
from app.helpers.finance.store import local_now
from app.helpers.flight import booking_records as records
from app.helpers.flight import outcomes
from app.helpers.flight.changes import _deadline_info
from app.helpers.flight.registry import resolve_booking_supplier
from app.utils.redis_utils import RedisHelper

BOOKED_WITHIN = datetime.timedelta(days=14)
PASSED_LONG_AGO = datetime.timedelta(days=1)
SOON = datetime.timedelta(hours=3)

SHORT_WAIT = datetime.timedelta(minutes=30)
NORMAL_WAIT = datetime.timedelta(hours=3)
LONG_WAIT = datetime.timedelta(hours=6)

CANCELLED_FLIGHT = ("HX", "XX")       # segment status: cancelled by the airline / by us


def _wait(limit: Optional[datetime.datetime], booked_at: Optional[datetime.datetime]) -> datetime.timedelta:
    """How long until this PNR is read again. `booked_at` is UTC, `limit` is local time."""
    if limit:
        return SHORT_WAIT if datetime.timedelta(0) < limit - local_now() < SOON else NORMAL_WAIT
    is_new = booked_at and datetime.datetime.utcnow() - booked_at < datetime.timedelta(days=1)
    return SHORT_WAIT if is_new else LONG_WAIT


def _is_turn(booking: Dict[str, Any], redis: RedisHelper) -> bool:
    limit = booking["ticketing_time_limit"]
    if limit and local_now() - limit > PASSED_LONG_AGO:
        return False
    wait = _wait(limit, booking["booked_at"])
    return redis.set_if_absent(_read_key(booking), 1, wait.total_seconds())


def _read_key(booking: Dict[str, Any]) -> str:
    return f"flight:time_limit_read:{booking['booking_id']}"


def refresh(limit: int = 10) -> Dict[str, int]:
    """Reads up to `limit` PNRs and saves their airline time limit."""
    counts = {"checked": 0, "saved": 0, "no_limit": 0, "gone": 0, "expired": 0, "failed": 0}
    redis, silent = RedisHelper(), set()
    since = datetime.datetime.utcnow() - BOOKED_WITHIN

    for booking in records.awaiting_ticket(since):
        if counts["checked"] >= limit:
            break
        supplier = booking["supplier_code"] or booking["supplier_id"]
        if not supplier or supplier in silent or not _is_turn(booking, redis):
            continue
        counts["checked"] += 1
        try:
            counts[_read(booking, redis)] += 1
        except Exception as exc:
            silent.add(supplier)
            counts["failed"] += 1
            write_log(f"[TimeLimit] {booking['pnr']}: {exc}", source="flight.time_limits.refresh", type="warning")
    return counts


def _read(booking: Dict[str, Any], redis: RedisHelper) -> str:
    svc = resolve_booking_supplier(booking["supplier_code"], booking["supplier_id"], system_job=True)
    view = svc.pnr_view(booking["pnr"])
    if _is_gone(view):
        return _gone(booking, svc, redis)
    redis.delete_key(_gone_key(booking))

    airline_limit = None if view["issued_tickets"] else _deadline_info(svc, view, None)["airline_deadline"]
    if not airline_limit:
        return "no_limit"

    records.record_deadline(booking["pnr"], airline_limit)
    if airline_limit > local_now():
        money_hooks.safely("Keep the booking hold until the time limit", money.keep_holds_until, booking["booking_id"], airline_limit)
    return "saved"


def _is_gone(view: Dict[str, Any]) -> bool:
    """The supplier has no such booking, or the booking has no flight left. Any other error is not an answer."""
    if view["issued_tickets"]:
        return False
    errors = view["raw"].get("errors") or []
    if any(isinstance(e, dict) and e.get("type") == "BOOKING_NOT_FOUND" for e in errors):       # Sabre
        return True
    flights = [str(s.get("status") or "").upper() for s in view["segments"]]
    return bool(view["passengers"]) and not errors and all(status in CANCELLED_FLIGHT for status in flights)


def _gone_key(booking: Dict[str, Any]) -> str:
    return f"flight:pnr_gone:{booking['booking_id']}"


def _gone(booking: Dict[str, Any], svc: Any, redis: RedisHelper) -> str:
    """First time: remember it and ask again soon. Second time: the booking is over."""
    other_pcc = booking["pcc"] and svc.config.pcc and booking["pcc"] != svc.config.pcc
    if other_pcc or outcomes.is_open(booking["booking_id"]):
        return "gone"       # we may be asking the wrong office, or a ticket may still turn up: a person decides

    if redis.set_if_absent(_gone_key(booking), 1, datetime.timedelta(days=1).total_seconds()):
        redis.set_data_ttl(_read_key(booking), 1, ttl_minutes=SHORT_WAIT.total_seconds() / 60)
        return "gone"

    reason = "The airline no longer has this booking"
    if not records.record_hold_expired(booking["pnr"], booking["ticketing_time_limit"], reason):
        return "gone"
    redis.delete_key(_gone_key(booking))
    money_hooks.safely("Release booking hold", money.release_holds, booking["booking_id"], "expiry", reason,
                       Context(channel="job:time_limits"))
    return "expired"
