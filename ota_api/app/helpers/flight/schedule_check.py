"""
app/helpers/flight/schedule_check.py

Has the airline changed or cancelled a flight of a ticketed booking? Airlines write it into the PNR and tell nobody,
so the scheduler (`flight:job schedule-check`, every 10 minutes) reads the PNRs that still have a flight ahead, the
soonest first. It only reads and returns what differs: the back office saves it and tells the agency.

A PNR waits between two looks (Redis): 4 hours when it flies within 3 days, else a day. A flight that is gone is
reported only when two answers in a row miss it, SHORT_WAIT apart. A failed or unclear answer is never a change.
"""

import datetime
from typing import Any, Dict, List, Optional, Tuple

from app.helpers.common import write_log
from app.helpers.finance.store import local_now
from app.helpers.flight import booking_records as records
from app.helpers.flight import outcomes
from app.helpers.flight.registry import resolve_booking_supplier
from app.utils.redis_utils import RedisHelper

SOON = datetime.timedelta(days=3)
SOON_WAIT = datetime.timedelta(hours=4)
NORMAL_WAIT = datetime.timedelta(hours=22)
SHORT_WAIT = datetime.timedelta(minutes=30)

# Flight times are local to the airport. A flight that has left may drop off the PNR, so one is called gone
# only when it is still ahead wherever the airport is.
CLEARLY_AHEAD = datetime.timedelta(hours=8)
MOVED_AT_MOST = datetime.timedelta(days=3)

# The airline does not fly it, or it is the old line kept next to the new one after a schedule change
NOT_FLYING = ("HX", "XX", "UN", "UC", "NO", "WK", "WL", "WN", "CANCELLED", "CANCELED")

CHANGED, GONE = "changed", "cancelled"


def check(limit: int = 10) -> Dict[str, Any]:
    """Reads up to `limit` PNRs. `changes` has one line per flight that differs."""
    counts = {"checked": 0, "failed": 0, "unclear": 0, "skipped": 0}
    changes: List[Dict[str, Any]] = []
    redis, silent = RedisHelper(), set()

    for booking in records.ticketed_and_ahead(local_now()):
        if counts["checked"] >= limit:
            break
        supplier = booking["supplier_code"] or booking["supplier_id"]
        if not supplier or supplier in silent or not _is_turn(booking, redis):
            continue
        counts["checked"] += 1
        try:
            outcome, found = _read(booking, redis)
            if outcome:
                counts[outcome] += 1
            changes += found
        except Exception as exc:
            silent.add(supplier)
            counts["failed"] += 1
            _ask_again_soon(booking, redis)
            write_log(f"[ScheduleCheck] {booking['pnr']}: {exc}", source="flight.schedule_check.check", type="warning")
    return {**counts, "changes": changes}


def _is_turn(booking: Dict[str, Any], redis: RedisHelper) -> bool:
    soon = booking["segments"][0]["departure"] - local_now() < SOON
    return redis.set_if_absent(_read_key(booking), 1, (SOON_WAIT if soon else NORMAL_WAIT).total_seconds())


def _read_key(booking: Dict[str, Any]) -> str:
    return f"flight:schedule_read:{booking['booking_id']}"


def _read(booking: Dict[str, Any], redis: RedisHelper) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """(why it could not be compared, the changes)"""
    if outcomes.is_open(booking["booking_id"]):
        return "skipped", []        # a reissue or refund is under way: its flights are not settled
    svc = resolve_booking_supplier(booking["supplier_code"], booking["supplier_id"], system_job=True)
    if booking["pcc"] and svc.config.pcc and booking["pcc"] != svc.config.pcc:
        return "skipped", []        # we would be asking the wrong office

    view = svc.pnr_view(booking["pnr"])
    if view["raw"].get("errors") or not view["passengers"]:
        return "unclear", []

    found = compare(booking["segments"], view["segments"])
    found = _without_first_misses(booking, found, redis)
    return None, [{"booking_id": booking["booking_id"], "pnr": booking["pnr"], **c} for c in found]


def _ask_again_soon(booking: Dict[str, Any], redis: RedisHelper) -> None:
    redis.set_data_ttl(_read_key(booking), 1, ttl_minutes=SHORT_WAIT.total_seconds() / 60)


def _without_first_misses(booking: Dict[str, Any], found: List[Dict[str, Any]], redis: RedisHelper) -> List[Dict[str, Any]]:
    """Leaves out a flight that is missing for the first time. One that is there again starts from zero."""
    gone = [c["segment_id"] for c in found if c["kind"] == GONE]
    for flight in booking["segments"]:
        if flight["segment_id"] not in gone:
            redis.delete_key(_missing_key(flight["segment_id"]))
    first = [i for i in gone if redis.set_if_absent(_missing_key(i), 1, datetime.timedelta(days=2).total_seconds())]
    if first or len(gone) < len(found):     # a moved flight too: if the back office could not save it, it is found again
        _ask_again_soon(booking, redis)
    return [c for c in found if c["segment_id"] not in first]


def _missing_key(segment_id: int) -> str:
    return f"flight:schedule_gone:{segment_id}"


def compare(ours: List[Dict[str, Any]], airline: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """`ours`: our flights still ahead. `airline`: every flight on the PNR now."""
    flying = [f for f in (_flight(s) for s in airline if str(s.get("status") or "").upper() not in NOT_FLYING) if f]
    unmatched, pairs = list(flying), []
    for same in (_same_flight, _same_number, _same_day, _near):        # the sure matches first, so that they are not taken by a guess
        for flight in ours:
            if any(flight is mine for mine, _ in pairs):
                continue
            options = [f for f in unmatched if same(flight, f)]
            if options:
                match = min(options, key=lambda f: abs(f["departure"] - flight["departure"]))
                unmatched.remove(match)
                pairs.append((flight, match))

    changes = [_change(CHANGED, mine, theirs) for mine, theirs in pairs if _differs(mine, theirs)]
    matched = [id(mine) for mine, _ in pairs]
    gone = [f for f in ours if id(f) not in matched and f["departure"] - local_now() > CLEARLY_AHEAD]
    return changes + [_change(GONE, f, None, instead=unmatched) for f in gone]


def _flight(segment: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    departure = _at(segment.get("date"), segment.get("time"))
    if not departure:
        return None
    return {"origin": segment["origin"], "destination": segment["destination"], "carrier": str(segment["carrier"] or "").strip().upper(),
            "flight_number": str(segment["flight_number"] or "").strip().lstrip("0"), "departure": departure,
            "arrival": _at(segment.get("arrival_date"), segment.get("arrival_time")),
            "duration_minutes": segment.get("duration_minutes")}


def _at(date: Any, time: Any) -> Optional[datetime.datetime]:
    try:
        return datetime.datetime.fromisoformat(f"{str(date)[:10]}T{str(time)[:5]}")
    except ValueError:
        return None


def _near(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    return (a["origin"], a["destination"]) == (b["origin"], b["destination"]) \
        and abs(a["departure"] - b["departure"]) <= MOVED_AT_MOST


def _same_number(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    return _near(a, b) and (a["carrier"], a["flight_number"]) == (b["carrier"], b["flight_number"])


def _same_day(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    return _near(a, b) and a["departure"].date() == b["departure"].date()


def _same_flight(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    return _same_number(a, b) and _same_day(a, b)


def _differs(mine: Dict[str, Any], theirs: Dict[str, Any]) -> bool:
    arrival_moved = mine["arrival"] and theirs["arrival"] and mine["arrival"] != theirs["arrival"]
    return bool(mine["departure"] != theirs["departure"] or arrival_moved or not _same_number(mine, theirs))


def _change(kind: str, mine: Dict[str, Any], theirs: Optional[Dict[str, Any]],
            instead: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {"kind": kind, "segment_id": mine["segment_id"], "old": _public(mine), "new": _public(theirs) if theirs else None,
            "other_flights": [_public(f) for f in instead or []]}


def _public(flight: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("origin", "destination", "carrier", "flight_number", "duration_minutes")
    times = {k: flight[k].strftime("%Y-%m-%d %H:%M:%S") if flight[k] else None for k in ("departure", "arrival")}
    return {**{k: flight[k] for k in keys}, **times}
