"""
Nightly checks of the books (OTA Finance Blueprint, section 16). Read-only; anything found is returned
(and logged as critical by the job) for the accounts head and engineering on-call.

  unbalanced        an entry whose debits ≠ credits (should be impossible — post() refuses them)
  wallet_mismatch   a wallet whose cached balance ≠ the total of its 2100 lines
  supplier_mismatch a supplier account whose cached balance ≠ the total of its 2200 / 1300 lines
  chain_broken      the first entry whose hash doesn't match its content (an edited or deleted entry), or the
                    last journal number of a year when that entry is gone (the newest entries deleted)
"""

from typing import Any, Dict, List, Optional

from app.helpers.finance.journal import DOC_PREFIX, HEADER_FIELDS, LINE_FIELDS, entry_hash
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

    report["chain_broken"] = _first_broken_link(s) or _missing_last_entry(s)
    report["ok"] = not (report["unbalanced"] or report["wallet_mismatch"] or report["supplier_mismatch"]
                        or report["chain_broken"])
    return report


def _first_broken_link(s: Store, batch: int = CHAIN_BATCH) -> Optional[str]:
    """
    Walks the hash chain in id order, `batch` entries at a time (memory stays flat as the journal grows).
    Entries from before the chain began have no hash; after it began, a missing hash is a break too.
    """
    prev, after = None, 0
    while True:
        entries = s.rows("SELECT id, entry_no, idempotency_key, event_type, total, hash, prev_hash, "
                         f"{', '.join(HEADER_FIELDS)} FROM fin_journal_entries "
                         "WHERE id > :after ORDER BY id LIMIT :n", after=after, n=batch)
        if not entries:
            return None
        lines = _lines_of(s, entries[0]["id"], entries[-1]["id"])
        for e in entries:
            if e["hash"] is None and prev is None:
                continue
            if e["prev_hash"] != prev or not _hash_matches(e, prev, lines.get(int(e["id"]), [])):
                return e["entry_no"]
            prev = e["hash"]
        after = int(entries[-1]["id"])


def _lines_of(s: Store, first_id: int, last_id: int) -> Dict[int, List[Dict[str, Any]]]:
    lines: Dict[int, List[Dict[str, Any]]] = {}
    for r in s.rows("SELECT l.entry_id, a.code AS account, l.debit, l.credit, l.agency_id, l.wallet_id, l.supplier_id, "
                    "l.supplier_account_id, l.bank_account_id, l.ticket_id FROM fin_journal_lines l "
                    "JOIN fin_accounts a ON a.id = l.account_id "
                    "WHERE l.entry_id BETWEEN :lo AND :hi ORDER BY l.entry_id, l.line_no", lo=first_id, hi=last_id):
        lines.setdefault(int(r["entry_id"]), []).append(
            {f: (D(r[f]) if f in ("debit", "credit") else r[f]) for f in LINE_FIELDS})
    return lines


def _hash_matches(e: Dict[str, Any], prev: Optional[str], lines: List[Dict[str, Any]]) -> bool:
    """The entry's hash, with its date and books (entries since 22 Dec 2026) or without (older entries)."""
    args = (prev, e["entry_no"], e["idempotency_key"], e["event_type"], e["total"], lines)
    header = {f: e[f] for f in HEADER_FIELDS}
    return e["hash"] in (entry_hash(*args, header), entry_hash(*args))


def _missing_last_entry(s: Store) -> Optional[str]:
    """Journal numbers have no gaps, so the last number given out each year must still be in the journal."""
    prefix, width = DOC_PREFIX["journal"]
    for seq in s.rows("SELECT fiscal_year, next_no FROM fin_document_sequences WHERE doc_type = 'journal' AND next_no > 1"):
        last = f"{prefix}-{seq['fiscal_year']}-{int(seq['next_no']) - 1:0{width}d}"
        if s.scalar("SELECT COUNT(*) FROM fin_journal_entries WHERE entry_no = :n", n=last) == 0:
            return last
    return None
