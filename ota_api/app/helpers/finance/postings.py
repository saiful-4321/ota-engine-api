"""
Money events that start in the back office, posted by the engine (the only writer of money):

  approve_transaction  an approved deposit / withdrawal / adjustment request (fin_transactions row
                       created as `pending` by the back office): balance + journal + document
  wallet_movement      a direct credit or debit with a named counter account (opening balances …)
  hold_place           reserve funds (no journal entry — a hold is not accounting)
  hold_release         give held funds back, or capture them (capture = a debit with a journal entry)

Journal:
  Deposit     Dr 1100 bank          / Cr 2100 agency wallet   (receipt)
  Withdrawal  Dr 2100 agency wallet / Cr 1100 bank           (payment voucher)
  Adjustment  ± 2100 agency wallet against 2900 suspense      (credit / debit note) — the accounts
              team reclassifies suspense to the right account
"""

import datetime
import json
from typing import Any, Dict, Optional

from app.helpers.finance import journal
from app.helpers.finance.journal import AGENCY_WALLETS, Context, Document, Entry, Line
from app.helpers.finance.money import D, q4, s4
from app.helpers.finance.store import Store, finance_transaction
from app.helpers.finance.wallets import (
    TX_PAYMENT, WalletError, change_balance, lock, move, place_hold, release_hold,
)

BANK = "1100"
SUSPENSE = "2900"
OPENING_BALANCES = "3000"
TRANSACTION_MODEL = "App\\Modules\\Finance\\Models\\Transaction"
HOLD_MODEL = "App\\Modules\\Finance\\Models\\WalletHold"

COUNTER_ACCOUNT = {"Deposit": BANK, "Withdrawal": BANK}


def _agency_name(store: Store, agency_id: Optional[int]) -> str:
    if not agency_id:
        return "This wallet"
    return store.scalar("SELECT name FROM agencies WHERE id = :id", id=agency_id) or f"Agency {agency_id}"


def _wallet_lines(agency_id: Optional[int], wallet_id: int, amount, counter: str, memo: str, component: str):
    """+amount credits the wallet (Dr counter / Cr 2100), −amount debits it (Dr 2100 / Cr counter)."""
    amt = abs(q4(amount))
    wallet_side = dict(agency_id=agency_id, wallet_id=wallet_id, component=component, memo=memo)
    if q4(amount) > 0:
        return [Line(counter, debit=amt, component=component, memo=memo), Line(AGENCY_WALLETS, credit=amt, **wallet_side)]
    return [Line(AGENCY_WALLETS, debit=amt, **wallet_side), Line(counter, credit=amt, component=component, memo=memo)]


def _doc_type(tx_type: str, amount) -> Optional[str]:
    if tx_type == "Deposit":
        return "receipt"
    if tx_type == "Withdrawal":
        return "payment_voucher"
    return "credit_note" if q4(amount) > 0 else "debit_note"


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
        if checker_id and tx["maker_id"] and int(tx["maker_id"]) == int(checker_id):
            raise WalletError("Maker and checker cannot be the same user. Another authorised staff member must approve "
                              "this transaction.", code="maker_checker", http_status=403)

        w = lock(s, int(tx["wallet_id"]))
        name = _agency_name(s, w.agency_id)
        if w.frozen:
            raise WalletError(f"Cannot approve: {name}'s wallet is frozen.", code="wallet_frozen")
        amount = q4(tx["amount"])
        if amount == 0:
            raise WalletError("A zero-amount transaction can't be approved.", code="zero_amount")

        new_balance, ledger_id = change_balance(s, w.id, amount, tx["type"], tx["description"] or tx["type"], name,
                                                TRANSACTION_MODEL, tx["id"], {"transaction_id": tx["id"]})
        counter = COUNTER_ACCOUNT.get(tx["type"], SUSPENSE)
        doc_type = _doc_type(tx["type"], amount)
        posted = journal.post(s, Entry(
            event_type=f"wallet_{str(tx['type']).lower()}", idempotency_key=key,
            lines=_wallet_lines(w.agency_id, w.id, amount, counter, tx["description"] or tx["type"], str(tx["type"]).lower()),
            description=f"{tx['type']} — {name}", source_type=TRANSACTION_MODEL, source_id=tx["id"], context=ctx,
            meta={"maker_id": tx["maker_id"], "checker_id": checker_id, "note": note},
            document=Document(doc_type, w.agency_id, abs(amount)) if doc_type else None))

        meta = tx["meta"] if isinstance(tx["meta"], dict) else json.loads(tx["meta"] or "{}")
        meta.update({"ledger_id": ledger_id, "journal_entry": posted.entry_no, "document": posted.doc_no})
        if note:
            meta["admin_note"] = note
        now = s.now()
        s.update("fin_transactions", tx["id"], {"status": "approved", "balance_after": s4(new_balance),
                                                "checker_id": checker_id, "checked_at": now,
                                                "meta": json.dumps(meta, default=str), "updated_at": now})
        return {"status": "approved", "entry_no": posted.entry_no, "doc_no": posted.doc_no,
                "balance_after": str(new_balance)}
    return _in_tx(store, run)


def wallet_movement(wallet_id: int, amount: Any, tx_type: str, description: str, counter_account: str,
                    idempotency_key: str, ctx: Context, allow_overdraft: bool = False,
                    ref_type: Optional[str] = None, ref_id: Optional[int] = None,
                    store: Optional[Store] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        done = journal.find(s, idempotency_key)
        if done:
            return {"status": "already_posted", "entry_no": done.entry_no, "doc_no": done.doc_no}
        amt = q4(amount)
        w = lock(s, wallet_id)
        name = _agency_name(s, w.agency_id)
        tx_id = move(s, w.id, amt, tx_type, description, name, ref_type=ref_type, ref_id=ref_id,
                     meta={"idempotency_key": idempotency_key},
                     allow_overdraft=allow_overdraft)
        doc_type = _doc_type(tx_type, amt)
        posted = journal.post(s, Entry(
            event_type=f"wallet_{tx_type.lower()}", idempotency_key=idempotency_key,
            lines=_wallet_lines(w.agency_id, w.id, amt, counter_account, description, tx_type.lower()),
            description=f"{tx_type} — {name}", source_type=TRANSACTION_MODEL, source_id=tx_id, context=ctx,
            document=Document(doc_type, w.agency_id, abs(amt)) if doc_type else None))
        return {"status": "posted", "transaction_id": tx_id, "entry_no": posted.entry_no, "doc_no": posted.doc_no}
    return _in_tx(store, run)


def hold_place(wallet_id: int, amount: Any, reason: str, expires_at: Optional[str], ctx: Context,
               ref_type: Optional[str] = None, ref_id: Optional[int] = None,
               store: Optional[Store] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        w = lock(s, wallet_id)
        expires = datetime.datetime.fromisoformat(expires_at) if expires_at else None
        hold_id = place_hold(s, w.id, D(amount), reason, _agency_name(s, w.agency_id), ref_type, ref_id, expires)
        return {"status": "held", "hold_id": hold_id}
    return _in_tx(store, run)


def hold_release(hold_id: int, capture: bool, ctx: Context, store: Optional[Store] = None) -> Dict[str, Any]:
    """Releases a hold; with capture, the held amount is debited (Dr 2100 / Cr 2900 suspense)."""
    def run(s: Store) -> Dict[str, Any]:
        key = f"hold:{hold_id}:capture"
        if capture:
            done = journal.find(s, key)
            if done:
                return {"status": "already_captured", "entry_no": done.entry_no}
        hold = s.row("SELECT id, wallet_id, reason FROM fin_wallet_holds WHERE id = :id", id=hold_id)
        if not hold:
            raise WalletError(f"Hold {hold_id} does not exist", code="no_hold", http_status=404)
        amount = release_hold(s, hold_id)
        if amount is None:
            raise WalletError(f"Hold {hold_id} was already cleared.", code="hold_cleared", http_status=409)
        if not capture:
            return {"status": "released", "amount": str(amount)}

        w = lock(s, int(hold["wallet_id"]))
        name = _agency_name(s, w.agency_id)
        description = f"Hold captured: {hold['reason']}"
        tx_id = move(s, w.id, -amount, TX_PAYMENT, description, name, ref_type=HOLD_MODEL, ref_id=hold_id,
                     meta={"hold_id": hold_id}, allow_overdraft=True)
        posted = journal.post(s, Entry(
            event_type="hold_capture", idempotency_key=key,
            lines=_wallet_lines(w.agency_id, w.id, -amount, SUSPENSE, description, "hold_capture"),
            description=f"{description} — {name}", source_type=HOLD_MODEL, source_id=hold_id, context=ctx))
        return {"status": "captured", "amount": str(amount), "transaction_id": tx_id, "entry_no": posted.entry_no}
    return _in_tx(store, run)


def _in_tx(store: Optional[Store], fn):
    if store is not None:
        return fn(store)
    with finance_transaction() as s:
        return fn(s)


EVENTS = {"approve_transaction", "wallet_movement", "hold_place", "hold_release"}


def post_event(event: str, data: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    """Entry point of POST /finance/postings."""
    if event == "approve_transaction":
        return approve_transaction(int(data["transaction_id"]), data.get("checker_id") or ctx.actor_id, data.get("note"), ctx)
    if event == "wallet_movement":
        return wallet_movement(int(data["wallet_id"]), data["amount"], data["type"], data.get("description") or data["type"],
                               data.get("counter_account") or SUSPENSE, data["idempotency_key"], ctx,
                               allow_overdraft=bool(data.get("allow_overdraft")),
                               ref_type=data.get("reference_type"), ref_id=data.get("reference_id"))
    if event == "hold_place":
        return hold_place(int(data["wallet_id"]), data["amount"], data.get("reason") or "Manual hold",
                          data.get("expires_at"), ctx, data.get("reference_type"), data.get("reference_id"))
    if event == "hold_release":
        return hold_release(int(data["hold_id"]), bool(data.get("capture")), ctx)
    raise ValueError(f"Unknown finance event '{event}'. Expected one of {sorted(EVENTS)}")
