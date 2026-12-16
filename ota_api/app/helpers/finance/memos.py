"""
Airline debit / credit memos — the ADM / ACM register (fin_memos), money side.

  memo_record   ADM: Dr 5200 ADM losses / Cr 2200 supplier payable   (the airline charges us)
                ACM: Dr 2200 supplier payable / Cr 4110 incentive income (the airline credits us)
                A prepaid account has no payable: its deposit (1300) is drawn or credited instead.
  memo_settle   decided after review, with an approval:
                ADM recover   Dr 2100 agency wallet / Cr 5200            (debit note to the agency)
                ADM absorb    no entry — the loss stays on 5200
                ACM pass_on   Dr 4110 / Cr 2100 agency wallet            (credit note to the agency)
                ACM keep      no entry
"""

from typing import Any, Dict, Optional

from app.helpers.finance import approvals, journal, suppliers
from app.helpers.finance.journal import Context, Document, Entry, Line, wallet_lines
from app.helpers.finance.money import q4
from app.helpers.finance.store import Store, agency_name, in_transaction
from app.helpers.finance.wallets import TX_PAYMENT, TX_REFUND, WalletError, for_agency, move

ADM_LOSSES, INCENTIVE_INCOME = "5200", "4110"
MEMO_MODEL = "App\\Modules\\Finance\\Models\\FinMemo"


def _memo(s: Store, memo_id: int) -> Dict[str, Any]:
    row = s.row("SELECT * FROM fin_memos WHERE id = :id" + s.lock(), id=memo_id)
    if not row:
        raise WalletError(f"Memo {memo_id} does not exist", code="no_memo", http_status=404)
    return row


def record(memo_id: int, ctx: Context, store: Optional[Store] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        key = f"memo_record:{memo_id}"
        done = journal.find(s, key)
        if done:
            return {"status": "already_posted", "entry_no": done.entry_no}
        m = _memo(s, memo_id)
        acct = suppliers.get(s, int(m["supplier_account_id"]), lock=True)
        if not acct:
            raise WalletError("The memo's supplier account does not exist.", code="no_supplier_account", http_status=404)
        amt = q4(m["amount"])
        if amt <= 0:
            raise WalletError("A memo amount must be positive.", code="bad_amount")
        common = dict(supplier_id=acct.supplier_id, supplier_account_id=acct.id, component=m["memo_type"],
                      memo=f"{m['memo_type'].upper()} {m['memo_no']}: {m['reason']}"[:255])
        if m["memo_type"] == "adm":
            lines = [Line(ADM_LOSSES, debit=amt, **common), Line(acct.cost_account, credit=amt, **common)]
        else:
            lines = [Line(acct.cost_account, debit=amt, **common), Line(INCENTIVE_INCOME, credit=amt, **common)]
        posted = journal.post(s, Entry(event_type=f"{m['memo_type']}_record", idempotency_key=key, lines=lines,
                                       booking_id=m["booking_id"], description=f"{m['memo_type'].upper()} {m['memo_no']} — {acct.name}",
                                       source_type=MEMO_MODEL, source_id=m["id"], context=ctx))
        s.update("fin_memos", m["id"], {"journal_entry_id": posted.entry_id, "updated_at": s.now()})
        return {"status": "recorded", "entry_no": posted.entry_no}
    return in_transaction(store, run, ctx)


def settle(memo_id: int, decision: str, approval_request_id: Optional[int], ctx: Context,
           store: Optional[Store] = None) -> Dict[str, Any]:
    def run(s: Store) -> Dict[str, Any]:
        m = _memo(s, memo_id)
        if not m["journal_entry_id"]:
            raise WalletError("Record the memo before settling it.", code="memo_not_recorded", http_status=409)
        if m["status"] not in ("recorded", "disputed"):
            return {"status": "already_settled", "decision": m["status"]}
        valid = {"adm": ("recover", "absorb"), "acm": ("pass_on", "keep")}[m["memo_type"]]
        if decision not in valid:
            raise WalletError(f"A {m['memo_type'].upper()} can be settled by {' or '.join(valid)}.", code="bad_decision")
        new_status = {"recover": "recovered", "absorb": "absorbed", "pass_on": "passed_on", "keep": "absorbed"}[decision]
        entry_id = None
        if decision in ("recover", "pass_on"):
            approvals.require(s, approval_request_id, "memo_settlement",
                              "Charging or crediting the agency needs an approval.")
            if not m["agency_id"]:
                raise WalletError("Name the agency on the memo before charging or crediting it.", code="no_agency")
            wallet = for_agency(s, int(m["agency_id"]))
            if wallet is None:
                raise WalletError("The agency has no wallet.", code="no_wallet")
            amt = q4(m["amount"])
            label = f"{m['memo_type'].upper()} {m['memo_no']}"
            name = agency_name(s, int(m["agency_id"]))
            if decision == "recover":
                lines = wallet_lines(m["agency_id"], wallet.id, -amt, ADM_LOSSES, label, "adm")
                move(s, wallet.id, -amt, TX_PAYMENT, f"{label} recovered", name, ref_type=MEMO_MODEL, ref_id=m["id"],
                     allow_overdraft=True)
                doc = Document("debit_note", m["agency_id"], amt, booking_id=m["booking_id"])
            else:
                lines = wallet_lines(m["agency_id"], wallet.id, amt, INCENTIVE_INCOME, label, "acm")
                move(s, wallet.id, amt, TX_REFUND, f"{label} passed on", name, ref_type=MEMO_MODEL, ref_id=m["id"])
                doc = Document("credit_note", m["agency_id"], amt, booking_id=m["booking_id"])
            posted = journal.post(s, Entry(event_type=f"{m['memo_type']}_{decision}", idempotency_key=f"memo_settle:{memo_id}",
                                           lines=lines, booking_id=m["booking_id"], description=f"{label} — {decision.replace('_', ' ')}",
                                           source_type=MEMO_MODEL, source_id=m["id"], context=ctx, document=doc))
            entry_id = posted.entry_id
        s.update("fin_memos", m["id"], {"status": new_status, "settlement_entry_id": entry_id, "updated_at": s.now()})
        return {"status": new_status}
    return in_transaction(store, run, ctx)
