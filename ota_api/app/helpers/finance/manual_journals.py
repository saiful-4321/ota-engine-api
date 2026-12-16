"""
Manual journals: entries the accounts team writes itself (moving money out of suspense, paying AIT to the
government, a bank charge, an expense), and the reversal of one that was wrong.

The back office saves the lines in fin_manual_journals and asks for approval; the approved row is posted here.
Accounts that follow something else can't be written by hand: agency wallets, loans, pay later, deposits in
clearing, residuals and the sub agents' books have their own screens, which keep both sides in step.
A line on a supplier's account (2200, 1300, 1310, 1320) must name the account, so its balance follows; a line on
1100 names our bank account. Moving money between two of ours is Dr 1100 (one) / Cr 1100 (the other).
"""

import json
from typing import Any, Dict, List, Optional

from app.helpers.finance import approvals, journal, suppliers
from app.helpers.finance.bank_accounts import BANK
from app.helpers.finance.journal import AGENCY_WALLETS, SUB_AGENT_SALES, SUPPLIER_PAYABLES, Context, Entry, Line
from app.helpers.finance.money import q4
from app.helpers.finance.store import Store, in_transaction
from app.helpers.finance.suppliers import PREPAID, REFUND_RECEIVABLE, SUPPLIER_DEPOSITS
from app.helpers.finance.wallets import WalletError

EVENT = "manual_journal"
MODEL = "App\\Modules\\Finance\\Models\\FinManualJournal"

# Also listed for the form in the back office (FinManualJournal)
CLOSED_ACCOUNTS = {"1105", "1200", "1210", AGENCY_WALLETS, "2150", SUB_AGENT_SALES}
PREPAID_ACCOUNTS = {SUPPLIER_DEPOSITS, REFUND_RECEIVABLE}
SUPPLIER_ACCOUNTS = PREPAID_ACCOUNTS | {SUPPLIER_PAYABLES, "1320"}


def _refuse(message: str, code: str) -> None:
    raise WalletError(message, code=code, http_status=409)


def _supplier_account(s: Store, code: str, account_id: Optional[int]) -> suppliers.SupplierAccount:
    account = suppliers.get(s, int(account_id), lock=True) if account_id else None
    if account is None:
        _refuse(f"A line on account {code} must name the supplier account.", "no_supplier_account")
    is_prepaid = account.settlement_type == PREPAID
    if (code == SUPPLIER_PAYABLES and is_prepaid) or (code in PREPAID_ACCOUNTS and not is_prepaid):
        _refuse(f"Account {code} is not used by {account.name} ({account.settlement_type}).", "wrong_settlement_type")
    return account


def _line(s: Store, row: Dict[str, Any], memo: str) -> Line:
    code = str(row["account"])
    if code in CLOSED_ACCOUNTS:
        _refuse(f"Account {code} can't be written by hand. Use its own screen (for a wallet: an adjustment).",
                "account_not_allowed")
    line = Line(code, debit=q4(row.get("debit") or 0), credit=q4(row.get("credit") or 0), component=EVENT, memo=memo)
    if code in SUPPLIER_ACCOUNTS:
        account = _supplier_account(s, code, row.get("supplier_account_id"))
        line.supplier_id, line.supplier_account_id = account.supplier_id, account.id
    if code == BANK and row.get("bank_account_id"):
        line.bank_account_id = int(row["bank_account_id"])
    return line


def _reversed_entry_id(s: Store, reverses_id: Optional[int]) -> Optional[int]:
    """The journal entry a reversal undoes; refuses when it was never posted or is already reversed."""
    if not reverses_id:
        return None
    entry_id = s.scalar("SELECT journal_entry_id FROM fin_manual_journals WHERE id = :id" + s.lock(), id=reverses_id)
    if not entry_id:
        _refuse("The journal to reverse was never posted.", "not_posted")
    if s.scalar("SELECT id FROM fin_journal_entries WHERE reversal_of_id = :id", id=entry_id):
        _refuse("This journal is already reversed.", "already_reversed")
    return int(entry_id)


def post(manual_journal_id: int, approval_request_id: Optional[int], ctx: Context,
         store: Optional[Store] = None) -> Dict[str, Any]:
    """Posts an approved manual journal, once."""
    def run(s: Store) -> Dict[str, Any]:
        key = f"{EVENT}:{manual_journal_id}"
        done = journal.find(s, key)
        if done:
            return {"status": "already_posted", "entry_no": done.entry_no}
        approvals.require(s, approval_request_id, EVENT, "A manual journal needs its approval.")
        m = s.row("SELECT * FROM fin_manual_journals WHERE id = :id" + s.lock(), id=manual_journal_id)
        if not m:
            raise WalletError(f"Manual journal {manual_journal_id} does not exist", code="no_manual_journal", http_status=404)

        rows = json.loads(m["lines"]) if isinstance(m["lines"], (str, bytes)) else m["lines"]
        lines: List[Line] = [_line(s, row, m["description"]) for row in rows]
        posted = journal.post(s, Entry(
            event_type=EVENT, idempotency_key=key, lines=lines, description=m["description"],
            reversal_of_id=_reversed_entry_id(s, m["reverses_id"]), source_type=MODEL, source_id=m["id"], context=ctx,
            meta={"reference": m["reference"]} if m["reference"] else None))
        s.update("fin_manual_journals", m["id"], {"journal_entry_id": posted.entry_id, "updated_at": s.now()})
        return {"status": "posted", "entry_no": posted.entry_no}
    return in_transaction(store, run, ctx)
