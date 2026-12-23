"""
app/helpers/flight/time_limits.py

Keeps the airline's time limit of unticketed bookings up to date. Airlines often add it to the PNR some
minutes or hours after the booking and may move it later, so the scheduler (`flight:job time-limits`, every
10 minutes) reads those PNRs again from the supplier. It only reads: nothing changes at the supplier.

To save supplier calls each PNR waits between two looks (`_wait`), kept in Redis. When a supplier does not
answer, its other PNRs are left for the next run.
"""

import datetime
from typing import Any, Dict, Optional

from app.helpers.common import write_log
from app.helpers.finance import booking as money
from app.helpers.finance import hooks as money_hooks
from app.helpers.finance.store import local_now
from app.helpers.flight import booking_records as records
from app.helpers.flight.changes import _deadline_info
from app.helpers.flight.registry import resolve_booking_supplier
from app.utils.redis_utils import RedisHelper

BOOKED_WITHIN = datetime.timedelta(days=14)
PASSED_LONG_AGO = datetime.timedelta(days=1)
SOON = datetime.timedelta(hours=3)

SHORT_WAIT = datetime.timedelta(minutes=30)
NORMAL_WAIT = datetime.timedelta(hours=3)
LONG_WAIT = datetime.timedelta(hours=6)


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
    return redis.set_if_absent(f"flight:time_limit_read:{booking['booking_id']}", 1, wait.total_seconds())


def refresh(limit: int = 10) -> Dict[str, int]:
    """Reads up to `limit` PNRs and saves their airline time limit."""
    counts = {"checked": 0, "saved": 0, "no_limit": 0, "failed": 0}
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
            counts[_read(booking)] += 1
        except Exception as exc:
            silent.add(supplier)
            counts["failed"] += 1
            write_log(f"[TimeLimit] {booking['pnr']}: {exc}", source="flight.time_limits.refresh", type="warning")
    return counts


def _read(booking: Dict[str, Any]) -> str:
    svc = resolve_booking_supplier(booking["supplier_code"], booking["supplier_id"], system_job=True)
    view = svc.pnr_view(booking["pnr"])
    airline_limit = None if view["issued_tickets"] else _deadline_info(svc, view, None)["airline_deadline"]
    if not airline_limit:
        return "no_limit"

    records.record_deadline(booking["pnr"], airline_limit)
    if airline_limit > local_now():
        money_hooks.safely("Keep the booking hold until the time limit", money.keep_holds_until, booking["booking_id"], airline_limit)
    return "saved"
