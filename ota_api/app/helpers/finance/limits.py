"""
Limit requests (OTA Finance Blueprint, section 19) — the money side. The back office takes the request,
checks eligibility and runs the approval; on approval it posts here:

  loan_disburse            Dr 1200 agency loans receivable / Cr 2100 agency wallet   (loan note)
                           + loan fee, if the tier has one: Dr 2100 / Cr 4300
  recover_loans (job)      on the due date: Dr 2100 / Cr 1200 for what is still owed — the wallet may go
                           negative (a negative wallet is the agency's debt; new bookings are blocked)
  deposit_clearing_credit  provisional credit for a deposit not yet on the bank statement:
                           Dr 1105 deposits in clearing / Cr 2100   (provisional receipt)
  deposit_cleared          the bank confirmed it: Dr 1100 bank (full amount) / Cr 1105 (provisional)
                           / Cr 2100 (the rest)                     (receipt)
  deposit_bounced          the cheque / transfer failed: Dr 2100 (provisional + bounce fee) / Cr 1105
                           / Cr 4300 bounce fee

The engine writes the money fields of fin_limit_requests (approved amount, outstanding, credited /
active / repaid / cleared / bounced) and a fin_limit_request_events row for each change.
"""

import datetime
from typing import Any, Dict, Optional

from app.helpers.finance import approvals, journal
from app.helpers.finance.bank_accounts import BANK
from app.helpers.finance.journal import AGENCY_WALLETS, Context, Document, Entry, Line, wallet_lines
from app.helpers.finance.money import D, q4, s4
from app.helpers.finance.store import Store, agency_name, finance_transaction, in_transaction
from app.helpers.finance.wallets import TX_FEE, TX_PAYMENT, WalletError, lock, move

CLEARING, LOANS, SERVICE_FEES = "1105", "1200", "4300"
REQUEST_MODEL = "App\\Modules\\Finance\\Models\\FinLimitRequest"


def _request(s: Store, request_id: int) -> Dict[str, Any]:
    row = s.row("SELECT * FROM fin_limit_requests WHERE id = :id" + s.lock(), id=request_id)
    if not row:
        raise WalletError(f"Limit request {request_id} does not exist", code="no_limit_request", http_status=404)
    return row


def _event(s: Store, request: Dict[str, Any], to_status: str, amount: Any, ctx: Context, remark: Optional[str] = None,
           changes: Optional[Dict[str, Any]] = None) -> None:
    s.update("fin_limit_requests", request["id"], {**(changes or {}), "status": to_status, "updated_at": s.now()})
    s.insert("fin_limit_request_events", {"limit_request_id": request["id"], "from_status": request["status"],
                                          "to_status": to_status, "amount": s4(amount) if amount is not None else None,
                                          "actor_id": ctx.actor_id, "remark": remark, "created_at": s.now()})


# ── Loans ────────────────────────────────────────────────────────────────────

def loan_disburse(request_id: int, approval_request_id: Optional[int], amount: Any, tenure_days: Optional[int],
                  fee_percent: Any, ctx: Context, store: Optional[Store] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        key = f"loan_disburse:{request_id}"
        done = journal.find(s, key)
        if done:
            return {"status": "already_posted", "entry_no": done.entry_no, "doc_no": done.doc_no}
        approvals.require(s, approval_request_id, "loan_request", target=(REQUEST_MODEL, request_id))
        req = _request(s, request_id)
        if req["type"] != "loan" or req["status"] not in ("submitted",):
            raise WalletError(f"Limit request {req['number']} is not a loan waiting to be credited.", code="not_pending",
                              http_status=409)
        amt = q4(amount if amount is not None else req["requested_amount"])
        if amt <= 0 or amt > q4(req["requested_amount"]):
            raise WalletError("The approved amount must be positive and not more than requested.", code="bad_amount")
        tenure = int(tenure_days or req["tenure_days"] or 0)
        if tenure <= 0:
            raise WalletError("A loan needs a tenure in days.", code="bad_tenure")
        agency_id, name = int(req["agency_id"]), agency_name(s, int(req["agency_id"]))
        w = lock(s, int(req["wallet_id"]))
        memo = f"Loan {req['number']} ({tenure} days)"
        move(s, w.id, amt, "Loan", memo, name, ref_type=REQUEST_MODEL, ref_id=req["id"], meta={"limit_request": req["number"]})
        posted = journal.post(s, Entry(event_type="loan_disburse", idempotency_key=key,
                                       lines=wallet_lines(agency_id, w.id, amt, LOANS, memo, "loan"),
                                       description=f"{memo} — {name}", source_type=REQUEST_MODEL, source_id=req["id"],
                                       context=ctx, document=Document("loan_note", agency_id, amt)))
        fee = q4(amt * D(fee_percent or 0) / 100)
        if fee > 0:
            move(s, w.id, -fee, TX_FEE, f"Loan fee — {req['number']}", name, ref_type=REQUEST_MODEL, ref_id=req["id"],
                 allow_overdraft=True)
            journal.post(s, Entry(event_type="loan_fee", idempotency_key=f"{key}:fee", description=f"Loan fee — {name}",
                                  lines=[Line(AGENCY_WALLETS, debit=fee, agency_id=agency_id, wallet_id=w.id, component="loan_fee"),
                                         Line(SERVICE_FEES, credit=fee, component="loan_fee")],
                                  source_type=REQUEST_MODEL, source_id=req["id"], context=ctx))
        due = s.now().date() + datetime.timedelta(days=tenure)
        _event(s, req, "active", amt, ctx, f"Credited {amt} BDT, due {due}",
               {"approved_amount": s4(amt), "outstanding": s4(amt), "fee_amount": s4(fee), "tenure_days": tenure,
                "due_date": due, "journal_entry_id": posted.entry_id, "approval_request_id": approval_request_id})
        return {"status": "active", "entry_no": posted.entry_no, "doc_no": posted.doc_no, "due_date": str(due),
                "fee": str(fee)}
    return in_transaction(store, run, ctx)


def recover_loans(today: Optional[datetime.date] = None) -> Dict[str, int]:
    """Recovers every active loan due today or earlier from the wallet (it may go negative)."""
    stats = {"recovered": 0, "negative_wallets": 0}
    with finance_transaction() as s:
        due = s.rows("SELECT id FROM fin_limit_requests WHERE type = 'loan' AND status = 'active' AND due_date <= :d",
                     d=today or s.now().date())
    ctx = Context(channel="job:recover_loans")
    for row in due:
        with finance_transaction() as s:
            req = _request(s, int(row["id"]))
            owed = q4(req["outstanding"])
            if req["status"] != "active" or owed <= 0:
                continue
            agency_id, name = int(req["agency_id"]), agency_name(s, int(req["agency_id"]))
            w = lock(s, int(req["wallet_id"]))
            memo = f"Loan {req['number']} recovered on its due date"
            move(s, w.id, -owed, TX_PAYMENT, memo, name, ref_type=REQUEST_MODEL, ref_id=req["id"], allow_overdraft=True)
            journal.post(s, Entry(event_type="loan_recovery", idempotency_key=f"loan_recovery:{req['id']}",
                                  lines=[Line(AGENCY_WALLETS, debit=owed, agency_id=agency_id, wallet_id=w.id, component="loan", memo=memo),
                                         Line(LOANS, credit=owed, agency_id=agency_id, component="loan", memo=memo)],
                                  description=f"{memo} — {name}", source_type=REQUEST_MODEL, source_id=req["id"], context=ctx))
            _event(s, req, "repaid", owed, ctx, memo, {"outstanding": "0"})
            stats["recovered"] += 1
            if lock(s, w.id).balance < 0:
                stats["negative_wallets"] += 1
    return stats


# ── Deposits in clearing ─────────────────────────────────────────────────────

def deposit_clearing_credit(request_id: int, approval_request_id: Optional[int], amount: Any, ctx: Context,
                            store: Optional[Store] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        key = f"deposit_clearing:{request_id}"
        done = journal.find(s, key)
        if done:
            return {"status": "already_posted", "entry_no": done.entry_no, "doc_no": done.doc_no}
        approvals.require(s, approval_request_id, "deposit_clearing_request", target=(REQUEST_MODEL, request_id))
        req = _request(s, request_id)
        if req["type"] != "deposit_in_clearing" or req["status"] != "submitted":
            raise WalletError(f"Limit request {req['number']} is not a deposit waiting for provisional credit.",
                              code="not_pending", http_status=409)
        amt = q4(amount)
        if amt <= 0 or amt > q4(req["requested_amount"]):
            raise WalletError("The provisional amount must be positive and not more than the deposit.", code="bad_amount")
        agency_id, name = int(req["agency_id"]), agency_name(s, int(req["agency_id"]))
        w = lock(s, int(req["wallet_id"]))
        memo = f"Deposit in clearing {req['number']} ({req['method'] or 'deposit'} {req['reference'] or ''})".strip()
        move(s, w.id, amt, "Deposit", memo, name, ref_type=REQUEST_MODEL, ref_id=req["id"], meta={"provisional": True})
        posted = journal.post(s, Entry(event_type="deposit_clearing", idempotency_key=key,
                                       lines=wallet_lines(agency_id, w.id, amt, CLEARING, memo, "deposit_clearing"),
                                       description=f"{memo} — {name}", source_type=REQUEST_MODEL, source_id=req["id"],
                                       context=ctx, document=Document("receipt", agency_id, amt)))
        _event(s, req, "credited", amt, ctx, "Provisional credit",
               {"approved_amount": s4(amt), "journal_entry_id": posted.entry_id, "approval_request_id": approval_request_id})
        return {"status": "credited", "entry_no": posted.entry_no, "doc_no": posted.doc_no}
    return in_transaction(store, run, ctx)


def deposit_cleared(request_id: int, ctx: Context, bank_account_id: Optional[int] = None,
                    store: Optional[Store] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        key = f"deposit_cleared:{request_id}"
        done = journal.find(s, key)
        if done:
            return {"status": "already_posted", "entry_no": done.entry_no}
        req = _request(s, request_id)
        if req["status"] != "credited":
            raise WalletError(f"{req['number']} is not a provisionally credited deposit.", code="not_credited", http_status=409)
        full, provisional = q4(req["requested_amount"]), q4(req["approved_amount"] or 0)
        rest = q4(full - provisional)
        agency_id, name = int(req["agency_id"]), agency_name(s, int(req["agency_id"]))
        w = lock(s, int(req["wallet_id"]))
        memo = f"Deposit {req['number']} cleared by the bank"
        lines = [Line(BANK, debit=full, agency_id=agency_id, bank_account_id=bank_account_id, component="deposit", memo=memo),
                 Line(CLEARING, credit=provisional, agency_id=agency_id, component="deposit", memo=memo)]
        if rest > 0:
            lines.append(Line(AGENCY_WALLETS, credit=rest, agency_id=agency_id, wallet_id=w.id, component="deposit", memo=memo))
            move(s, w.id, rest, "Deposit", memo, name, ref_type=REQUEST_MODEL, ref_id=req["id"])
        posted = journal.post(s, Entry(event_type="deposit_cleared", idempotency_key=key, lines=lines,
                                       description=f"{memo} — {name}", source_type=REQUEST_MODEL, source_id=req["id"],
                                       context=ctx, document=Document("receipt", agency_id, full)))
        _event(s, req, "cleared", full, ctx, memo)
        return {"status": "cleared", "entry_no": posted.entry_no, "doc_no": posted.doc_no, "credited_now": str(rest)}
    return in_transaction(store, run, ctx)


def deposit_bounced(request_id: int, bounce_fee: Any, ctx: Context, store: Optional[Store] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        key = f"deposit_bounced:{request_id}"
        done = journal.find(s, key)
        if done:
            return {"status": "already_posted", "entry_no": done.entry_no}
        req = _request(s, request_id)
        if req["status"] != "credited":
            raise WalletError(f"{req['number']} is not a provisionally credited deposit.", code="not_credited", http_status=409)
        provisional, fee = q4(req["approved_amount"] or 0), q4(bounce_fee or 0)
        agency_id, name = int(req["agency_id"]), agency_name(s, int(req["agency_id"]))
        w = lock(s, int(req["wallet_id"]))
        memo = f"Deposit {req['number']} bounced"
        lines = [Line(AGENCY_WALLETS, debit=provisional + fee, agency_id=agency_id, wallet_id=w.id, component="deposit", memo=memo),
                 Line(CLEARING, credit=provisional, agency_id=agency_id, component="deposit", memo=memo)]
        if fee > 0:
            lines.append(Line(SERVICE_FEES, credit=fee, component="bounce_fee", memo=memo))
        move(s, w.id, -(provisional + fee), TX_PAYMENT, memo, name, ref_type=REQUEST_MODEL, ref_id=req["id"], allow_overdraft=True)
        posted = journal.post(s, Entry(event_type="deposit_bounced", idempotency_key=key, lines=lines,
                                       description=f"{memo} — {name}", source_type=REQUEST_MODEL, source_id=req["id"],
                                       context=ctx, document=Document("debit_note", agency_id, provisional + fee)))
        _event(s, req, "bounced", provisional + fee, ctx, memo)
        return {"status": "bounced", "entry_no": posted.entry_no, "doc_no": posted.doc_no}
    return in_transaction(store, run, ctx)
