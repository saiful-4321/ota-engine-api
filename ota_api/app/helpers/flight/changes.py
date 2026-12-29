"""
app/helpers/flight/changes.py

Booking changes that keep the PNR and do not reissue the ticket: passenger details, SSRs, segment
cancellation, PNR split, ticketing deadline and hold expiry.

Every workflow: check the caller may act on the PNR → read the live PNR from the supplier →
validate the request against it (HTTP 400 when it does not fit the PNR) → change it at the supplier →
mirror the change in our database (booking_records). Validation that needs only the request is done
by the schemas (HTTP 422).
"""

import datetime
from typing import Any, Dict, Optional

from app.helpers.finance import booking as money
from app.helpers.finance import hooks as money_hooks
from app.helpers.finance.journal import Context
from app.helpers.flight import booking_records as records
from app.helpers.flight import outcomes
from app.helpers.flight.access import Caller, can_run_jobs
from app.helpers.flight.booking_lock import one_at_a_time, refuse_while_checking
from app.helpers.flight.operations import _booking
from app.helpers.flight.registry import resolve_request_service, resolve_booking_supplier
from app.helpers.common import write_log
from app.models.flight_schemas import (
    HoldExpireRequest, PassengerUpdateRequest, SegmentCancelRequest, SplitPNRRequest, SSRRequest,
    TicketingDeadlineRequest, CancelItineraryRequest,
)
from app.utils.clock import to_utc
from app.utils.flight import format_cancel_response
from app.utils.flight.deadlines import find_deadlines, in_local_time, parse_duration_minutes
from app.utils.flight.pnr_changes import check_passengers, check_same_passengers, check_segments, check_split

CLOSED_STATUSES = ("CANCELLED", "VOIDED", "REFUNDED", "EXPIRED", "FAILED")


def _load(request: Any, query_supplier: Optional[str], caller: Caller, changes_trip: bool = False):
    snapshot = _booking(request.pnr, caller)
    if changes_trip:
        refuse_while_checking(snapshot)
    svc = resolve_request_service(request, query_supplier, snapshot, post_booking=True)
    return svc, svc.pnr_view(request.pnr)


def _base(view: Dict[str, Any], svc: Any, message: str) -> Dict[str, Any]:
    return {"status": "success", "message": message, "pnr": view["pnr"], "supplier_code": svc.supplier_code}


# ── Passengers ───────────────────────────────────────────────────────────────

@one_at_a_time
def update_passengers(request: PassengerUpdateRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc, view = _load(request, query_supplier, caller, changes_trip=True)
    check_passengers(view, [c.passenger for c in request.passengers])
    renamed = [c.passenger for c in request.passengers if c.name]
    if renamed and view["issued_tickets"]:
        raise ValueError(
            f"PNR {request.pnr} is ticketed — a name correction now needs a reissue by the airline. "
            f"Nothing was changed."
        )
    result = svc.update_passengers(request.pnr, request.passengers, view, records.stored_passengers(request.pnr))
    body = _base(view, svc, "Passenger details updated")
    body.update({
        "updated_passengers": [c.passenger for c in request.passengers],
        "warnings": result.get("warnings") or [],
        "record_saved": records.record_passenger_updates(request.pnr, request.passengers, caller.user_id),
    })
    return body


# ── SSRs ─────────────────────────────────────────────────────────────────────

def _check_ssr_targets(view: Dict[str, Any], request: SSRRequest) -> None:
    check_passengers(view, [s.passenger for s in request.services])
    check_segments(view, sorted({n for s in request.services for n in (s.segments or [])}))


def add_ssrs(request: SSRRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc, view = _load(request, query_supplier, caller)
    _check_ssr_targets(view, request)
    by_number = {p["number"]: p for p in view["passengers"]}
    present, new = [], []
    for s in request.services:
        index = by_number[s.passenger].get("index")
        exists = any(x["code"] == s.code and index in x["passengers"] for x in view["ssrs"])
        (present if exists and not s.segments else new).append(s)

    body = _base(view, svc, "SSR added" if new else "Nothing to add — every SSR is already on the PNR")
    body["already_present"] = [{"passenger": s.passenger, "code": s.code} for s in present]
    body["added"] = [{"passenger": s.passenger, "code": s.code, "segments": s.segments or "all"} for s in new]
    if new:
        result = svc.add_ssrs(request.pnr, new, view)
        body["warnings"] = result.get("warnings") or []
        body["record_saved"] = records.record_ssrs(request.pnr, "SSR_ADD", new, caller.user_id)
    # The airline confirms (HK) or refuses (UN/NO) each request later — check /pnr/details
    body["note"] = "The airline confirms each request separately; check its status with /pnr/details."
    return body


def remove_ssrs(request: SSRRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc, view = _load(request, query_supplier, caller)
    _check_ssr_targets(view, request)
    svc.remove_ssrs(request.pnr, request.services, view)
    body = _base(view, svc, "SSR removed")
    body["removed"] = [{"passenger": s.passenger, "code": s.code} for s in request.services]
    body["record_saved"] = records.record_ssrs(request.pnr, "SSR_REMOVE", request.services, caller.user_id)
    return body


# ── Segments ─────────────────────────────────────────────────────────────────

@one_at_a_time
def cancel_segments(request: SegmentCancelRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc, view = _load(request, query_supplier, caller, changes_trip=True)
    check_segments(view, request.segments)
    if len(request.segments) == len(view["segments"]):
        raise ValueError("Every segment was listed — cancel the whole booking with /pnr/cancel instead")
    if view["issued_tickets"]:
        raise ValueError(
            f"PNR {request.pnr} is ticketed ({', '.join(view['issued_tickets'])}). Dropping flights from a ticket "
            f"needs an exchange (/ticket/exchange/quote) or a refund — nothing was changed."
        )
    cancelled = [s for s in view["segments"] if s["number"] in request.segments]
    svc.cancel_segments(request.pnr, request.segments, view)

    body = _base(view, svc, f"Segment(s) {', '.join(map(str, request.segments))} cancelled")
    body.update({
        "cancelled_segments": [_public_segment(s) for s in cancelled],
        "remaining_segments": [_public_segment(s) for s in view["segments"] if s["number"] not in request.segments],
        # The stored fare covered the old itinerary
        "reprice_required": True,
        "next_step": "Reprice the PNR (/pnr/reprice) and confirm the new fare before /ticket/issue.",
        "record_saved": records.record_segments_cancelled(request.pnr, cancelled, caller.user_id),
    })
    return body


def _public_segment(s: Dict[str, Any]) -> Dict[str, Any]:
    return {k: s.get(k) for k in ("number", "carrier", "flight_number", "origin", "destination", "date")}


# ── Split ────────────────────────────────────────────────────────────────────

@one_at_a_time
def split_pnr(request: SplitPNRRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    """
    Moves passengers to a new PNR at the airline, then in our records. With `new_pnr` the airline (or the supplier's
    own screen) has already split it, and only our records change.
    """
    snapshot = _booking(request.pnr, caller, job="reissue")
    refuse_while_checking(snapshot)
    if request.new_pnr and not (caller.is_our_staff or caller.is_staff):
        raise PermissionError("Only our staff can enter a split that was made with the supplier")
    ours = records.split_view(request.pnr)
    _check_splittable(ours, snapshot, request)

    if request.new_pnr:
        supplier_code, new_pnr = (snapshot or {}).get("supplier_code"), request.new_pnr
    else:
        svc = resolve_request_service(request, query_supplier, snapshot, post_booking=True)
        view = svc.pnr_view(request.pnr)
        check_same_passengers(ours, view)
        supplier_code, new_pnr = svc.supplier_code, svc.split_pnr(request.pnr, request.passengers, view)["new_pnr"]

    saved = records.record_split(request.pnr, new_pnr, request.passengers, caller.user_id)
    if request.new_pnr and not saved:
        raise ValueError("The split could not be saved, so nothing was changed. Try again, or tell our technical team.")
    body = {
        "status": "success", "message": f"Passenger(s) {', '.join(map(str, request.passengers))} moved to {new_pnr}",
        "pnr": request.pnr, "supplier_code": supplier_code, "new_pnr": new_pnr, "new_booking": saved,
        "moved_passengers": [_public_passenger(p) for p in ours["passengers"] if p["number"] in request.passengers],
        "remaining_passengers": [_public_passenger(p) for p in ours["passengers"] if p["number"] not in request.passengers],
        "record_saved": bool(saved),
    }
    if not saved:
        body["warning"] = (f"The airline split the PNR and the new one is {new_pnr}, but it could not be saved here. "
                           f"Don't split again: enter {new_pnr} as a split that is already done.")
    if not ours["issued_tickets"]:
        body["next_step"] = f"Reprice both PNRs ({request.pnr} and {new_pnr}) before ticketing."
    return body


def _check_splittable(ours: Optional[Dict[str, Any]], snapshot: Optional[Dict[str, Any]], request: SplitPNRRequest) -> None:
    if not ours:
        raise ValueError(f"PNR {request.pnr} is not in our records, so it can't be split here.")
    check_split(ours, request.passengers)
    if ours["status"] in CLOSED_STATUSES:
        raise ValueError(f"This booking is {ours['status'].lower()}, so there is nothing to split.")
    if ours["reissue_pending"]:
        raise ValueError("A reissue on this booking is not finished. Finish it first, then split.")
    if ours["issued_tickets"] and not all(p["ticketed"] for p in ours["passengers"]):
        raise ValueError("Some passengers have a live ticket and others don't, so this booking can't be split here.")
    if (snapshot or {}).get("pay_later_unpaid"):
        raise ValueError("This booking was issued on pay later and is not paid yet. Collect the payment first, then split.")
    if request.new_pnr and records.pnr_in_use(request.new_pnr):
        raise ValueError(f"PNR {request.new_pnr} is already another booking in our records. Check the new PNR.")


def _public_passenger(p: Dict[str, Any]) -> Dict[str, Any]:
    return {"number": p["number"], "type": p["type"], "first_name": p.get("first_name"), "last_name": p.get("last_name")}


# ── Ticketing deadline / hold expiry ─────────────────────────────────────────

def _utc_offset(svc: Any) -> datetime.timedelta:
    """Local time of the agency (airline deadlines are written in it). settings.utc_offset_minutes, BD → +06:00."""
    settings = getattr(svc.config, "settings", None) or {}
    if settings.get("utc_offset_minutes") is not None:
        return datetime.timedelta(minutes=int(settings["utc_offset_minutes"]))
    return datetime.timedelta(hours=6) if str(svc.config.country_code or "BD").upper() == "BD" else datetime.timedelta(0)


def _deadline_info(svc: Any, view: Dict[str, Any], booked: Optional[datetime.datetime]) -> Dict[str, Any]:
    offset = _utc_offset(svc)
    now = datetime.datetime.utcnow() + offset
    sources = [{**d, "deadline": in_local_time(d, offset)} for d in find_deadlines(view["raw"])]
    sources.sort(key=lambda d: d["deadline"])
    airline = sources[0]["deadline"] if sources else None

    hold_minutes = parse_duration_minutes((svc.config.raw_config or {}).get("hold_time_limit"))
    hold = to_utc(booked) + offset + datetime.timedelta(minutes=hold_minutes) if booked and hold_minutes else None

    effective = min((d for d in (airline, hold) if d), default=None)
    return {
        "now": now, "airline_deadline": airline, "hold_deadline": hold, "deadline": effective,
        "sources": sources, "utc_offset_minutes": int(offset.total_seconds() // 60),
    }


def _iso(dt: Optional[datetime.datetime]) -> Optional[str]:
    return dt.isoformat(timespec="minutes") if dt else None


def ticketing_deadline(request: TicketingDeadlineRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc, view = _load(request, query_supplier, caller)
    info = _deadline_info(svc, view, records.booked_at(request.pnr))
    stored = records.record_deadline(request.pnr, info["airline_deadline"])
    ticketed = bool(view["issued_tickets"])
    deadline = info["deadline"]
    minutes_left = int((deadline - info["now"]).total_seconds() // 60) if deadline else None

    body = _base(view, svc, "Ticketed" if ticketed else ("No ticketing deadline found" if not deadline else "Ticketing deadline"))
    body.update({
        "ticketed": ticketed,
        "issued_tickets": view["issued_tickets"],
        "deadline": _iso(deadline),
        "deadline_source": None if not deadline else ("hold_limit" if deadline == info["hold_deadline"] and deadline != info["airline_deadline"] else "airline"),
        "expired": bool(deadline and not ticketed and minutes_left is not None and minutes_left <= 0),
        "minutes_left": None if ticketed else minutes_left,
        "airline_deadline": _iso(info["airline_deadline"]),
        "hold_deadline": _iso(info["hold_deadline"]),
        "previously_stored": _iso(stored),
        "time_reference": f"agency local time (UTC{'+' if info['utc_offset_minutes'] >= 0 else '-'}"
                          f"{abs(info['utc_offset_minutes']) // 60:02d}:{abs(info['utc_offset_minutes']) % 60:02d})",
        "sources": [{**s, "deadline": _iso(s["deadline"])} for s in info["sources"]],
    })
    if not deadline and not ticketed:
        body["warning"] = ("Neither the airline nor the supplier set a deadline and no hold limit is configured "
                           "(supplier hold_time_limit). Ticket as soon as possible — the airline may still cancel.")
    return body


def expire_holds(request: HoldExpireRequest, caller: Caller) -> Dict[str, Any]:
    """
    Cancels unticketed bookings whose deadline has passed (airline deadline or the supplier hold limit),
    so seats are released before the airline cancels them or charges for them. Background system calls
    and engine staff only; meant for a scheduler. Every candidate is re-checked live: a ticketed PNR or a
    deadline that moved is skipped.
    """
    if not can_run_jobs(caller):
        raise PermissionError("Only a system job or staff can expire holds")
    grace = datetime.timedelta(minutes=request.grace_minutes)
    expired, skipped, errors = [], [], []
    candidates = records.hold_candidates(request.pnr, request.limit)

    for c in candidates:
        pnr = c["pnr"]
        if not pnr or not (c["supplier_code"] or c.get("supplier_id")):
            skipped.append({"pnr": pnr, "reason": "no PNR / supplier on the booking record"})
            continue
        try:
            if outcomes.is_open(c["booking_id"]):
                skipped.append({"pnr": pnr, "reason": "the last ticket request is still being checked"})
                continue
            # Safety job: always runs (ignores post_booking_status, PM-R3-4); owner by code, else id
            svc = resolve_booking_supplier(c["supplier_code"], c.get("supplier_id"), system_job=True)
            view = svc.pnr_view(pnr)
            if view["issued_tickets"]:
                skipped.append({"pnr": pnr, "reason": f"ticketed ({', '.join(view['issued_tickets'])})"})
                continue
            info = _deadline_info(svc, view, c["booked_at"])
            if not info["deadline"]:
                skipped.append({"pnr": pnr, "reason": "no deadline known"})
                continue
            if info["deadline"] > info["now"] + grace:
                skipped.append({"pnr": pnr, "reason": "not due", "deadline": _iso(info["deadline"])})
                continue

            item = {"pnr": pnr, "deadline": _iso(info["deadline"]),
                    "source": "hold_limit" if info["deadline"] == info["hold_deadline"] else "airline"}
            if request.dry_run:
                expired.append({**item, "cancelled": False})
                continue
            res = format_cancel_response(svc.integration_provider, svc.cancel_itinerary(CancelItineraryRequest(pnr=pnr)))
            if not (isinstance(res, dict) and res.get("status") == "success"):
                errors.append({**item, "error": f"supplier did not confirm the cancellation: {res}"})
                continue
            records.record_hold_expired(pnr, info["deadline"], f"Hold expired ({item['source']} deadline {item['deadline']})")
            money_hooks.safely("Release booking hold", money.release_holds, c["booking_id"], "expiry",
                               "Booking hold expired", Context(channel="job:expire_holds"))
            expired.append({**item, "cancelled": True})
        except Exception as exc:
            write_log(f"[HoldExpire] {pnr}: {exc}", source="flight.changes.expire_holds", type="error")
            errors.append({"pnr": pnr, "error": str(exc)[:300]})

    return {
        "status": "success", "dry_run": request.dry_run, "checked": len(candidates),
        "expired": expired, "skipped": skipped, "errors": errors,
    }
