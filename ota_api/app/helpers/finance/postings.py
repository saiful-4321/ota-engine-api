"""
Money events that start in the back office, posted by the engine (the only writer of money):

  approve_transaction  an approved deposit / withdrawal / adjustment request (fin_transactions row
                       created as `pending` by the back office): balance + journal + document
  wallet_movement      a direct credit or debit without an approval: sample data on a LOCAL engine only
  hold_place           reserve funds (no journal entry — a hold is not accounting)
  hold_release         give held funds back, or capture them (capture = a debit with a journal entry)
  supplier_remittance  we paid a BSP / consolidator account        (approved in the back office)
  supplier_topup       we topped up an airline deposit             (approved in the back office)
  supplier_refund_received  the airline credited a refund to its deposit
  residual_settlement  the accounts team's split of a frozen reissue residual (residuals.py; approved in the
                       back office): Dr 2150 / Cr 2100 agent share / Cr 4310 company share
  residual_confirm     staff answer for an awaiting_confirmation residual (direct, finance-residual):
                       returned -> Dr 2200 (1310) / Cr 2150 hold, row held; kept -> forfeited, no entry
  residual_reversal    a held residual the airline kept (direct, with a reason): Dr 2150 / Cr 2200 (1310),
                       reversal_of_id = the hold entry; row forfeited
  manual_journal       an entry the accounts team wrote, or its reversal (manual_journals.py; approved)
  offline_entry        a ticket, refund or reissue done outside the system (offline.py; approved)

Journal:
  Deposit     Dr 1100 bank          / Cr 2100 agency wallet   (receipt)
  Withdrawal  Dr 2100 agency wallet / Cr 1100 bank           (payment voucher)
  Adjustment  ± 2100 agency wallet against 2900 suspense      (credit / debit note) — the accounts
              team reclassifies suspense to the right account
  Remittance  Dr 2200 supplier payable / Cr 1100 bank         (payment voucher)
  Top-up      Dr 1300 supplier deposit / Cr 1100 bank         (payment voucher)
  Refund in   Dr 1300 supplier deposit / Cr 1310 refund receivable

Supplier events carry the back office approval request that authorised them. The approval handler
calls the engine inside the approval's own transaction, so the request is accepted while it is still
open (pending) or approved, and refused once rejected / returned / cancelled; one approval posts once.
"""

import dataclasses
import datetime
import json
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

from app.helpers.finance import (
    approvals, audit, journal, limits, manual_journals, memos, offline, paylater, residuals, suppliers,
)
from app.helpers.finance.bank_accounts import BANK
from app.helpers.finance.journal import Context, Document, Entry, Line, wallet_lines
from app.helpers.finance.money import D, q4, s4
from app.helpers.finance.store import Store, agency_name, in_transaction
from app.helpers.finance.wallets import (
    TX_PAYMENT, InsufficientFundsError, WalletError, change_balance, lock, move, place_hold, release_hold, withdrawable,
)
from config import APP_ENV

SUSPENSE = "2900"
BANK_CHARGES = "5300"
OPENING_BALANCES = "3000"
TRANSACTION_MODEL = audit.TRANSACTION_MODEL
HOLD_MODEL = "App\\Modules\\Finance\\Models\\WalletHold"

COUNTER_ACCOUNT = {"Deposit": BANK, "Withdrawal": BANK}

SUPER_ADMIN_ROLE = "Super Admin"

# Back office FinSetting::SECOND_APPROVER_FROM: from this amount (BDT) nobody approves their own request. 0 = no limit
SETTING_SECOND_APPROVER = "second_approver_from"
DEFAULT_SECOND_APPROVER = Decimal("500000")


def needs_second_person(s: Store, amount: Any) -> bool:
    """A large sum always needs a second person, even when a Super Admin asked for it."""
    value = s.scalar("SELECT value FROM fin_settings WHERE " + s.q("key") + " = :k", k=SETTING_SECOND_APPROVER)
    try:
        limit = DEFAULT_SECOND_APPROVER if value is None else Decimal(str(value).strip())
    except InvalidOperation:
        limit = DEFAULT_SECOND_APPROVER
    return limit > 0 and abs(q4(amount)) >= limit


def _is_super_admin(s: Store, user_id: int) -> bool:
    """Super Admin may approve their own transaction, up to the amount in needs_second_person()."""
    try:
        return s.row("SELECT 1 AS ok FROM model_has_roles mr JOIN roles r ON r.id = mr.role_id "
                     "WHERE mr.model_id = :uid AND mr.model_type = :mt AND r.name = :role",
                     uid=int(user_id), mt=audit.USER_MODEL, role=SUPER_ADMIN_ROLE) is not None
    except Exception:
        return False  # no role tables (or DB error): no exemption


def _assert_own_money(s: Store, w: Any, name: str, amount: Decimal) -> None:
    """A withdrawal pays out only the agency's own money, never its credit limit, a loan or uncleared credit."""
    cash = withdrawable(s, w)
    if amount >= 0 or cash < -amount:
        raise InsufficientFundsError(name, cash, abs(amount), w.currency)


def _doc_type(tx_type: str, amount) -> Optional[str]:
    if tx_type == "Deposit":
        return "receipt"
    if tx_type == "Withdrawal":
        return "payment_voucher"
    return "credit_note" if q4(amount) > 0 else "debit_note"


def _request_lines(w: Any, tx: Dict[str, Any], meta: Dict[str, Any]) -> List[Line]:
    """
    The lines of an approved wallet request. Its meta names our bank account, and for a deposit the `charge` the
    bank or bKash kept, which we bear: the agency gets the whole amount, our account the rest.
    """
    amount, kind, memo = q4(tx["amount"]), str(tx["type"]), tx["description"] or tx["type"]
    counter = COUNTER_ACCOUNT.get(kind, SUSPENSE)
    lines = wallet_lines(w.agency_id, w.id, amount, counter, memo, kind.lower(),
                         bank_account_id=meta.get("bank_account_id") if counter == BANK else None)
    charge = q4(meta.get("charge") or 0)
    if kind == "Deposit" and charge:
        if not 0 < charge < amount:
            raise WalletError("The charge must be less than the deposit.", code="bad_charge")
        lines[0].debit = amount - charge
        lines.insert(1, Line(BANK_CHARGES, debit=charge, agency_id=w.agency_id, component="deposit_charge", memo=memo))
    return lines


def approve_transaction(transaction_id: int, checker_id: Optional[int], note: Optional[str], ctx: Context,
                        store: Optional[Store] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        key = f"transaction:{transaction_id}:approve"
        done = journal.find(s, key)
        if done:
            return {"status": "already_approved", "entry_no": done.entry_no, "doc_no": done.doc_no}

        tx = s.row("SELECT id, wallet_id, type, status, amount, maker_id, description, meta FROM fin_transactions "
                   "WHERE id = :id AND deleted_at IS NULL" + s.lock(), id=transaction_id)
        if not tx:
            raise WalletError(f"Transaction {transaction_id} does not exist", code="no_transaction", http_status=404)
        if tx["status"] not in ("pending", "on_hold"):
            raise WalletError("Only pending or on-hold transactions can be approved.", code="not_pending", http_status=409)
        if not checker_id:
            raise WalletError("An approval must name the person who approved it.", code="no_checker", http_status=403)
        if checker_id and tx["maker_id"] and int(tx["maker_id"]) == int(checker_id) \
                and (needs_second_person(s, tx["amount"]) or not _is_super_admin(s, checker_id)):
            raise WalletError("Maker and checker cannot be the same user. Another authorised staff member must approve "
                              "this transaction.", code="maker_checker", http_status=403)

        w = lock(s, int(tx["wallet_id"]))
        name = agency_name(s, w.agency_id)
        if w.frozen:
            raise WalletError(f"Cannot approve: {name}'s wallet is frozen.", code="wallet_frozen")
        amount = q4(tx["amount"])
        if amount == 0:
            raise WalletError("A zero-amount transaction can't be approved.", code="zero_amount")

        if tx["type"] == "Withdrawal":
            _assert_own_money(s, w, name, amount)
        if tx["type"] == "Deposit" and amount < 0:
            raise WalletError("A deposit can only add money.", code="wrong_sign")

        new_balance, ledger_id = change_balance(s, w.id, amount, tx["type"], tx["description"] or tx["type"], name,
                                                TRANSACTION_MODEL, tx["id"], {"transaction_id": tx["id"]})
        meta = tx["meta"] if isinstance(tx["meta"], dict) else json.loads(tx["meta"] or "{}")
        doc_type = _doc_type(tx["type"], amount)
        posted = journal.post(s, Entry(
            event_type=f"wallet_{str(tx['type']).lower()}", idempotency_key=key,
            lines=_request_lines(w, tx, meta),
            description=f"{tx['type']} — {name}", source_type=TRANSACTION_MODEL, source_id=tx["id"], context=ctx,
            meta={"maker_id": tx["maker_id"], "checker_id": checker_id, "note": note},
            document=Document(doc_type, w.agency_id, abs(amount)) if doc_type else None))

        meta.update({"ledger_id": ledger_id, "journal_entry": posted.entry_no, "document": posted.doc_no})
        if note:
            meta["admin_note"] = note
        now = s.now()
        s.update("fin_transactions", tx["id"], {"status": "approved", "balance_after": s4(new_balance),
                                                "checker_id": checker_id, "checked_at": now,
                                                "meta": json.dumps(meta, default=str), "updated_at": now})
        audit.record(s, audit.UPDATED, TRANSACTION_MODEL, tx["id"], f"{tx['type']} approved: {name}, {amount} BDT",
                     {"status": {"old": tx["status"], "new": "approved"}, "checker_id": {"old": None, "new": checker_id},
                      "balance_after": {"old": None, "new": s4(new_balance)},
                      "journal_entry": {"old": None, "new": posted.entry_no}, "note": {"old": None, "new": note}},
                     dataclasses.replace(ctx, actor_id=checker_id or ctx.actor_id))
        return {"status": "approved", "entry_no": posted.entry_no, "doc_no": posted.doc_no,
                "balance_after": str(new_balance)}
    return in_transaction(store, run, ctx)


def wallet_movement(wallet_id: int, amount: Any, tx_type: str, description: str, counter_account: str,
                    idempotency_key: str, ctx: Context, allow_overdraft: bool = False,
                    ref_type: Optional[str] = None, ref_id: Optional[int] = None,
                    store: Optional[Store] = None, bank_account_id: Optional[int] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        done = journal.find(s, idempotency_key)
        if done:
            return {"status": "already_posted", "entry_no": done.entry_no, "doc_no": done.doc_no}
        amt = q4(amount)
        w = lock(s, wallet_id)
        name = agency_name(s, w.agency_id)
        tx_id = move(s, w.id, amt, tx_type, description, name, ref_type=ref_type, ref_id=ref_id,
                     meta={"idempotency_key": idempotency_key},
                     allow_overdraft=allow_overdraft)
        doc_type = _doc_type(tx_type, amt)
        posted = journal.post(s, Entry(
            event_type=f"wallet_{tx_type.lower()}", idempotency_key=idempotency_key,
            lines=wallet_lines(w.agency_id, w.id, amt, counter_account, description, tx_type.lower(),
                               bank_account_id=bank_account_id if counter_account == BANK else None),
            description=f"{tx_type} — {name}", source_type=TRANSACTION_MODEL, source_id=tx_id, context=ctx,
            document=Document(doc_type, w.agency_id, abs(amt)) if doc_type else None))
        return {"status": "posted", "transaction_id": tx_id, "entry_no": posted.entry_no, "doc_no": posted.doc_no}
    return in_transaction(store, run, ctx)


def hold_place(wallet_id: int, amount: Any, reason: str, expires_at: Optional[str], ctx: Context,
               ref_type: Optional[str] = None, ref_id: Optional[int] = None,
               store: Optional[Store] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        w = lock(s, wallet_id)
        expires = datetime.datetime.fromisoformat(expires_at) if expires_at else None
        hold_id = place_hold(s, w.id, D(amount), reason, agency_name(s, w.agency_id), ref_type, ref_id, expires)
        return {"status": "held", "hold_id": hold_id}
    return in_transaction(store, run, ctx)


def hold_release(hold_id: int, capture: bool, ctx: Context, store: Optional[Store] = None) -> Dict[str, Any]:
    """Releases a hold; with capture, the held amount is debited (Dr 2100 / Cr 2900 suspense)."""
    def run(s: Store) -> Dict[str, Any]:
        key = f"hold:{hold_id}:capture"
        if capture:
            done = journal.find(s, key)
            if done:
                return {"status": "already_captured", "entry_no": done.entry_no}
        hold = s.row("SELECT id, wallet_id, reason, (expires_at IS NOT NULL AND expires_at < :now) AS expired "
                     "FROM fin_wallet_holds WHERE id = :id", id=hold_id, now=s.now())
        if not hold:
            raise WalletError(f"Hold {hold_id} does not exist", code="no_hold", http_status=404)
        if capture and hold["expired"]:
            raise WalletError(f"Hold {hold_id} passed its time limit, so it can only be released.",
                              code="hold_expired", http_status=409)
        amount = release_hold(s, hold_id)
        if amount is None:
            raise WalletError(f"Hold {hold_id} was already cleared.", code="hold_cleared", http_status=409)
        if not capture:
            return {"status": "released", "amount": str(amount)}

        w = lock(s, int(hold["wallet_id"]))
        name = agency_name(s, w.agency_id)
        description = f"Hold captured: {hold['reason']}"
        tx_id = move(s, w.id, -amount, TX_PAYMENT, description, name, ref_type=HOLD_MODEL, ref_id=hold_id,
                     meta={"hold_id": hold_id}, allow_overdraft=True)
        posted = journal.post(s, Entry(
            event_type="hold_capture", idempotency_key=key,
            lines=wallet_lines(w.agency_id, w.id, -amount, SUSPENSE, description, "hold_capture"),
            description=f"{description} — {name}", source_type=HOLD_MODEL, source_id=hold_id, context=ctx))
        return {"status": "captured", "amount": str(amount), "transaction_id": tx_id, "entry_no": posted.entry_no}
    return in_transaction(store, run, ctx)


SUPPLIER_EVENTS = {
    # event: (accepted settlement types, debit account, credit account, document, wording)
    "supplier_remittance": ({suppliers.BSP, suppliers.CREDIT}, suppliers.SUPPLIER_PAYABLES, BANK, "payment_voucher",
                            "Payment to"),
    "supplier_topup": ({suppliers.PREPAID}, suppliers.SUPPLIER_DEPOSITS, BANK, "payment_voucher", "Deposit top-up for"),
    "supplier_refund_received": ({suppliers.PREPAID}, suppliers.SUPPLIER_DEPOSITS, suppliers.REFUND_RECEIVABLE, None,
                                 "Refund received into"),
    # Airline PLB / GDS segment incentives: accrued when earned, cleared when the money arrives
    "incentive_accrual": ({suppliers.BSP, suppliers.PREPAID, suppliers.CREDIT}, "1320", "4110", None, "Incentive earned from"),
    "incentive_received": ({suppliers.BSP, suppliers.PREPAID, suppliers.CREDIT}, BANK, "1320", "receipt", "Incentive received from"),
}


def supplier_event(event: str, supplier_account_id: int, amount: Any, approval_request_id: Optional[int],
                   reference: Optional[str], ctx: Context, store: Optional[Store] = None,
                   bank_account_id: Optional[int] = None) -> Dict[str, Any]:
    types, debit_acct, credit_acct, doc_type, wording = SUPPLIER_EVENTS[event]

    def run(s: Store) -> Dict[str, Any]:
        key = f"{event}:approval:{approval_request_id}"
        done = journal.find(s, key)
        if done:
            return {"status": "already_posted", "entry_no": done.entry_no, "doc_no": done.doc_no}
        approvals.require(s, approval_request_id, event,
                          "A supplier payment needs the approval request that authorised it.")

        acct = suppliers.get(s, supplier_account_id, lock=True)
        if not acct:
            raise WalletError(f"Supplier account {supplier_account_id} does not exist", code="no_supplier_account",
                              http_status=404)
        if acct.settlement_type not in types:
            raise WalletError(f"{event.replace('_', ' ').capitalize()} does not apply to a {acct.settlement_type} account.",
                              code="wrong_settlement_type")
        amt = q4(amount)
        if amt <= 0:
            raise WalletError("The amount must be positive.", code="zero_amount")

        memo = f"{wording} {acct.name}" + (f" ({reference})" if reference else "")
        common = dict(supplier_id=acct.supplier_id, supplier_account_id=acct.id, component=event, memo=memo)
        lines = [Line(debit_acct, debit=amt, **common), Line(credit_acct, credit=amt, **common)]
        for line in lines:
            line.bank_account_id = bank_account_id if line.account == BANK else None
        posted = journal.post(s, Entry(
            event_type=event, idempotency_key=key, lines=lines,
            description=memo, source_type="App\\Modules\\Approval\\Models\\ApprovalRequest", source_id=approval_request_id,
            context=ctx, meta={"reference": reference},
            document=Document(doc_type, None, amt) if doc_type else None))
        after = suppliers.get(s, acct.id)
        return {"status": "posted", "entry_no": posted.entry_no, "doc_no": posted.doc_no,
                "balance_after": str(after.balance) if after else None}
    return in_transaction(store, run, ctx)


def opening_key(wallet_id: int) -> str:
    """One opening balance per wallet, whether it came from the agency form or a seeder."""
    return f"opening:wallet:{wallet_id}"


def opening_balance(wallet_id: int, amount: Any, note: Optional[str], approval_request_id: Optional[int], ctx: Context,
                    store: Optional[Store] = None) -> Dict[str, Any]:
    """
    A main agency's balance carried over from before (approved in the back office):
      + money it holds with us   Dr 3000 opening balances / Cr 2100 agency wallet
      − what it already owes us  Dr 2100 / Cr 3000 (the wallet starts negative)
    Posted once per wallet; sub agents' balances belong to their main agency's books.
    """
    def run(s: Store) -> Dict[str, Any]:
        key = opening_key(wallet_id)
        done = journal.find(s, key)
        if done:
            return {"status": "already_posted", "entry_no": done.entry_no}
        approvals.require(s, approval_request_id, "opening_balance", "An opening balance needs its approval.",
                          target=(approvals.WALLET_MODEL, wallet_id))
        amt = q4(amount)
        if amt == 0:
            raise WalletError("The opening balance must not be zero.", code="zero_amount")
        w = lock(s, wallet_id)
        if w.agency_id is None or s.scalar("SELECT parent_agency_id FROM agencies WHERE id = :a", a=w.agency_id):
            raise WalletError("Opening balances are for main agencies only.", code="not_main_agency", http_status=409)
        name = agency_name(s, w.agency_id)
        memo = "Opening balance" + (f" — {note}" if note else "")
        tx_id = move(s, w.id, amt, "Adjustment", memo[:255], name, ref_type="App\\Modules\\Approval\\Models\\ApprovalRequest",
                     ref_id=approval_request_id, meta={"opening_balance": True}, allow_overdraft=True)
        posted = journal.post(s, Entry(
            event_type="opening_balance", idempotency_key=key,
            lines=wallet_lines(w.agency_id, w.id, amt, OPENING_BALANCES, memo[:255], "opening_balance"),
            description=f"Opening balance — {name}", source_type="App\\Modules\\Approval\\Models\\ApprovalRequest",
            source_id=approval_request_id, context=ctx, meta={"note": note} if note else None))
        return {"status": "posted", "transaction_id": tx_id, "entry_no": posted.entry_no, "balance_after": str(lock(s, w.id).balance)}
    return in_transaction(store, run, ctx)


EVENTS = {"approve_transaction", "wallet_movement", "hold_place", "hold_release"}


def _only_for_sample_data() -> None:
    """A direct credit or debit has no approval, so only the seeders of a local computer may ask for one."""
    if APP_ENV != "LOCAL":
        raise WalletError("Money is added or taken only through an approved request.", code="no_approval", http_status=403)


def post_event(event: str, data: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    """Entry point of POST /finance/postings."""
    if event == "approve_transaction":
        return approve_transaction(int(data["transaction_id"]), data.get("checker_id") or ctx.actor_id, data.get("note"), ctx)
    if event == "wallet_movement":
        _only_for_sample_data()
        return wallet_movement(int(data["wallet_id"]), data["amount"], data["type"], data.get("description") or data["type"],
                               data.get("counter_account") or SUSPENSE, data["idempotency_key"], ctx,
                               ref_type=data.get("reference_type"), ref_id=data.get("reference_id"),
                               bank_account_id=data.get("bank_account_id"))
    if event == "hold_place":
        return hold_place(int(data["wallet_id"]), data["amount"], data.get("reason") or "Manual hold",
                          data.get("expires_at"), ctx, data.get("reference_type"), data.get("reference_id"))
    if event == "hold_release":
        return hold_release(int(data["hold_id"]), bool(data.get("capture")), ctx)
    if event in SUPPLIER_EVENTS:
        return supplier_event(event, int(data["supplier_account_id"]), data["amount"], data.get("approval_request_id"),
                              data.get("reference"), ctx, bank_account_id=data.get("bank_account_id"))
    if event == "loan_disburse":
        return limits.loan_disburse(int(data["limit_request_id"]), data.get("approval_request_id"), data.get("amount"),
                                    data.get("tenure_days"), data.get("fee_percent"), ctx)
    if event == "deposit_clearing_credit":
        return limits.deposit_clearing_credit(int(data["limit_request_id"]), data.get("approval_request_id"),
                                              data["amount"], ctx)
    if event == "deposit_cleared":
        return limits.deposit_cleared(int(data["limit_request_id"]), ctx, data.get("bank_account_id"))
    if event == "deposit_bounced":
        return limits.deposit_bounced(int(data["limit_request_id"]), data.get("bounce_fee"), ctx)
    if event == "memo_record":
        return memos.record(int(data["memo_id"]), ctx)
    if event == "memo_settle":
        return memos.settle(int(data["memo_id"]), str(data["decision"]), data.get("approval_request_id"), ctx)
    if event == "pay_later_collect":
        return paylater.collect(int(data["booking_id"]), ctx)
    if event == "residual_settlement":
        return residuals.settle(int(data["residual_id"]), data["agent_amount"], data.get("approval_request_id"), ctx,
                                reason=data.get("reason"))
    if event == "residual_confirm":
        return residuals.confirm(int(data["residual_id"]), str(data.get("outcome") or ""), ctx, reason=data.get("reason"))
    if event == "residual_reversal":
        return residuals.reverse(int(data["residual_id"]), str(data.get("reason") or ""), ctx)
    if event == "opening_balance":
        return opening_balance(int(data["wallet_id"]), data["amount"], data.get("note"), data.get("approval_request_id"), ctx)
    if event == manual_journals.EVENT:
        return manual_journals.post(int(data["manual_journal_id"]), data.get("approval_request_id"), ctx)
    if event == offline.EVENT:
        return offline.post(int(data["offline_entry_id"]), data.get("approval_request_id"), ctx)
    raise ValueError(f"Unknown finance event '{event}'. Expected one of {sorted(EVENTS | set(SUPPLIER_EVENTS) | MORE_EVENTS)}")


MORE_EVENTS = {"loan_disburse", "deposit_clearing_credit", "deposit_cleared", "deposit_bounced", "memo_record",
               "memo_settle", "pay_later_collect", "opening_balance", "residual_settlement", "residual_confirm",
               "residual_reversal", manual_journals.EVENT, offline.EVENT}
