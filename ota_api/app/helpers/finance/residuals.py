"""
Reissue residuals: when an exchange's new fare is lower than the old one, the difference ("residual") is
not given to the agent. It is frozen until the accounts team decides who gets it (fin_reissue_residuals).

Contract for the reissue flow (operations.py calls this after the airline confirmed the exchange):

    record_residual(store_or_none, *, booking_id, agency_id, quote_id, old_ticket_number, new_ticket_number,
                    amount, currency, refundable, refundable_source="supplier", actor=None)
        -> {id, status, amount_base, journal_entry_id}

  * amount       the residual in `currency` (sign ignored: Sabre's negative amountReturned is fine).
                 Converted to BDT at the Currencies rate; the row keeps amount, currency, rate and amount_base.
  * refundable   True  -> the airline/GDS returns the value: row `held` + journal entry
                          Dr 2200 supplier payable (BSP / credit account) or Dr 1310 refund receivable (prepaid)
                          Cr 2150 reissue residual held
                 False -> the airline keeps it: row `forfeited`, no journal entry (record only)
  * refundable_source  "supplier" (default, also None / ""): the supplier said it — `refundable` decides.
                 "assumed" (or any other value: when unsure, a person decides): `refundable` is ignored; row
                 `awaiting_confirmation`, NO journal entry, until the accounts team confirms (confirm()):
                   returned -> the hold entry above is posted, row `held` (then the normal settlement)
                   kept     -> row `forfeited`, nothing posted
  * idempotent   one row per (quote_id, old_ticket_number); the entry key is
                 reissue_residual:{booking_id}:{quote_id}:{old_ticket_number}. A repeat returns the first result.
  * per ticket   call once per old ticket.
  * transaction  store_or_none=None (recommended after the supplier acted): runs in its own transaction and
                 NEVER raises — on any error the event goes to fin_posting_queue (event `reissue_residual`) and
                 {"status": "queued", ...} is returned. Passing a Store (or a SQLAlchemy session) joins the
                 caller's transaction; an error is then queued too and re-raised so the caller can roll back.
  * agency_id    the booking's agency; the row stores the main agency the platform bills (a sub agent's
                 residual belongs to its main agency's wallet, like every platform posting).

Settlement (back office approval action `residual_settlement`, posted via POST /finance/postings):

    Dr 2150 X   /   Cr 2100 agency wallet Y   /   Cr 4310 residual income X − Y      (zero lines skipped)

with 0 ≤ Y ≤ X, one settlement per residual, a credit note to the agency for Y when Y > 0.

Reversal (back office event `residual_reversal`): a `held` residual the airline later turns out to have kept.
Exact mirror of the hold entry, linked by reversal_of_id, with a reason: Dr 2150 / Cr 2200 (or 1310).
Row -> `forfeited`. Refused once settled, and while a settlement approval is open (pending_approval).

Agent visibility: fin_settings key `show_frozen_residual_to_agent`, parsed strictly like the back office
(FinSetting::flag): '1' / 'true' / 'on' = on, '0' / 'false' / 'off' = off, a missing row or any other value =
the default (on). `agent_wallet_view(store, agency_id)` gives agent-facing channels what to show next to the
wallet. Only held / pending-approval money is frozen (awaiting_confirmation is not); never part of available.
"""

from typing import Any, Dict, Optional

from app.helpers.finance import approvals, journal, queue, suppliers
from app.helpers.finance.journal import AGENCY_WALLETS, Context, Document, Entry, Line
from app.helpers.finance.money import BASE_CURRENCY, D, ZERO, q4, s4
from app.helpers.finance.pricing import agency as agency_row, billing_agency, rate
from app.helpers.finance.store import Store, agency_name, in_transaction
from app.helpers.finance.wallets import TX_REFUND, WalletError, for_agency, move

RESIDUAL_HELD = "2150"
RESIDUAL_INCOME = "4310"

HELD, PENDING, SETTLED, FORFEITED = "held", "pending_approval", "settled", "forfeited"
AWAITING = "awaiting_confirmation"
OPEN = (HELD, PENDING)

SOURCE_SUPPLIER, SOURCE_ASSUMED = "supplier", "assumed"
RETURNED, KEPT = "returned", "kept"

EVENT_HOLD = "reissue_residual_hold"
EVENT_SETTLE = "residual_settlement"
EVENT_REVERSAL = "reissue_residual_reversal"
QUEUE_EVENT = "reissue_residual"

FLAG_ON = ("1", "true", "on")
FLAG_OFF = ("0", "false", "off")

RESIDUAL_MODEL = "App\\Modules\\Finance\\Models\\FinReissueResidual"
SETTING_SHOW_TO_AGENT = "show_frozen_residual_to_agent"


def hold_key(booking_id: int, quote_id: str, ticket: str) -> str:
    return f"reissue_residual:{booking_id}:{quote_id}:{ticket}"


def settle_key(residual_id: int) -> str:
    return f"residual_settlement:{residual_id}"


def reversal_key(residual_id: int) -> str:
    return f"reissue_residual_reversal:{residual_id}"


def source_of(refundable_source: Any) -> str:
    """None / '' / 'supplier' -> supplier; anything else -> assumed (a person confirms)."""
    value = str(refundable_source or SOURCE_SUPPLIER).strip().lower()
    return SOURCE_SUPPLIER if value == SOURCE_SUPPLIER else SOURCE_ASSUMED


def _as_store(store_or_session: Any) -> Optional[Store]:
    if store_or_session is None or isinstance(store_or_session, Store):
        return store_or_session
    return Store(store_or_session)  # a SQLAlchemy session from the caller


def _context(actor: Any) -> Context:
    if isinstance(actor, Context):
        return actor
    a = actor or {}
    user = a.get("actor_id", a.get("user_id"))
    return Context(actor_id=int(user) if user is not None and str(user).isdigit() else None,
                   acting_agency_id=a.get("acting_agency_id", a.get("agency_id")), channel=a.get("channel"),
                   request_id=a.get("request_id"))


def _result(row: Dict[str, Any], entry_no: Optional[str] = None) -> Dict[str, Any]:
    return {"id": int(row["id"]), "status": row["status"], "amount_base": s4(row["amount_base"]),
            "journal_entry_id": int(row["journal_entry_id"]) if row.get("journal_entry_id") else None,
            "entry_no": entry_no}


def _charged_account(s: Store, booking: Dict[str, Any], ticket_number: str) -> Optional[suppliers.SupplierAccount]:
    """The supplier account the old ticket was charged to (platform books), else the booking's account."""
    found = s.scalar(
        "SELECT l.supplier_account_id FROM fin_journal_lines l JOIN fin_journal_entries e ON e.id = l.entry_id "
        "JOIN at_flight_tickets t ON t.id = l.ticket_id "
        "WHERE t.booking_id = :b AND t.ticket_number = :n AND e.ledger = :lg AND l.supplier_account_id IS NOT NULL "
        "ORDER BY l.id LIMIT 1", b=booking["id"], n=ticket_number, lg=journal.LEDGER_PLATFORM)
    return (suppliers.get(s, int(found)) if found else None) or suppliers.for_booking(s, booking)


def _booking_row(s: Store, booking_id: int) -> Dict[str, Any]:
    booking = s.row("SELECT id, pnr_code, agency_id, gds_source, supplier_id, pcc FROM at_bookings WHERE id = :id",
                    id=booking_id)
    if not booking:
        raise WalletError(f"Booking {booking_id} does not exist", code="no_booking", http_status=404)
    return booking


def _post_hold(s: Store, row: Dict[str, Any], booking: Dict[str, Any], ctx: Context, amount: Any, currency: str,
               fx: Any, amount_base: Any) -> journal.Posted:
    """Dr 2200 supplier payable (prepaid: 1310 refund receivable) / Cr 2150 held, keyed on the old ticket."""
    ticket = str(row["old_ticket_number"])
    account = suppliers.get(s, int(row["supplier_account_id"])) if row.get("supplier_account_id") else None
    ticket_id = s.scalar("SELECT id FROM at_flight_tickets WHERE booking_id = :b AND ticket_number = :n "
                         "ORDER BY id LIMIT 1", b=booking["id"], n=ticket)
    memo = f"Reissue residual — ticket {ticket}"
    common = dict(ticket_id=ticket_id, component="reissue_residual", memo=memo, original_amount=amount,
                  original_currency=currency, fx_rate=fx)
    return journal.post(s, Entry(
        event_type=EVENT_HOLD, idempotency_key=hold_key(int(booking["id"]), str(row["quote_id"]), ticket),
        lines=[Line(account.refund_account if account else suppliers.SUPPLIER_PAYABLES, debit=amount_base,
                    supplier_id=account.supplier_id if account else suppliers.booking_supplier_id(s, booking),
                    supplier_account_id=account.id if account else None, **common),
               Line(RESIDUAL_HELD, credit=amount_base, agency_id=int(row["agency_id"]), **common)],
        booking_id=int(booking["id"]),
        description=f"Reissue residual held — {booking['pnr_code'] or booking['id']} ({ticket})",
        source_type=RESIDUAL_MODEL, source_id=int(row["id"]), context=ctx,
        meta={"quote_id": row["quote_id"], "new_ticket_number": row.get("new_ticket_number")}))


def _record(s: Store, p: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    """Writes the row (and the hold entry when the supplier says it is refundable). Raises on any error."""
    booking_id, quote_id, ticket = int(p["booking_id"]), str(p["quote_id"]), str(p["old_ticket_number"])
    existing = s.row("SELECT * FROM fin_reissue_residuals WHERE quote_id = :q AND old_ticket_number = :t" + s.lock(),
                     q=quote_id, t=ticket)
    if existing:
        return _result(existing)

    amount = abs(q4(p["amount"]))
    if amount <= 0:
        raise WalletError("A reissue residual must be more than zero.", code="zero_amount")
    currency = (p.get("currency") or BASE_CURRENCY).upper()
    fx = rate(s, currency, BASE_CURRENCY)
    amount_base = q4(amount * fx)

    booking = _booking_row(s, booking_id)
    payer = billing_agency(s, agency_row(s, int(p["agency_id"] or booking["agency_id"])))
    assumed = source_of(p.get("refundable_source")) == SOURCE_ASSUMED
    refundable = False if assumed else bool(p["refundable"])
    # Assumed: keep the account the ticket was charged to, so a later "airline returned it" posts against it
    account = _charged_account(s, booking, ticket) if (refundable or assumed) else suppliers.for_booking(s, booking)
    now = s.now()

    row_id = s.insert("fin_reissue_residuals", {
        "booking_id": booking_id, "agency_id": int(payer["id"]),
        "supplier_account_id": account.id if account else None,
        "old_ticket_number": ticket, "new_ticket_number": p.get("new_ticket_number"), "quote_id": quote_id,
        "amount": s4(amount), "currency_code": currency, "exchange_rate": str(fx), "amount_base": s4(amount_base),
        "refundable": 1 if refundable else 0,
        "status": AWAITING if assumed else (HELD if refundable else FORFEITED),
        "created_at": now, "updated_at": now,
    })
    entry_no = None
    if refundable:
        row = s.row("SELECT * FROM fin_reissue_residuals WHERE id = :id", id=row_id)
        posted = _post_hold(s, row, booking, ctx, amount, currency, fx, amount_base)
        s.update("fin_reissue_residuals", row_id, {"journal_entry_id": posted.entry_id, "updated_at": now})
        entry_no = posted.entry_no
    return _result(s.row("SELECT * FROM fin_reissue_residuals WHERE id = :id", id=row_id), entry_no)


def record_residual(session_or_none, *, booking_id: int, agency_id: int, quote_id: str,
                    old_ticket_number: str, new_ticket_number: Optional[str],
                    amount: Any, currency: str, refundable: bool, refundable_source: str = SOURCE_SUPPLIER,
                    actor: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Idempotent. Supplier-sourced: refundable -> held + journal; else forfeited row only. Assumed (the supplier
    didn't say): awaiting_confirmation, no journal, `refundable` ignored. Returns {id, status, amount_base,
    journal_entry_id}.
    """
    ctx = _context(actor)
    payload = {"booking_id": booking_id, "agency_id": agency_id, "quote_id": str(quote_id),
               "old_ticket_number": str(old_ticket_number), "new_ticket_number": new_ticket_number,
               "amount": str(amount), "currency": currency, "refundable": bool(refundable),
               "refundable_source": source_of(refundable_source), "ctx": ctx.to_dict()}
    store = _as_store(session_or_none)
    try:
        return in_transaction(store, lambda s: _record(s, payload, ctx), ctx)
    except Exception as exc:
        queue.enqueue(QUEUE_EVENT, hold_key(int(booking_id), str(quote_id), str(old_ticket_number)), payload, exc,
                      booking_id=int(booking_id))
        if store is not None:
            raise
        return {"id": None, "status": "queued", "amount_base": None, "journal_entry_id": None, "error": str(exc),
                "message": "The airline completed the reissue; the residual posting is queued and will be retried."}


def retry_from_queue(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Posting-queue handler: raises on failure so the queue retries."""
    ctx = Context.from_dict(payload.get("ctx"))
    return in_transaction(None, lambda s: _record(s, payload, ctx), ctx)


# ── Confirmation of an assumed residual, and reversal of a held one ────────────

def _lock_residual(s: Store, residual_id: int) -> Dict[str, Any]:
    r = s.row("SELECT * FROM fin_reissue_residuals WHERE id = :id" + s.lock(), id=residual_id)
    if not r:
        raise WalletError(f"Reissue residual {residual_id} does not exist", code="no_residual", http_status=404)
    return r


def confirm(residual_id: int, outcome: str, ctx: Context, reason: Optional[str] = None,
            store: Optional[Store] = None) -> Dict[str, Any]:
    """
    The accounts team's answer for an awaiting_confirmation residual:
      returned -> post the hold (Dr 2200 / 1310, Cr 2150), row held (settled later through the approval)
      kept     -> row forfeited, nothing posted
    Repeating the same answer returns the first result.
    """
    outcome = str(outcome or "").strip().lower()
    if outcome not in (RETURNED, KEPT):
        raise WalletError("The outcome must be 'returned' or 'kept'.", code="bad_outcome", http_status=422)

    def run(s: Store) -> Dict[str, Any]:
        r = _lock_residual(s, residual_id)
        if r["status"] != AWAITING:
            if outcome == RETURNED and r.get("journal_entry_id") and r["status"] in (HELD, PENDING, SETTLED):
                return {**_result(r), "status": "already_confirmed", "residual_status": r["status"]}
            if outcome == KEPT and r["status"] == FORFEITED and not r.get("journal_entry_id"):
                return {**_result(r), "status": "already_confirmed", "residual_status": r["status"]}
            raise WalletError(f"This residual is {r['status'].replace('_', ' ')}, not awaiting confirmation.",
                              code="not_awaiting", http_status=409)
        now = s.now()
        if outcome == KEPT:
            s.update("fin_reissue_residuals", r["id"], {
                "status": FORFEITED, "refundable": 0, "decided_by": ctx.actor_id, "decided_at": now,
                "reason": (reason or "Airline kept it")[:500], "updated_at": now})
            return _result(s.row("SELECT * FROM fin_reissue_residuals WHERE id = :id", id=r["id"]))

        booking = _booking_row(s, int(r["booking_id"]))
        posted = _post_hold(s, r, booking, ctx, q4(r["amount"]), r["currency_code"] or BASE_CURRENCY,
                            D(str(r["exchange_rate"])), q4(r["amount_base"]))
        s.update("fin_reissue_residuals", r["id"], {"status": HELD, "refundable": 1, "journal_entry_id": posted.entry_id,
                                                    "updated_at": now})
        return _result(s.row("SELECT * FROM fin_reissue_residuals WHERE id = :id", id=r["id"]), posted.entry_no)
    return in_transaction(store, run, ctx)


def reverse(residual_id: int, reason: str, ctx: Context, store: Optional[Store] = None) -> Dict[str, Any]:
    """
    A held residual the airline turned out to keep: the exact mirror of its hold entry (reversal_of_id), with a
    reason; row -> forfeited. Refused once settled and while a settlement approval is open.
    """
    reason = (reason or "").strip()
    if not reason:
        raise WalletError("A reversal needs a reason.", code="reason_required", http_status=422)

    def run(s: Store) -> Dict[str, Any]:
        r = _lock_residual(s, residual_id)
        done = journal.find(s, reversal_key(residual_id))
        if done:
            return {**_result(r), "status": "already_reversed", "entry_no": done.entry_no}
        if r["status"] == SETTLED or journal.find(s, settle_key(residual_id)):
            raise WalletError("This residual is already settled; it can't be reversed.", code="already_settled",
                              http_status=409)
        if r["status"] == PENDING:
            raise WalletError("A settlement request is waiting for approval. Cancel or reject it first.",
                              code="settlement_pending", http_status=409)
        if r["status"] != HELD or not r.get("journal_entry_id"):
            raise WalletError(f"Only a held residual can be reversed (this one is {r['status'].replace('_', ' ')}).",
                              code="not_held", http_status=409)

        original = int(r["journal_entry_id"])
        source = s.rows("SELECT a.code AS account, l.* FROM fin_journal_lines l JOIN fin_accounts a ON a.id = l.account_id "
                        "WHERE l.entry_id = :e ORDER BY l.line_no", e=original)
        if not source:
            raise WalletError("The residual's hold entry has no lines.", code="no_hold_entry", http_status=409)
        lines = [Line(l["account"], debit=q4(l["credit"] or 0), credit=q4(l["debit"] or 0), agency_id=l["agency_id"],
                      wallet_id=l["wallet_id"], supplier_id=l["supplier_id"], supplier_account_id=l["supplier_account_id"],
                      booking_id=l["booking_id"], ticket_id=l["ticket_id"], passenger_id=l["passenger_id"],
                      component="reissue_residual_reversal", memo=f"Reversal: {l['memo'] or ''}"[:255],
                      original_amount=q4(l["original_amount"]) if l["original_amount"] is not None else None,
                      original_currency=l["original_currency"],
                      fx_rate=D(str(l["fx_rate"])) if l["fx_rate"] is not None else None)
                 for l in source]
        posted = journal.post(s, Entry(
            event_type=EVENT_REVERSAL, idempotency_key=reversal_key(residual_id), lines=lines,
            booking_id=r["booking_id"], reversal_of_id=original,
            description=f"Reissue residual reversed — ticket {r['old_ticket_number']} (airline kept it)",
            source_type=RESIDUAL_MODEL, source_id=r["id"], context=ctx, meta={"reason": reason}))
        now = s.now()
        s.update("fin_reissue_residuals", r["id"], {"status": FORFEITED, "refundable": 0, "decided_by": ctx.actor_id,
                                                    "decided_at": now, "reason": reason[:500], "updated_at": now})
        return {**_result(s.row("SELECT * FROM fin_reissue_residuals WHERE id = :id", id=r["id"]), posted.entry_no),
                "reversal_of_id": original}
    return in_transaction(store, run, ctx)


# ── Settlement ───────────────────────────────────────────────────────────────

def settle(residual_id: int, agent_amount: Any, approval_request_id: Optional[int], ctx: Context,
           reason: Optional[str] = None, store: Optional[Store] = None) -> Dict[str, Any]:
    """Posts the accounts team's decision: Y to the agency wallet, X − Y to residual income."""
    def run(s: Store) -> Dict[str, Any]:
        r = s.row("SELECT * FROM fin_reissue_residuals WHERE id = :id" + s.lock(), id=residual_id)
        if not r:
            raise WalletError(f"Reissue residual {residual_id} does not exist", code="no_residual", http_status=404)
        done = journal.find(s, settle_key(residual_id))
        if done or r["status"] == SETTLED:
            if approval_request_id and r.get("approval_request_id") and int(r["approval_request_id"]) == int(approval_request_id):
                return {"status": "already_settled", "entry_no": done.entry_no if done else None,
                        "agent_amount": s4(r["agent_amount"]), "company_amount": s4(r["company_amount"])}
            raise WalletError("This residual is already settled.", code="already_settled", http_status=409)
        if r["status"] not in OPEN:
            raise WalletError(f"A {r['status']} residual can't be settled.", code="not_held", http_status=409)
        approvals.require(s, approval_request_id, EVENT_SETTLE, "Settling a reissue residual needs its approval.")

        total = q4(r["amount_base"])
        to_agent = q4(agent_amount)
        if to_agent < 0 or to_agent > total:
            raise WalletError(f"The agent's share must be between 0 and {total} BDT.", code="bad_amount")
        to_company = q4(total - to_agent)

        agency_id = int(r["agency_id"])
        name = agency_name(s, agency_id)
        ticket_id = s.scalar("SELECT id FROM at_flight_tickets WHERE booking_id = :b AND ticket_number = :n ORDER BY id LIMIT 1",
                             b=r["booking_id"], n=r["old_ticket_number"])
        label = f"Reissue residual — ticket {r['old_ticket_number']}"
        common = dict(ticket_id=ticket_id, component="residual_settlement")
        lines = [Line(RESIDUAL_HELD, debit=total, agency_id=agency_id, memo=label, **common)]
        wallet = None
        if to_agent > 0:
            wallet = for_agency(s, agency_id, lock=True)
            if wallet is None:
                raise WalletError(f"{name} has no wallet.", code="no_wallet")
            lines.append(Line(AGENCY_WALLETS, credit=to_agent, agency_id=agency_id, wallet_id=wallet.id,
                              memo=f"{label} credited", **common))
        if to_company > 0:
            lines.append(Line(RESIDUAL_INCOME, credit=to_company, memo=f"{label} kept", **common))

        if wallet is not None:
            move(s, wallet.id, to_agent, TX_REFUND, f"{label} credited", name, ref_type=RESIDUAL_MODEL, ref_id=r["id"],
                 meta={"booking_id": r["booking_id"], "approval_request_id": approval_request_id})
        posted = journal.post(s, Entry(
            event_type=EVENT_SETTLE, idempotency_key=settle_key(residual_id), lines=lines, booking_id=r["booking_id"],
            description=f"{label} settled — {name}", source_type=RESIDUAL_MODEL, source_id=r["id"], context=ctx,
            meta={"agent_amount": s4(to_agent), "company_amount": s4(to_company), "approval_request_id": approval_request_id,
                  "reason": reason},
            document=Document("credit_note", agency_id, to_agent, booking_id=r["booking_id"], ticket_id=ticket_id)
            if to_agent > 0 else None))
        now = s.now()
        s.update("fin_reissue_residuals", r["id"], {
            "status": SETTLED, "agent_amount": s4(to_agent), "company_amount": s4(to_company),
            "settlement_journal_entry_id": posted.entry_id, "approval_request_id": approval_request_id,
            "decided_by": ctx.actor_id, "decided_at": now, "reason": (reason or r.get("reason") or None),
            "updated_at": now})
        return {"status": SETTLED, "entry_no": posted.entry_no, "doc_no": posted.doc_no,
                "agent_amount": s4(to_agent), "company_amount": s4(to_company)}
    return in_transaction(store, run, ctx)


# ── What agent-facing channels show ─────────────────────────────────────────

def parse_flag(value: Any, default: bool = True) -> bool:
    """Strict, same as the back office's FinSetting::flag: 1/true/on, 0/false/off, anything else the default."""
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in FLAG_ON:
        return True
    if text in FLAG_OFF:
        return False
    return default


def show_frozen_to_agent(s: Store) -> bool:
    """fin_settings `show_frozen_residual_to_agent` (default on when the row is missing)."""
    try:
        value = s.scalar("SELECT value FROM fin_settings WHERE " + s.q("key") + " = :k", k=SETTING_SHOW_TO_AGENT)
    except Exception:
        return True  # no settings table yet: the default
    return parse_flag(value, default=True)


def frozen_for_agency(s: Store, agency_id: int) -> Any:
    """BDT frozen for the agency's wallet (held or pending settlement approval; awaiting_confirmation is not frozen
    money yet). Never part of the available balance."""
    total = s.scalar("SELECT COALESCE(SUM(amount_base), 0) FROM fin_reissue_residuals "
                     "WHERE agency_id = :a AND status IN (:h, :p)", a=agency_id, h=HELD, p=PENDING)
    return q4(D(total or ZERO))


def agent_wallet_view(s: Store, agency_id: int) -> Dict[str, Any]:
    """{"show": bool, "frozen": "0.0000", "label": ...} for the agent portal / white-label wallet widgets."""
    show = show_frozen_to_agent(s)
    frozen = frozen_for_agency(s, agency_id) if show else ZERO
    return {"show": show and frozen > 0, "frozen": s4(frozen), "currency": BASE_CURRENCY,
            "label": "Frozen: reissue residual pending review"}
