"""
app/helpers/flight/booking_records.py

Our database side of the booking changes (passengers, SSRs, segments, split, deadline, hold expiry).
The supplier is always changed first; these functions then mirror the result and write an audit event.
Each returns True when saved, and never raises — a failed record is logged, the supplier change stands.
"""

import datetime
import uuid
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import and_, exists

from app.helpers.common import get_ota_db_session, write_log
from app.helpers.flight.logger import _find_booking, cancel_flights
from app.models.otadb.AtAuditEvent import AtAuditEvent
from app.models.otadb.AtBooking import AtBooking
from app.models.otadb.AtBookingJourney import AtBookingJourney
from app.models.otadb.AtBookingPassenger import AtBookingPassenger
from app.models.otadb.AtBookingSegment import AtBookingSegment
from app.models.otadb.AtBookingStatusHistory import AtBookingStatusHistory
from app.models.otadb.AtFlightTicket import AtFlightTicket

UNTICKETED_STATUSES = ("CONFIRMED", "PENDING", "HOLD", "BOOKED")


def _audit(db, booking_id: int, event: str, details: Dict[str, Any], user_id: Optional[str],
           old: Optional[str] = None, new: Optional[str] = None) -> None:
    db.add(AtAuditEvent(booking_id=booking_id, event_type=event, old_value=old, new_value=new, details=details,
                        actor_type="USER" if user_id else "SYSTEM", actor_id=str(user_id) if user_id else None))


def _passengers_by_number(db, booking_id: int) -> Dict[int, AtBookingPassenger]:
    rows = db.query(AtBookingPassenger).filter(AtBookingPassenger.booking_id == booking_id,
                                               AtBookingPassenger.deleted_at.is_(None)).order_by(AtBookingPassenger.id).all()
    return {i + 1: p for i, p in enumerate(rows)}


def stored_passengers(pnr: str) -> Dict[int, Dict[str, Any]]:
    """Name, DOB and gender we hold for each passenger position (fills gaps in the supplier view)."""
    db = next(get_ota_db_session())
    try:
        booking = _find_booking(db, pnr)
        if not booking:
            return {}
        return {n: {"first_name": p.first_name, "last_name": p.last_name, "gender": p.gender,
                    "dob": (p.dob or p.date_of_birth).isoformat() if (p.dob or p.date_of_birth) else None}
                for n, p in _passengers_by_number(db, booking.id).items()}
    except Exception as exc:
        write_log(exc, source="flight.booking_records.stored_passengers", type="warning")
        return {}
    finally:
        db.close()


def _run(pnr: str, source: str, fn) -> bool:
    db = next(get_ota_db_session())
    try:
        booking = _find_booking(db, pnr)
        if not booking:
            write_log(f"[{source}] Booking not found for PNR {pnr}", source=f"flight.booking_records.{source}", type="warning")
            return False
        fn(db, booking)
        db.commit()
        return True
    except Exception as exc:
        db.rollback()
        write_log(exc, source=f"flight.booking_records.{source}", type="error")
        return False
    finally:
        db.close()


def record_passenger_updates(pnr: str, changes: List[Any], user_id: Optional[str]) -> bool:
    def apply(db, booking):
        rows = _passengers_by_number(db, booking.id)
        summary = []
        for ch in changes:
            p = rows.get(ch.passenger)
            if not p:
                continue
            if ch.document:
                p.passport_no = ch.document.number
                p.passport_expiry = datetime.date.fromisoformat(ch.document.expiry)
                p.issuing_country = p.passport_issuing_country = ch.document.issue_country
                p.nationality = ch.document.nationality or p.nationality or ch.document.issue_country
            if ch.frequent_flyer:
                p.frequent_flyer_airline, p.frequent_flyer_number = ch.frequent_flyer.airline, ch.frequent_flyer.number
            if ch.email:
                p.email = ch.email
            if ch.phone:
                p.phone = ch.phone
            if ch.name:
                p.first_name, p.last_name = ch.name.first_name, ch.name.last_name
            summary.append({"passenger": ch.passenger, "changed": [k for k in ("document", "frequent_flyer", "email", "phone", "name")
                                                                   if getattr(ch, k)]})
            if ch.passenger == 1 and (ch.email or ch.phone):
                booking.contact_email = ch.email or booking.contact_email
                booking.contact_phone = ch.phone or booking.contact_phone
        # Never store passport numbers in the audit trail
        _audit(db, booking.id, "PASSENGER_UPDATE", {"pnr": pnr, "changes": summary}, user_id)
    return _run(pnr, "PASSENGER_UPDATE", apply)


def record_ssrs(pnr: str, action: str, services: List[Any], user_id: Optional[str]) -> bool:
    def apply(db, booking):
        _audit(db, booking.id, action, {"pnr": pnr, "services": [
            {"passenger": s.passenger, "code": s.code, "text": s.text, "segments": s.segments} for s in services]}, user_id)
    return _run(pnr, action, apply)


def _same_flight(row: AtBookingSegment, seg: Dict[str, Any]) -> bool:
    dep = row.departure_at or row.departure_time
    return (str(row.origin or "").upper() == str(seg.get("origin") or "").upper()
            and str(row.destination or "").upper() == str(seg.get("destination") or "").upper()
            and str(row.flight_number or "").lstrip("0") == str(seg.get("flight_number") or "").lstrip("0")
            and (not seg.get("date") or not dep or dep.date().isoformat() == str(seg["date"])[:10]))


def record_segments_cancelled(pnr: str, cancelled: List[Dict[str, Any]], user_id: Optional[str]) -> bool:
    def apply(db, booking):
        rows = db.query(AtBookingSegment).filter(AtBookingSegment.booking_id == booking.id).all()
        hit = []
        for seg in cancelled:
            for row in rows:
                if row.segment_status != "CANCELLED" and _same_flight(row, seg):
                    row.segment_status, row.status = "CANCELLED", "XX"
                    hit.append(row.id)
                    break
        _audit(db, booking.id, "SEGMENT_CANCEL", {"pnr": pnr, "segments": [
            {k: s.get(k) for k in ("number", "origin", "destination", "carrier", "flight_number", "date")} for s in cancelled],
            "reprice_required": True}, user_id)
        db.add(AtBookingStatusHistory(booking_id=booking.id, old_status=booking.status, new_status=booking.status,
                                      remarks=f"Cancelled segment(s) {', '.join(str(s['number']) for s in cancelled)}; reprice before ticketing"))
    return _run(pnr, "SEGMENT_CANCEL", apply)


def record_split(pnr: str, new_pnr: str, moved: List[int], view: Dict[str, Any], user_id: Optional[str]) -> bool:
    """
    New booking for `new_pnr` holding the moved passengers (and their tickets), with a copy of the
    itinerary. Amounts move pro rata by passenger count — reprice the new PNR for exact fares.
    """
    def apply(db, booking):
        rows = _passengers_by_number(db, booking.id)
        total = len(rows) or len(view["passengers"]) or 1
        share = Decimal(len(moved)) / Decimal(total)
        money = ("base_fare", "tax_amount", "service_fee", "discount_amount", "total_amount", "other_charges", "commission_amount")
        skip = {"id", "uuid", "code", "booking_reference", "pnr", "primary_pnr", "pnr_code", "supplier_booking_id",
                "airline_pnr", "created_at", "updated_at"}
        new = AtBooking(**{a.key: getattr(booking, a.key) for a in AtBooking.__mapper__.column_attrs if a.key not in skip})
        new.uuid, new.code = str(uuid.uuid4()), f"BK-{uuid.uuid4().hex[:10].upper()}"
        new.booking_reference = f"SN{uuid.uuid4().hex[:8].upper()}"
        new.pnr = new.primary_pnr = new.pnr_code = new.supplier_booking_id = new_pnr
        for m in money:
            value = getattr(booking, m, None)
            if value is not None:
                moved_amount = (Decimal(str(value)) * share).quantize(Decimal("0.01"))
                setattr(new, m, moved_amount)
                setattr(booking, m, Decimal(str(value)) - moved_amount)
        new.internal_notes = f"Split from {pnr}; amounts moved pro rata — reprice for exact fares"
        db.add(new)
        db.flush()

        journeys = {}
        for j in db.query(AtBookingJourney).filter(AtBookingJourney.booking_id == booking.id).all():
            nj = AtBookingJourney(booking_id=new.id, journey_sequence=j.journey_sequence, direction=j.direction,
                                  origin=j.origin, destination=j.destination, departure_date=j.departure_date)
            db.add(nj)
            db.flush()
            journeys[j.id] = nj.id
        seg_cols = [a.key for a in AtBookingSegment.__mapper__.column_attrs if a.key not in ("id", "booking_id", "journey_id", "created_at", "updated_at")]
        for s in db.query(AtBookingSegment).filter(AtBookingSegment.booking_id == booking.id).all():
            db.add(AtBookingSegment(booking_id=new.id, journey_id=journeys.get(s.journey_id),
                                    **{k: getattr(s, k) for k in seg_cols}))

        moved_ids = [rows[n].id for n in moved if n in rows]
        for p in (rows[n] for n in moved if n in rows):
            p.booking_id = new.id
            p.is_lead = 1 if p.id == moved_ids[0] else 0
        for t in db.query(AtFlightTicket).filter(AtFlightTicket.passenger_id.in_(moved_ids)).all() if moved_ids else []:
            t.booking_id, t.pnr = new.id, new_pnr

        details = {"pnr": pnr, "new_pnr": new_pnr, "moved_passengers": moved, "new_booking_id": new.id}
        _audit(db, booking.id, "PNR_SPLIT", details, user_id)
        _audit(db, new.id, "PNR_SPLIT", details, user_id)
    return _run(pnr, "PNR_SPLIT", apply)


def booked_at(pnr: str) -> Optional[datetime.datetime]:
    """When the booking was made (UTC), for the supplier hold limit."""
    db = next(get_ota_db_session())
    try:
        booking = _find_booking(db, pnr)
        return (booking.booking_date or booking.created_at) if booking else None
    except Exception as exc:
        write_log(exc, source="flight.booking_records.booked_at", type="warning")
        return None
    finally:
        db.close()


def record_deadline(pnr: str, deadline: Optional[datetime.datetime]) -> Optional[datetime.datetime]:
    """Stores the live deadline on the booking; returns the one previously stored."""
    previous: Dict[str, Any] = {}

    def apply(db, booking):
        previous["value"] = booking.ticketing_time_limit
        if deadline and booking.ticketing_time_limit != deadline:
            booking.ticketing_time_limit = deadline
    _run(pnr, "DEADLINE", apply)
    return previous.get("value")


def hold_candidates(pnr: Optional[str], limit: int) -> List[Dict[str, Any]]:
    """Unticketed bookings (no issued ticket, not cancelled) — oldest first."""
    db = next(get_ota_db_session())
    try:
        q = db.query(AtBooking).filter(AtBooking.status.in_(UNTICKETED_STATUSES), AtBooking.deleted_at.is_(None))
        if pnr:
            q = q.filter((AtBooking.pnr == pnr) | (AtBooking.primary_pnr == pnr))
        out = []
        for b in q.order_by(AtBooking.id).limit(limit * 3).all():
            if db.query(AtFlightTicket).filter(AtFlightTicket.booking_id == b.id, AtFlightTicket.status == "ISSUED").first():
                continue
            out.append({"booking_id": b.id, "pnr": b.primary_pnr or b.pnr, "supplier_code": b.gds_source,
                        "supplier_id": b.supplier_id,
                        "ticketing_time_limit": b.ticketing_time_limit,
                        "booked_at": b.booking_date or b.created_at, "status": b.status})
            if len(out) >= limit:
                break
        return out
    finally:
        db.close()


def awaiting_ticket(booked_since: datetime.datetime) -> List[Dict[str, Any]]:
    """Bookings with a PNR and no issued ticket, booked since then (UTC), newest first."""
    db = next(get_ota_db_session())
    try:
        has_ticket = db.query(AtFlightTicket.id).filter(AtFlightTicket.booking_id == AtBooking.id, AtFlightTicket.status == "ISSUED").exists()
        rows = db.query(AtBooking).filter(AtBooking.status.in_(UNTICKETED_STATUSES), AtBooking.deleted_at.is_(None),
                                          AtBooking.primary_pnr.isnot(None), AtBooking.booking_date >= booked_since, ~has_ticket)
        return [{"booking_id": b.id, "pnr": b.primary_pnr, "supplier_code": b.gds_source, "supplier_id": b.supplier_id,
                 "ticketing_time_limit": b.ticketing_time_limit, "booked_at": b.booking_date, "pcc": b.pcc}
                for b in rows.order_by(AtBooking.id.desc()).limit(500).all()]
    finally:
        db.close()


def recently_ticketed(changed_since: datetime.datetime, changed_before: datetime.datetime) -> List[Dict[str, Any]]:
    """
    Bookings with a ticket issued or changed in this time (local), newest first, with all their tickets.
    Offline entries are left out: we did not issue them through a supplier.
    """
    db = next(get_ota_db_session())
    try:
        tickets = db.query(AtFlightTicket).filter(AtFlightTicket.booking_id == AtBooking.id, AtFlightTicket.deleted_at.is_(None))
        changed = tickets.filter(AtFlightTicket.updated_at >= changed_since).exists()
        just_changed = tickets.filter(AtFlightTicket.updated_at > changed_before).exists()
        rows = db.query(AtBooking).filter(AtBooking.deleted_at.is_(None), AtBooking.primary_pnr.isnot(None),
                                          AtBooking.gds_source.isnot(None), AtBooking.gds_source != "OFFLINE", changed, ~just_changed)
        return [{"booking_id": b.id, "pnr": b.primary_pnr, "supplier_code": b.gds_source, "supplier_id": b.supplier_id, "pcc": b.pcc,
                 "tickets": {t.ticket_number: t.status for t in b.tickets if t.ticket_number and not t.deleted_at}}
                for b in rows.order_by(AtBooking.id.desc()).limit(2000).all()]
    finally:
        db.close()


def ticketed_and_ahead(now: datetime.datetime) -> List[Dict[str, Any]]:
    """
    Bookings with a valid ticket and a flight still ahead (`now` is Dhaka time), the soonest first, with those flights.
    A departure is in its airport's own time, up to 16 hours behind Dhaka, so flights of the last 16 hours count too.
    Left out: offline entries, and bookings with a reissue in progress.
    """
    db = next(get_ota_db_session())
    try:
        rows = db.query(AtBookingSegment, AtBooking).join(AtBooking, AtBooking.id == AtBookingSegment.booking_id).filter(
            AtBookingSegment.departure_at > now - datetime.timedelta(hours=16), AtBooking.deleted_at.is_(None), AtBooking.primary_pnr.isnot(None),
            AtBooking.gds_source.isnot(None), AtBooking.gds_source != "OFFLINE", _with_ticket("ISSUED"), ~_with_ticket("REISSUE_PENDING"),
        ).order_by(AtBookingSegment.departure_at, AtBookingSegment.id).limit(5000).all()
        bookings: Dict[int, Dict[str, Any]] = {}
        for s, b in rows:
            if str(s.segment_status or "").upper() in ("CANCELLED", "EXCHANGED") or str(s.status or "").upper() == "XX":
                continue
            booking = bookings.setdefault(b.id, {"booking_id": b.id, "pnr": b.primary_pnr, "supplier_code": b.gds_source,
                                                 "supplier_id": b.supplier_id, "pcc": b.pcc, "segments": []})
            booking["segments"].append({
                "segment_id": s.id, "origin": s.origin, "destination": s.destination, "carrier": s.marketing_carrier or s.carrier_code,
                "flight_number": str(s.flight_number or "").lstrip("0"), "departure": s.departure_at.replace(second=0),
                "arrival": s.arrival_at.replace(second=0) if s.arrival_at else None, "duration_minutes": s.duration_minutes})
        return list(bookings.values())
    finally:
        db.close()


def _with_ticket(status: str):
    return exists().where(and_(AtFlightTicket.booking_id == AtBooking.id, AtFlightTicket.status == status,
                               AtFlightTicket.deleted_at.is_(None)))


def known_tickets(numbers: List[str]) -> Set[str]:
    """Which of these ticket numbers (13 digits) are in our records, on any booking."""
    db = next(get_ota_db_session())
    try:
        written = [form for n in numbers for form in (n, f"{n[:3]}-{n[3:]}")]       # old records may have a dash
        rows = db.query(AtFlightTicket.ticket_number).filter(AtFlightTicket.ticket_number.in_(written)).all()
        return {number.replace("-", "") for (number,) in rows}
    finally:
        db.close()


def record_hold_expired(pnr: str, deadline: Optional[datetime.datetime], reason: str) -> bool:
    def apply(db, booking):
        old = booking.status
        booking.status = booking.booking_status = "EXPIRED"
        cancel_flights(db, booking.id)
        db.add(AtBookingStatusHistory(booking_id=booking.id, old_status=old, new_status="EXPIRED", remarks=reason))
        _audit(db, booking.id, "HOLD_EXPIRED", {"pnr": pnr, "deadline": deadline.isoformat() if deadline else None, "reason": reason},
               None, old=old, new="EXPIRED")
    return _run(pnr, "HOLD_EXPIRED", apply)
