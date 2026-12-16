"""
Nightly checks of the books (OTA Finance Blueprint, section 16). Read-only; anything found is returned
(and logged as critical by the job) for the accounts head and engineering on-call.

  unbalanced        an entry whose debits ≠ credits (should be impossible — post() refuses them)
  wallet_mismatch   a wallet whose cached balance ≠ the total of its 2100 lines
  supplier_mismatch a supplier account whose cached balance ≠ the total of its 2200 / 1300 lines
  chain_broken      the first entry whose hash doesn't match its content (an edited or deleted entry)
"""

from typing import Any, Dict, List, Optional

from app.helpers.finance.journal import LINE_FIELDS, entry_hash
from app.helpers.finance.money import D, q4
from app.helpers.finance.store import Store, finance_transaction

CHAIN_BATCH = 2000


def verify(store: Optional[Store] = None) -> Dict[str, Any]:
    if store is None:
        with finance_transaction() as s:
            return verify(s)
    s = store
    report: Dict[str, Any] = {"unbalanced": [], "wallet_mismatch": [], "supplier_mismatch": [], "chain_broken": None}

    for r in s.rows("SELECT e.entry_no, SUM(l.debit) AS dr, SUM(l.credit) AS cr FROM fin_journal_entries e "
                    "JOIN fin_journal_lines l ON l.entry_id = e.id GROUP BY e.id, e.entry_no "
                    "HAVING SUM(l.debit) <> SUM(l.credit)"):
        if q4(r["dr"]) != q4(r["cr"]):
            report["unbalanced"].append({"entry_no": r["entry_no"], "debit": str(q4(r["dr"])), "credit": str(q4(r["cr"]))})

    for r in s.rows("SELECT w.id, w.balance, (SELECT COALESCE(SUM(l.credit), 0) - COALESCE(SUM(l.debit), 0) "
                    "  FROM fin_journal_lines l JOIN fin_accounts a ON a.id = l.account_id "
                    "  WHERE l.wallet_id = w.id AND a.code = '2100') AS ledger "
                    "FROM fin_wallets w WHERE w.deleted_at IS NULL"):
        if q4(r["balance"]) != q4(r["ledger"]):
            report["wallet_mismatch"].append({"wallet_id": r["id"], "cached": str(q4(r["balance"])), "journal": str(q4(r["ledger"]))})

    for r in s.rows("SELECT sa.id, sa.name, sa.balance, "
                    " (SELECT COALESCE(SUM(CASE WHEN a.code = '2200' THEN l.credit - l.debit "
                    "                           WHEN a.code = '1300' THEN l.debit - l.credit ELSE 0 END), 0) "
                    "    FROM fin_journal_lines l JOIN fin_accounts a ON a.id = l.account_id "
                    "    JOIN fin_journal_entries e ON e.id = l.entry_id "
                    "   WHERE l.supplier_account_id = sa.id AND e.ledger = 'platform') AS ledger "
                    "FROM fin_supplier_accounts sa WHERE sa.deleted_at IS NULL"):
        if q4(r["balance"]) != q4(r["ledger"]):
            report["supplier_mismatch"].append({"supplier_account": r["name"], "cached": str(q4(r["balance"])),
                                                "journal": str(q4(r["ledger"]))})

    report["chain_broken"] = _first_broken_link(s)
    report["ok"] = not (report["unbalanced"] or report["wallet_mismatch"] or report["supplier_mismatch"]
                        or report["chain_broken"])
    return report


def _first_broken_link(s: Store, batch: int = CHAIN_BATCH) -> Optional[str]:
    """Walks the hash chain in id order, `batch` entries at a time (memory stays flat as the journal grows)."""
    prev, after = None, 0
    while True:
        entries = s.rows("SELECT id, entry_no, idempotency_key, event_type, total, hash, prev_hash FROM fin_journal_entries "
                         "WHERE id > :after AND hash IS NOT NULL ORDER BY id LIMIT :n", after=after, n=batch)
        if not entries:
            return None
        lines: Dict[int, List[Dict[str, Any]]] = {}
        for r in s.rows("SELECT l.entry_id, a.code AS account, l.debit, l.credit, l.agency_id, l.wallet_id, l.supplier_id, "
                        "l.supplier_account_id, l.bank_account_id, l.ticket_id FROM fin_journal_lines l JOIN fin_accounts a ON a.id = l.account_id "
                        "WHERE l.entry_id BETWEEN :lo AND :hi ORDER BY l.entry_id, l.line_no",
                        lo=entries[0]["id"], hi=entries[-1]["id"]):
            lines.setdefault(int(r["entry_id"]), []).append(
                {f: (D(r[f]) if f in ("debit", "credit") else r[f]) for f in LINE_FIELDS})
        for e in entries:
            expected = entry_hash(prev, e["entry_no"], e["idempotency_key"], e["event_type"], e["total"],
                                  lines.get(int(e["id"]), []))
            if e["prev_hash"] != prev or e["hash"] != expected:
                return e["entry_no"]
            prev = e["hash"]
        after = int(entries[-1]["id"])
