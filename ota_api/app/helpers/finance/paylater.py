"""
Pay later: issue now, pay the rest by a deadline (OTA Finance Blueprint, section 20). We pay the airline
in full, so the unpaid part is our money at risk until the agency pays. Safe only because the deadline
is a point where we can still cancel and recover it:

  void mode    deadline = end of the issue day − void buffer hours; unpaid → the tickets are voided
  refund mode  refundable fares; deadline = departure − N days; unpaid → the tickets are refunded and
               the refund settles the receivable first

Rules come from the agency tier's fin_credit_tiers row (default row when the tier has none): enabled
modes, minimum days before departure (immediate tickets must be paid in full), minimum upfront,
pay-later limit, exposure cap, and the default rule that switches pay later off.

The agency gets its e-ticket; the automatic cancel at the deadline is the protection, so the deadline job
runs it first and escalates every failure.
"""

import datetime
from typing import Any, Callable, Dict, List, Optional

from app.helpers.common import write_log
from app.helpers.finance import journal
from app.helpers.finance.journal import AGENCY_WALLETS, Context, Entry, Line
from app.helpers.finance.money import D, ZERO, q4, split
from app.helpers.finance.store import Store, agency_name, finance_transaction, in_transaction
from app.helpers.finance.wallets import TX_PAYMENT, InsufficientFundsError, WalletError, for_agency, move

PAY_LATER_RECEIVABLE = "1210"
VOID, REFUND = "void", "refund"
_SOURCE = "finance.paylater"
BOOKING_MODEL = "App\\Modules\\Flight\\Models\\AtBooking"


def tier_rules(store: Store, agency_id: int) -> Optional[Dict[str, Any]]:
    """The agency's credit tier rules (its agency tier's row, else the default row)."""
    agency = store.row("SELECT agency_tier_id FROM agencies WHERE id = :id", id=agency_id) or {}
    if agency.get("agency_tier_id"):
        row = store.row("SELECT * FROM fin_credit_tiers WHERE agency_tier_id = :t", t=agency["agency_tier_id"])
        if row:
            return row
    return store.row("SELECT * FROM fin_credit_tiers WHERE agency_tier_id IS NULL ORDER BY id LIMIT 1")


def _refuse(message: str, code: str) -> None:
    raise WalletError(message, code=code, http_status=422)


def plan(store: Store, booking_id: int, agency_id: int, price_bdt: Any, upfront: Any = None,
         mode: Optional[str] = None) -> Dict[str, Any]:
    """Checks the pay-later rules for this booking and returns {mode, upfront, deadline_at, departure_at}."""
    now = store.now()
    price = q4(price_bdt)
    agency = store.row("SELECT id, parent_agency_id FROM agencies WHERE id = :id", id=agency_id)
    if not agency:
        _refuse(f"Agency {agency_id} does not exist", "no_agency")
    if agency.get("parent_agency_id"):
        _refuse("Pay later is available to main agencies only.", "pay_later_not_allowed")
    rules = tier_rules(store, agency_id)
    if not rules or not rules["pay_later_enabled"]:
        _refuse("Pay later is not enabled for this agency's tier. Pay the ticket in full.", "pay_later_not_allowed")

    departure = store.scalar("SELECT MIN(departure_datetime) FROM at_booking_segments WHERE booking_id = :b", b=booking_id)
    if departure is None:
        _refuse("The booking has no flight dates, so pay later can't be offered.", "pay_later_no_departure")
    if isinstance(departure, str):
        departure = datetime.datetime.fromisoformat(departure)
    if departure - now < datetime.timedelta(days=int(rules["pay_later_min_days_before_departure"])):
        _refuse(f"Departure is less than {rules['pay_later_min_days_before_departure']} days away: this ticket must be "
                "paid in full.", "pay_later_too_close")

    since = now - datetime.timedelta(days=30)
    defaults = int(store.scalar("SELECT COUNT(*) FROM fin_pay_later WHERE agency_id = :a AND status IN ('voided', 'refunded') "
                                "AND updated_at >= :since", a=agency_id, since=since) or 0)
    if defaults >= int(rules["pay_later_max_defaults"]):
        _refuse(f"Pay later is off for this agency: {defaults} unpaid tickets were cancelled in the last 30 days.",
                "pay_later_blocked")

    chosen = mode or (VOID if rules["pay_later_void_mode"] else REFUND)
    enabled = {VOID: rules["pay_later_void_mode"], REFUND: rules["pay_later_refund_mode"]}
    if not enabled.get(chosen):
        _refuse(f"Pay later in {chosen} mode is not enabled for this agency's tier.", "pay_later_not_allowed")

    if chosen == VOID:
        void_close = now.replace(hour=23, minute=59, second=0, microsecond=0)
        deadline = void_close - datetime.timedelta(hours=int(rules["pay_later_void_buffer_hours"]))
        floor_percent = D(rules["pay_later_min_upfront_percent"])
    else:
        deadline = departure - datetime.timedelta(days=int(rules["pay_later_refund_deadline_days"]))
        floor_percent = D(rules["pay_later_refund_upfront_percent"])
    if deadline <= now + datetime.timedelta(minutes=30):
        _refuse("It is too late to pay later on this ticket (the payment deadline would already have passed). "
                "Pay it in full.", "pay_later_too_late")

    min_upfront = q4(price * floor_percent / 100 * (1 + D(rules["pay_later_upfront_buffer_percent"]) / 100))
    paid_now = q4(upfront) if upfront is not None else min_upfront
    if paid_now < min_upfront:
        _refuse(f"Pay at least {min_upfront} BDT now for this ticket.", "pay_later_upfront_low")
    paid_now = min(paid_now, price)
    unpaid = q4(price - paid_now)

    open_unpaid = q4(store.scalar("SELECT COALESCE(SUM(outstanding), 0) FROM fin_pay_later WHERE agency_id = :a "
                                  "AND status IN ('open', 'escalated')", a=agency_id) or 0)
    limit = D(rules["pay_later_limit"])
    if limit > 0 and open_unpaid + unpaid > limit:
        _refuse(f"Pay-later limit reached: {open_unpaid} of {limit} BDT already unpaid; this ticket would add {unpaid}.",
                "pay_later_limit")
    cap = D(rules["exposure_cap"])
    if cap > 0:
        wallet = for_agency(store, agency_id)
        loans = q4(store.scalar("SELECT COALESCE(SUM(outstanding), 0) FROM fin_limit_requests WHERE agency_id = :a "
                                "AND type = 'loan' AND status = 'active'", a=agency_id) or 0)
        exposure = (wallet.credit_limit if wallet else ZERO) + loans + open_unpaid + unpaid
        if exposure > cap:
            _refuse(f"This would take the agency's total credit exposure to {exposure} BDT, above its cap of {cap}.",
                    "exposure_cap")
    return {"mode": chosen, "upfront": paid_now, "deadline_at": deadline, "departure_at": departure}


def plan_for(booking_id: int, agency_id: int, amount: Any, currency: str, upfront: Any = None,
             mode: Optional[str] = None) -> Dict[str, Any]:
    """plan() for a price in any currency (converted to BDT, the wallets' currency)."""
    from app.helpers.finance.pricing import rate
    with finance_transaction() as s:
        price_bdt = q4(D(amount) * rate(s, currency, "BDT"))
        return plan(s, booking_id, agency_id, price_bdt, upfront, mode)


def collect(booking_id: int, ctx: Context, store: Optional[Store] = None) -> Dict[str, Any]:
    """The agency pays what is still unpaid: Dr 2100 agency wallet / Cr 1210 pay-later receivable."""
    def run(s: Store) -> Dict[str, Any]:
        row = s.row("SELECT id, agency_id, outstanding, status FROM fin_pay_later WHERE booking_id = :b" + s.lock(),
                    b=booking_id)
        if not row:
            raise WalletError(f"Booking {booking_id} has no pay-later balance.", code="no_pay_later", http_status=404)
        if row["status"] not in ("open", "escalated") or q4(row["outstanding"]) <= 0:
            return {"status": "already_paid"}
        outstanding = q4(row["outstanding"])
        pnr = s.scalar("SELECT pnr_code FROM at_bookings WHERE id = :b", b=booking_id)
        wallet = for_agency(s, int(row["agency_id"]))
        if wallet is None:
            raise WalletError("The agency has no wallet.", code="no_wallet")
        # What each ticket still owes, with its passenger (so the lines group with the issue lines they settle)
        per_ticket = s.rows(
            "SELECT l.ticket_id, MAX(l.passenger_id) AS passenger_id, "
            "       COALESCE(SUM(l.debit), 0) - COALESCE(SUM(l.credit), 0) AS net FROM fin_journal_lines l "
            "JOIN fin_accounts a ON a.id = l.account_id WHERE l.booking_id = :b AND a.code = :r GROUP BY l.ticket_id",
            b=booking_id, r=PAY_LATER_RECEIVABLE)
        per_ticket = [r for r in per_ticket if q4(r["net"]) > 0]
        tx_id = move(s, wallet.id, -outstanding, TX_PAYMENT, f"Pay-later payment — {pnr}",
                     agency_name(s, int(row["agency_id"])), ref_type=BOOKING_MODEL, ref_id=booking_id,
                     meta={"booking_id": booking_id, "pay_later": True})
        lines: List[Line] = []
        for r, part in zip(per_ticket or [{"ticket_id": None, "passenger_id": None}],
                           split(outstanding, [r["net"] for r in per_ticket] or [1])):
            ticket = dict(ticket_id=r["ticket_id"], passenger_id=r["passenger_id"], component="fare", memo="Pay-later payment")
            lines.append(Line(AGENCY_WALLETS, debit=part, agency_id=row["agency_id"], wallet_id=wallet.id, **ticket))
            lines.append(Line(PAY_LATER_RECEIVABLE, credit=part, agency_id=row["agency_id"], **ticket))
        posted = journal.post(s, Entry(event_type="pay_later_payment", idempotency_key=f"pay_later_payment:{booking_id}",
                                       lines=lines, booking_id=booking_id, description=f"Pay-later payment — {pnr}",
                                       source_type=BOOKING_MODEL, source_id=booking_id,
                                       context=ctx, document=journal.Document("receipt", row["agency_id"], outstanding,
                                                                              booking_id=booking_id)))
        s.update("fin_pay_later", row["id"], {"outstanding": "0", "status": "paid", "last_error": None, "updated_at": s.now()})
        return {"status": "paid", "amount": str(outstanding), "entry_no": posted.entry_no, "receipt": posted.doc_no,
                "transaction_id": tx_id}
    return in_transaction(store, run, ctx)


def run_deadlines(cancel: Callable[[Dict[str, Any]], Dict[str, Any]], limit: int = 50) -> Dict[str, int]:
    """
    For every unpaid ticket past its deadline: collect from the wallet if the money is there, otherwise
    cancel it through the supplier (`cancel` voids or refunds — supplied by the flight operations).
    Failures are marked escalated (retried on the next run) and logged as critical.
    """
    stats = {"collected": 0, "cancelled": 0, "escalated": 0}
    with finance_transaction() as s:
        due = s.rows("SELECT p.id, p.booking_id, p.agency_id, p.mode, p.outstanding, p.deadline_at, b.pnr_code "
                     "FROM fin_pay_later p JOIN at_bookings b ON b.id = p.booking_id "
                     "WHERE p.status IN ('open', 'escalated') AND p.deadline_at <= :now ORDER BY p.deadline_at LIMIT :lim",
                     now=s.now(), lim=limit)
    ctx = Context(channel="job:pay_later_deadlines")
    for row in due:
        try:
            collect(int(row["booking_id"]), ctx)
            stats["collected"] += 1
            continue
        except InsufficientFundsError:
            pass
        except Exception as exc:
            write_log(f"Pay-later collect failed for {row['pnr_code']}: {exc}", source=_SOURCE, type="error")
        try:
            cancel(row)
            stats["cancelled"] += 1
        except Exception as exc:
            stats["escalated"] += 1
            with finance_transaction() as s:
                s.update("fin_pay_later", int(row["id"]), {"status": "escalated", "last_error": str(exc)[:2000],
                                                           "updated_at": s.now()})
            write_log(f"UNPAID TICKET NOT CANCELLED — PNR {row['pnr_code']} ({row['mode']} mode, {row['outstanding']} BDT "
                      f"unpaid, deadline {row['deadline_at']}): {exc}. Cancel it at the ticketing desk now.",
                      source=_SOURCE, type="critical")
    return stats
