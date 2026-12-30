"""
app/helpers/flight/outcomes.py

Unknown outcomes of ticket issue / reissue / void / refund, and the job that settles them.

When the supplier times out (or a commit went through but its tickets can't be read back) we don't
know whether tickets exist. operations.py then keeps every wallet hold, keeps the quote locked and
records the case here (`at_flight_pending_outcomes`, created by the back office migration). The
resolver job (`POST /flights/jobs/resolve-unknown`, run by the back office scheduler through
`flight:job resolve-unknown`) asks the supplier and then either:

  ticketed  new tickets are on the PNR → record them (log_ticket / log_reissue) and charge through
            the usual finance hooks (capture; a failed posting is queued as always), residuals too
  released  no new tickets and nothing changed → release the hold (and the quote lock); a void or refund: the ticket is still live
  voided    void only: the supplier shows the ticket as no longer live → record it, credit the wallet, release the seats
  refunded  refund only: no ticket of the request is live any more → credit the wallet, record it, release the seats
  partial   reissue only (Sabre): the itinerary changed but the ticket was not reissued → the stored
            reissue record (PQR) is read from the PNR and kept on the quote (hold_placed, no longer
            flagged unknown), ticket marked REISSUE_PENDING, hold extended, the quote unlocked so
            "Retry reissue" tickets that PQR only (never a second exchange)
  manual    issue only: some passengers got a ticket and others didn't. The issued ones are recorded and charged,
            the price of the others stays on hold until staff ticket them or void the issued ones
  unknown   the supplier couldn't be read → stays unknown, retried next run; after MAX_ATTEMPTS it
            becomes `manual` and is logged as critical
  manual    a person must decide (no PQR on the PNR, the stored quote is gone, or the supplier never
            answered). The wallet hold and the quote lock are kept alive while the row is manual
            (keep_manual_alive, every run) — money is never released or charged by a timer. Staff work
            these rows on Flight → Pending outcomes: "Check again now" (check_one) or "Mark resolved"
            (mark_resolved, with a note; the hold then lapses at its time limit).

"No new ticket" is believed only when the attempt is old enough: SETTLE_MINUTES for Travelport, whose document
(ticket) list can lag behind a commit, SABRE_SETTLE_MINUTES for Sabre. For a reissue "original ticket still live, no new ticket" never
releases the hold on its own. Release needs the reservation's itinerary to be read and
still show the old flights (none of the new ones) AND the attempt to be old enough;
new flights on the reservation without new tickets mean the tickets aren't listed yet → ask again.

The row is the audit trail of what was decided and why (resolution + last_error).
"""

import datetime
import json
from typing import Any, Callable, Dict, List, Optional, Sequence

from app.helpers.common import write_log
from app.helpers.finance.journal import Context
from app.helpers.finance.store import Store, finance_transaction, new_uuid

TABLE = "at_flight_pending_outcomes"
MAX_ATTEMPTS = 12          # every 10 minutes → about two hours of asking before a person must look
SETTLE_MINUTES = 30        # Travelport: the document list must have had this long to show new tickets
SABRE_SETTLE_MINUTES = 10  # Sabre lists tickets at once, but may still be working after a dropped connection
KEEPALIVE_HOURS = 6        # manual rows: holds / quote lock re-extended (to +24 h) at most this often
_SOURCE = "flight.outcomes"

UNKNOWN, TICKETED, RELEASED, PARTIAL, MANUAL = "unknown", "ticketed", "released", "partial", "manual"
VOIDED, REFUNDED = "voided", "refunded"
RESOLVED = "resolved"      # closed by a person (mark_resolved)
OPEN_STATUSES = (UNKNOWN, MANUAL)
LOST_BOOKING = "book"      # worked by a person only (lost_bookings.py)


def _json(data: Any) -> str:
    return json.dumps(data, default=str)


def record_unknown(operation: str, *, pnr: str, booking_id: Optional[int], agency_id: Optional[int],
                   supplier_code: Optional[str], supplier_id: Optional[int], payload: Dict[str, Any],
                   error: Any, quote_id: Optional[str] = None, status: str = UNKNOWN) -> Optional[int]:
    """Writes the case for the resolver. Never raises: the request is already failing with 'unknown'."""
    try:
        with finance_transaction() as s:
            now = s.now()
            return s.insert(TABLE, {
                "uuid": new_uuid(), "operation": operation, "pnr": pnr, "booking_id": booking_id,
                "agency_id": agency_id, "supplier_code": supplier_code, "supplier_id": supplier_id,
                "quote_id": quote_id, "payload": _json(payload), "status": status, "attempts": 0,
                "last_error": str(error)[:2000], "created_at": now, "updated_at": now,
            })
    except Exception as exc:
        write_log(f"UNKNOWN {operation.upper()} OUTCOME NOT RECORDED for PNR {pnr} (booking {booking_id}): {exc}. "
                  f"Holds are kept; check the PNR by hand.", source=_SOURCE, type="critical")
        return None


def _open_rows(limit: int) -> List[Dict[str, Any]]:
    with finance_transaction() as s:
        return s.rows(f"SELECT * FROM {TABLE} WHERE status = :st ORDER BY id LIMIT :lim", st=UNKNOWN, lim=limit)


def is_open(booking_id: int) -> bool:
    """An issue, reissue, void or refund of this booking is not settled yet: which tickets are live is not certain."""
    with finance_transaction() as s:
        return bool(s.rows(f"SELECT id FROM {TABLE} WHERE booking_id = :b AND status IN (:unknown, :manual) LIMIT 1",
                           b=booking_id, unknown=UNKNOWN, manual=MANUAL))


def return_is_open(booking_id: int, ticket_number: str, statuses: Sequence[str] = OPEN_STATUSES,
                   store: Optional[Store] = None) -> bool:
    """A void or refund of this ticket is not settled yet. The other passengers' tickets are free."""
    def find(s: Store) -> bool:
        rows = s.rows(f"SELECT payload, status FROM {TABLE} WHERE booking_id = :b AND operation IN ('void', 'refund')",
                      b=booking_id)
        cases = [json.loads(r["payload"] or "{}") for r in rows if r["status"] in statuses]
        return any(ticket_number in (c.get("ticket_numbers") or [c.get("ticket_number")]) for c in cases)
    if store is not None:
        return find(store)
    with finance_transaction() as s:
        return find(s)


def _close(row: Dict[str, Any], status: str, resolution: Dict[str, Any]) -> None:
    with finance_transaction() as s:
        now = s.now()
        s.update(TABLE, int(row["id"]), {"status": status, "resolution": _json(resolution),
                                         "resolved_at": now, "updated_at": now})


def _to_manual(row: Dict[str, Any], result: Dict[str, Any]) -> None:
    """A person must decide: the row stays open (no resolved_at), the reason is the last error."""
    with finance_transaction() as s:
        s.update(TABLE, int(row["id"]), {"status": MANUAL, "resolution": _json(result),
                                         "last_error": str(result.get("reason") or "")[:2000], "updated_at": s.now()})
    write_log(f"{str(row['operation']).upper()} OUTCOME NEEDS A PERSON — PNR {row['pnr']} (booking {row['booking_id']}): "
              f"{str(result.get('reason') or '').rstrip('.')}. The wallet hold is kept.", source=_SOURCE, type="critical")


def _when(value: Any) -> Optional[datetime.datetime]:
    if isinstance(value, datetime.datetime):
        return value
    try:
        return datetime.datetime.fromisoformat(str(value)[:19]) if value else None
    except ValueError:
        return None


def _age_minutes(row: Dict[str, Any]) -> float:
    """Minutes since the attempt was recorded (created_at is written with the same clock, s.now())."""
    created = _when(row.get("created_at"))
    if created is None:
        return 0.0
    with finance_transaction() as s:
        now = s.now()
    return (now - created).total_seconds() / 60


def _lags(svc: Any) -> bool:
    return getattr(svc, "TICKET_LIST_LAGS", False) is True


def _settle_minutes(svc: Any) -> int:
    return SETTLE_MINUTES if _lags(svc) else SABRE_SETTLE_MINUTES


def _too_early(row: Dict[str, Any], svc: Any) -> bool:
    """"No new ticket" means nothing yet: the supplier may still be issuing it."""
    return _age_minutes(row) < _settle_minutes(svc)


def _int_or_none(value: Any) -> Optional[int]:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _failed_attempt(row: Dict[str, Any], exc: Exception) -> str:
    attempts = int(row.get("attempts") or 0) + 1
    # A manual row checked again by a person stays manual; an unknown one becomes manual after MAX_ATTEMPTS
    status = MANUAL if attempts >= MAX_ATTEMPTS or row.get("status") == MANUAL else UNKNOWN
    with finance_transaction() as s:
        s.update(TABLE, int(row["id"]), {"attempts": attempts, "last_error": str(exc)[:2000],
                                         "status": status, "updated_at": s.now()})
    if status == MANUAL and row.get("status") != MANUAL:
        write_log(f"UNKNOWN {str(row['operation']).upper()} OUTCOME NOT SETTLED — PNR {row['pnr']} (booking "
                  f"{row['booking_id']}) after {attempts} tries: {exc}. Check the PNR at the ticketing desk; the "
                  f"wallet hold is still on.", source=_SOURCE, type="critical")
    return status


def service_of(row: Dict[str, Any]) -> Any:
    from app.helpers.flight.registry import resolve_booking_supplier
    return resolve_booking_supplier(row.get("supplier_code"), row.get("supplier_id"), system_job=True)


# ── Issue ────────────────────────────────────────────────────────────────────

def _holders(svc: Any, pnr: str) -> Dict[str, str]:
    """Ticket number → passenger name. Without names the tickets are matched in passenger order."""
    try:
        return svc.ticket_holders(pnr)
    except Exception as exc:
        write_log(f"Could not read who holds the tickets of PNR {pnr}: {exc}", source=_SOURCE, type="warning")
        return {}


def _resolve_issue(row: Dict[str, Any], p: Dict[str, Any], svc: Any) -> Dict[str, Any]:
    from app.helpers.finance import booking as money
    from app.helpers.finance import hooks as money_hooks
    from app.helpers.flight.logger import log_ticket
    from app.models.flight_schemas import TicketingRequest

    pnr, booking_id = row["pnr"], int(row["booking_id"])
    ctx = Context.from_dict(p.get("ctx"))
    live = [str(t) for t in svc.issued_tickets(pnr)]          # raises → stays unknown
    before = set(p.get("tickets_before") or [])
    new = [t for t in live if t not in before]
    if not new:
        if _too_early(row, svc):
            raise RuntimeError("No new ticket is listed yet, but the supplier may still be issuing it; "
                               f"releasing the money only after {_settle_minutes(svc)} minutes.")
        money.release_issue_holds(booking_id, ctx)
        return {"status": RELEASED, "reason": "The supplier lists no tickets issued by this request.", "live": live}

    # A repeated check is safe: tickets already recorded or charged are skipped
    request = TicketingRequest(**(p.get("request") or {"pnr": pnr}))
    holders = _holders(svc, pnr)
    recorded = log_ticket(request=request, response={"status": "Success", "pnr": pnr, "TicketDetails": [
                              {"TicketNumber": t, "PassengerName": holders.get(t) or ""} for t in new]},
                          supplier_code=row.get("supplier_code"), user_id=ctx.actor_id, fares=p.get("passenger_fares"))
    if not recorded:
        raise RuntimeError(f"Tickets {', '.join(new)} are issued but could not be saved in our records.")
    wallet = money_hooks.issued(booking_id, int(row["agency_id"]), p["amount"], p["currency"], ctx,
                                pay_later=p.get("pay_later"))
    missing = money.passengers_without_ticket(booking_id)
    if missing:
        _hold_the_rest(booking_id, row, p, ctx)
        reason = (f"{missing} passenger(s) have no ticket; {', '.join(new)} issued and charged. Issue the rest at the "
                  f"ticketing desk and check again, or void the issued ticket(s).")
        if _too_early(row, svc):
            raise RuntimeError(reason)      # the others may still be on their way
        return {"status": MANUAL, "reason": reason, "tickets": new}
    return {"status": TICKETED, "tickets": new, "record_saved": recorded, "wallet": wallet}


def _hold_the_rest(booking_id: int, row: Dict[str, Any], p: Dict[str, Any], ctx: Context) -> None:
    """The charge released the whole hold: the price of the missing tickets goes back on hold until the case is settled."""
    from app.helpers.finance import booking as money
    from app.helpers.finance import hooks as money_hooks

    money_hooks.safely("Hold the price of the missing tickets", money.hold_missing_tickets, booking_id, int(row["agency_id"]),
                       p["amount"], p["currency"], ctx, (p.get("pay_later") or {}).get("upfront"))
    money_hooks.safely("Keep issue holds", money.mark_issue_unknown, booking_id)


# ── Reissue ──────────────────────────────────────────────────────────────────

def _resolve_reissue(row: Dict[str, Any], p: Dict[str, Any], svc: Any) -> Dict[str, Any]:
    from app.helpers.finance import booking as money
    from app.helpers.finance import hooks as money_hooks
    from app.helpers.flight import operations, price_guard
    from app.helpers.flight.logger import log_reissue

    pnr, booking_id, quote_id = row["pnr"], int(row["booking_id"]), row.get("quote_id")
    ctx = Context.from_dict(p.get("ctx"))
    original = p["original_ticket_number"]
    live = set(str(t) for t in svc.issued_tickets(pnr))       # raises → stays unknown
    before = set(p.get("tickets_before") or [original])
    new = sorted(live - before)

    if original not in live and new:
        exchanged = sorted(before - live) or [original]
        recorded: Dict[str, Any] = {}
        holders = _holders(svc, pnr)
        saved = log_reissue(pnr, exchanged, [{"TicketNumber": t, "PassengerName": holders.get(t, "")} for t in new],
                            p.get("new_flight_segments") or [],
                            p["amount"], p["currency"], supplier_reference=p.get("pqr_number"),
                            user_id=ctx.actor_id, replaced_segments=p.get("replaced_segments"), out=recorded,
                            breakdown=p.get("breakdown"))
        wallet = money_hooks.reissued(booking_id, p["amount"], p["currency"], exchanged, quote_id, ctx,
                                      operations._fare_difference(p.get("breakdown")))
        residuals = operations.record_residuals(
            booking_id=booking_id, agency_id=row.get("agency_id"), quote_id=quote_id,
            residual=p.get("residual"), pairs=recorded.get("tickets") or [], exchanged=exchanged,
            actor=ctx)
        if quote_id:
            price_guard.save_quote_result(quote_id, pnr, {
                "status": "success", "message": "Ticket exchanged (settled by the resolver job)", "pnr": pnr,
                "exchange": {"amount_due": p["amount"], "currency": p["currency"], "residual": p.get("residual"),
                             "new_ticket_numbers": new, "exchanged_tickets": exchanged,
                             "tickets": recorded.get("tickets") or []},
                "record_saved": saved, "wallet": wallet})
            price_guard.consume_quote(quote_id)
            price_guard.unlock_quote(quote_id)
        return {"status": TICKETED, "tickets": new, "exchanged": exchanged, "record_saved": saved,
                "wallet": wallet, "residuals": residuals}

    if original in live:
        applied = getattr(svc, "flights_on_pnr", lambda *_: None)(pnr, p.get("new_flight_segments") or [])
        lags = _lags(svc)
        if applied is False:
            if _too_early(row, svc) or (lags and new):
                raise RuntimeError("The reservation still shows the old flights, but the supplier may still be working; "
                                   f"releasing only after {_settle_minutes(svc)} minutes with no new ticket.")
            money.release_extra_holds(booking_id, ctx)
            if quote_id:
                price_guard.consume_quote(quote_id)
                price_guard.unlock_quote(quote_id)
            return {"status": RELEASED, "reason": "The original ticket is still live and the itinerary is unchanged.",
                    "signal": "itinerary read: old flights only; original ticket open"
                              + f"; no new ticket after {_settle_minutes(svc)} min"}
        if applied is True:
            if lags:
                # Travelport commits flights and tickets together: new flights mean the tickets exist
                raise RuntimeError("The reservation shows the new flights but their tickets are not listed yet "
                                   "(Travelport's ticket list can lag) — checking again.")
            if _too_early(row, svc):
                raise RuntimeError("The new flights are on the PNR but the new ticket is not listed yet — checking again.")
            return _partial(row, p, svc, ctx, original)
    raise RuntimeError("The supplier's ticket list doesn't settle the outcome yet "
                       f"(original {'live' if original in live else 'not live'}, {len(new)} new ticket(s)).")


def _partial(row: Dict[str, Any], p: Dict[str, Any], svc: Any, ctx: Context, original: str) -> Dict[str, Any]:
    """
    Sabre: the exchange changed the itinerary and stored a reissue record (PQR), but no new ticket exists.
    The retry must ticket that PQR — never run the exchange again — so the PQR goes onto the stored quote
    (with hold_placed: the hold is already there) and the unknown flag is cleared. Without a PQR, or without
    the stored quote, nobody can retry safely: a person finishes it (manual).
    """
    from app.helpers.finance import booking as money
    from app.helpers.flight import price_guard
    from app.helpers.flight.logger import log_ticket_status_change

    pnr, booking_id, quote_id = row["pnr"], int(row["booking_id"]), row.get("quote_id")
    pqr = _int_or_none(p.get("pqr_number"))
    if pqr is None:
        reader = getattr(svc, "stored_reissue_record", None)
        try:
            pqr = _int_or_none(reader(pnr, original)) if callable(reader) else None
        except Exception:
            pqr = None
    reason = None
    if pqr is None:
        reason = ("The new flights are on the PNR but the ticket was not reissued, and no reissue record (PQR) was "
                  "found to finish it. Reissue it at the ticketing desk (or check the PQR), then mark this resolved.")
    elif not quote_id or not price_guard.quote_exists(quote_id):
        reason = (f"The new flights are on the PNR and PQR {pqr} is stored, but the saved quote has expired, so "
                  f"\"Retry reissue\" can't finish it. Reissue PQR {pqr} at the ticketing desk, then mark this resolved.")

    # The money stays held either way (the airline may still collect): extend it so it doesn't lapse first
    money.mark_issue_unknown(booking_id)
    details = {"amount": p.get("amount"), "currency": p.get("currency"), "source": "resolver", "pqr_number": pqr}
    if reason:
        log_ticket_status_change(pnr, [original], "REISSUE_PENDING", "REISSUE_PENDING", user_id=ctx.actor_id,
                                 details={**details, "manual": True, "reason": reason})
        if quote_id:
            price_guard.hold_unknown(quote_id)        # keep it unexecutable while a person handles it
        return {"status": MANUAL, "reason": reason, "pqr_number": pqr}

    price_guard.update_quote(quote_id, {
        "pqr_number": pqr, "hold_placed": True, "outcome_unknown": False,
        "amount": p.get("amount"), "currency": p.get("currency"), "residual": p.get("residual"),
    }, ttl_minutes=price_guard.UNKNOWN_LOCK_MINUTES)
    log_ticket_status_change(pnr, [original], "REISSUE_PENDING", "REISSUE_PENDING", user_id=ctx.actor_id,
                             details={**details, "quote_id": quote_id})
    price_guard.unlock_quote(quote_id)
    return {"status": PARTIAL, "reason": "The itinerary changed but the ticket was not reissued; \"Retry reissue\" "
                                         f"tickets the stored PQR {pqr}.", "pqr_number": pqr}


# ── Void ─────────────────────────────────────────────────────────────────────

def _resolve_void(row: Dict[str, Any], p: Dict[str, Any], svc: Any) -> Dict[str, Any]:
    from app.helpers.flight import operations
    from app.helpers.flight.logger import get_booking_snapshot
    from app.helpers.flight.ticket_rules import ticket_digits

    pnr, number = row["pnr"], p["ticket_number"]
    listed = {ticket_digits(t["ticket_number"]): t["live"] for t in svc.ticket_status(pnr)["tickets"]}   # raises → stays unknown
    live = listed.get(ticket_digits(number))
    if live is not False and _too_early(row, svc):
        raise RuntimeError(f"Ticket {number} is not shown as voided yet, but the supplier may still be working on it.")
    if live is None:
        return {"status": MANUAL, "reason": f"The supplier no longer lists ticket {number}, so the void can't be confirmed. "
                                            f"Check it at the ticketing desk; no money was given back."}
    if live:
        write_log(f"VOID DID NOT HAPPEN — ticket {number} on PNR {pnr} is still live. Void it again before the void time "
                  f"ends, or refund it.", source=_SOURCE, type="critical")
        return {"status": RELEASED, "reason": f"Ticket {number} is still live: the void did not happen. Void it again."}

    ctx = Context.from_dict(p.get("ctx"))
    done = operations.finish_void(svc, get_booking_snapshot(pnr), pnr, [number], bool(p.get("cancel_itinerary")), ctx, ctx.actor_id)
    if not done["record_saved"]:
        raise RuntimeError(f"Ticket {number} is voided but could not be saved in our records.")
    if done.get("warning"):
        write_log(f"PNR {pnr}: {done['warning']}", source=_SOURCE, type="critical")
    return {"status": VOIDED, "tickets": [number], "wallet": done["wallet"], "warning": done.get("warning")}


# ── Refund ───────────────────────────────────────────────────────────────────

def _may_be_refunded(status: Optional[str]) -> bool:
    """
    A used, exchanged or voided ticket is closed too, but nothing came back for it. Travelport gives no word at
    all: there the ticket was live when we sent the refund, so a closed one counts as refunded.
    """
    word = str(status or "").upper()
    return not word or ("REFUND" in word and "VOID" not in word)


def _resolve_refund(row: Dict[str, Any], p: Dict[str, Any], svc: Any) -> Dict[str, Any]:
    from app.helpers.flight import operations
    from app.helpers.flight.logger import get_booking_snapshot
    from app.helpers.flight.ticket_rules import ticket_digits

    pnr, numbers = row["pnr"], p["ticket_numbers"]
    snapshot = get_booking_snapshot(pnr)
    open_ones = [n for n in numbers if str(snapshot["ticket_statuses"].get(n) or "").upper() != "REFUNDED"]
    if not open_ones:
        return {"status": REFUNDED, "tickets": numbers, "reason": "Already recorded as refunded (offline entry)."}

    listed = {ticket_digits(t["ticket_number"]): t for t in svc.ticket_status(pnr)["tickets"]}      # raises → stays unknown
    found = {n: listed.get(ticket_digits(n)) for n in open_ones}
    gone = [n for n, t in found.items() if t and not t["live"]]
    if gone != numbers and _too_early(row, svc):
        raise RuntimeError(f"Tickets {', '.join(open_ones)} are not all shown as refunded yet, but the supplier may still be "
                           f"working on it.")
    if all(t and t["live"] for t in found.values()):
        write_log(f"REFUND DID NOT HAPPEN — ticket(s) {', '.join(open_ones)} on PNR {pnr} are still live. Refund them again.",
                  source=_SOURCE, type="critical")
        return {"status": RELEASED, "reason": f"Ticket(s) {', '.join(open_ones)} still live: the refund did not happen. "
                                              f"Refund again."}
    closed_otherwise = [n for n in gone if not _may_be_refunded(found[n].get("status"))]
    if gone != numbers or closed_otherwise:
        # The airline's amount is for all the tickets together, so a part of them can't be paid by the system
        why = (", ".join(f"{n} shown as {found[n]['status']}" for n in closed_otherwise)
               or f"only {', '.join(gone) or 'none'} shown as refunded")
        return {"status": MANUAL, "reason": f"The refund of {', '.join(numbers)} can't be confirmed: {why}. No money was given "
                                            f"back. Check at the ticketing desk, enter the refund under Offline Tickets, "
                                            f"then check again."}

    ctx = Context.from_dict(p.get("ctx"))
    done = operations.finish_refund(svc, snapshot, pnr, numbers, p, ctx, ctx.actor_id, {"message": "Refund confirmed"})
    if not done["record_saved"]:
        raise RuntimeError(f"Tickets {', '.join(numbers)} are refunded but could not be saved in our records.")
    if done.get("warning"):
        write_log(f"PNR {pnr}: {done['warning']}", source=_SOURCE, type="critical")
    return {"status": REFUNDED, "tickets": numbers, "wallet": done["wallet"], "warning": done.get("warning")}


_RESOLVERS: Dict[str, Callable[[Dict[str, Any], Dict[str, Any], Any], Dict[str, Any]]] = {
    "issue": _resolve_issue,
    "reissue": _resolve_reissue,
    "void": _resolve_void,
    "refund": _resolve_refund,
}


def _settle(row: Dict[str, Any], service_for: Optional[Callable[[Dict[str, Any]], Any]] = None) -> Dict[str, Any]:
    """Asks the supplier about one open row and records the decision. Raises when it can't be settled yet."""
    payload = json.loads(row.get("payload") or "{}")
    resolver = _RESOLVERS[str(row["operation"])]
    result = resolver(row, payload, (service_for or service_of)(row))
    if result["status"] == MANUAL:
        _to_manual(row, result)
    else:
        _close(row, result["status"], result)
        write_log(f"Unknown {row['operation']} outcome for PNR {row['pnr']} settled: {result['status']}",
                  source=_SOURCE, type="info")
    return result


def resolve_pending(limit: int = 25, service_for: Optional[Callable[[Dict[str, Any]], Any]] = None) -> Dict[str, int]:
    """Asks the supplier about every open unknown outcome and settles it (see the module docstring)."""
    stats = {TICKETED: 0, RELEASED: 0, PARTIAL: 0, VOIDED: 0, REFUNDED: 0, UNKNOWN: 0, MANUAL: 0}
    for row in _open_rows(limit):
        try:
            stats[_settle(row, service_for)["status"]] += 1
        except Exception as exc:
            stats[_failed_attempt(row, exc)] += 1
            write_log(f"Unknown {row['operation']} outcome for PNR {row['pnr']} still open: {exc}",
                      source=_SOURCE, type="warning")
    stats["kept_alive"] = keep_manual_alive()
    return stats


def keep_manual_alive(limit: int = 200) -> int:
    """
    Manual rows keep their wallet hold and their quote lock until a person closes them: both are re-extended
    (to +24 h) when the row was last touched KEEPALIVE_HOURS ago. A hold never lapses (releasing money for a
    reissue the airline may have done) just because nobody looked yet.
    """
    from app.helpers.finance import booking as money
    from app.helpers.flight import price_guard

    with finance_transaction() as s:
        cutoff = s.now() - datetime.timedelta(hours=KEEPALIVE_HOURS)
        rows = s.rows(f"SELECT * FROM {TABLE} WHERE status = :st AND updated_at < :cut ORDER BY id LIMIT :lim",
                      st=MANUAL, cut=cutoff, lim=limit)
    kept = 0
    for row in rows:
        try:
            if row.get("booking_id"):
                money.mark_issue_unknown(int(row["booking_id"]))
            elif row["operation"] == LOST_BOOKING:
                money.keep_reservation(json.loads(row["payload"] or "{}").get("reservation"))
            if row.get("quote_id"):
                price_guard.hold_unknown(row["quote_id"])
            with finance_transaction() as s:
                s.update(TABLE, int(row["id"]), {"updated_at": s.now()})
            kept += 1
        except Exception as exc:
            write_log(f"Could not extend the hold of manual outcome {row['id']} (PNR {row['pnr']}): {exc}",
                      source=_SOURCE, type="error")
    return kept


def get_row(outcome_id: int) -> Dict[str, Any]:
    with finance_transaction() as s:
        row = s.row(f"SELECT * FROM {TABLE} WHERE id = :id", id=int(outcome_id))
    if not row:
        raise ValueError(f"Pending outcome {outcome_id} not found")
    return row


def _refuse_lost_booking(row: Dict[str, Any]) -> None:
    if row["operation"] == LOST_BOOKING:
        raise ValueError("The airline can't be asked about a booking without its PNR. Enter the PNR you found, or say "
                         "that there is no booking.")


def check_one(outcome_id: int, service_for: Optional[Callable[[Dict[str, Any]], Any]] = None) -> Dict[str, Any]:
    """"Check again now" for one open row (unknown or manual): same resolver as the job."""
    row = get_row(outcome_id)
    if row["status"] not in OPEN_STATUSES:
        raise ValueError(f"This outcome is already {row['status']}; nothing to check.")
    _refuse_lost_booking(row)
    try:
        result = _settle(row, service_for)
        return {"id": int(row["id"]), "status": result["status"], "result": result}
    except Exception as exc:
        status = _failed_attempt(row, exc)
        return {"id": int(row["id"]), "status": status, "error": str(exc)}


def mark_resolved(outcome_id: int, note: str, actor_id: Any = None,
                  service_for: Optional[Callable[[Dict[str, Any]], Any]] = None) -> Dict[str, Any]:
    """
    A person settled the case outside the system (e.g. reissued the PQR at the ticketing desk) and says so.

    The supplier is always asked first (same resolver as "Check again now"). If the airline now shows the
    outcome (new tickets, or the attempt clearly never happened), the system records it — tickets, charge,
    residual or hold release — and the row closes with that status, so desk work is never left uncharged.
    Only when the supplier still can't settle it (manual) is the row closed as `resolved` with the note;
    no money moves then. If the supplier can't be reached, nothing is closed and the person tries again.
    """
    note = str(note or "").strip()
    if not note:
        raise ValueError("A note is required to mark an outcome resolved.")
    row = get_row(outcome_id)
    if row["status"] not in OPEN_STATUSES:
        raise ValueError(f"This outcome is already {row['status']}.")
    _refuse_lost_booking(row)
    try:
        checked = _settle(row, service_for)
    except Exception as exc:
        _failed_attempt(row, exc)
        raise ValueError("Couldn't check this booking with the supplier before closing it, so it was left open. "
                         f"Try again in a moment. ({exc})") from exc
    if checked["status"] != MANUAL:
        write_log(f"Pending {row['operation']} outcome {row['id']} (PNR {row['pnr']}): resolve by {actor_id} found "
                  f"supplier outcome '{checked['status']}' and recorded it. Note: {note}", source=_SOURCE, type="info")
        return {"id": int(row["id"]), "status": checked["status"], "recorded_by_system": True, "result": checked}
    row = get_row(outcome_id)
    resolution = {"status": RESOLVED, "note": note[:2000], "by": actor_id, "previous_status": row["status"],
                  "previous": json.loads(row["resolution"]) if row.get("resolution") else None}
    _close(row, RESOLVED, resolution)
    write_log(f"Pending {row['operation']} outcome {row['id']} (PNR {row['pnr']}) marked resolved by {actor_id}: {note}",
              source=_SOURCE, type="warning")
    return {"id": int(row["id"]), "status": RESOLVED}
