"""
The double-entry journal (OTA Finance Blueprint, sections 04–05).

`post()` writes one balanced entry and, optionally, its document. It is the only code that writes
fin_journal_entries / fin_journal_lines / fin_documents.

  * balanced     Σ debit = Σ credit (BDT, 4 dp) or the entry is refused
  * append only  nothing is ever updated or deleted; a correction is a reversal entry
  * idempotent   a second post with the same idempotency_key returns the first entry
  * numbered     JE-2026-000001 per year, documents INV-2026-00001 etc., gap-free: the number is
                 taken from fin_document_sequences under a row lock in the same transaction, and the
                 journal sequence lock also serialises the idempotency check
"""

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional

from app.helpers.finance import audit, bank_accounts, suppliers
from app.helpers.finance.money import BASE_CURRENCY, ZERO, q4, s4
from app.helpers.finance.store import Store, new_uuid
from app.helpers.finance.wallets import WalletError

# Chart of accounts codes (back office FinAccountSeeder)
AGENCY_WALLETS = "2100"
SUPPLIER_PAYABLES = "2200"
TAXES_PAYABLE = "2400"
COMMISSION_INCOME = "4100"
MARKUP_INCOME = "4200"
SERVICE_FEES = "4300"
SUB_AGENT_SALES = "4900"
AGENCY_DISCOUNTS = "5100"
ROUNDING = "5900"

LEDGER_PLATFORM = "platform"
LEDGER_SUB = "sub"

DOC_PREFIX = {
    "journal": ("JE", 6),
    "invoice": ("INV", 5),
    "credit_note": ("CN", 5),
    "debit_note": ("DN", 5),
    "receipt": ("RC", 5),
    "payment_voucher": ("PV", 5),
    "loan_note": ("LN", 5),
}


class UnbalancedEntryError(ValueError):
    pass


@dataclass
class Line:
    account: str
    debit: Decimal = ZERO
    credit: Decimal = ZERO
    agency_id: Optional[int] = None
    wallet_id: Optional[int] = None
    supplier_id: Optional[int] = None
    supplier_account_id: Optional[int] = None
    bank_account_id: Optional[int] = None
    booking_id: Optional[int] = None
    ticket_id: Optional[int] = None
    passenger_id: Optional[int] = None
    component: Optional[str] = None
    memo: Optional[str] = None
    original_amount: Optional[Decimal] = None
    original_currency: Optional[str] = None
    fx_rate: Optional[Decimal] = None


@dataclass
class Context:
    """Who caused the posting (stored on the entry for the audit trail)."""
    actor_id: Optional[int] = None
    acting_agency_id: Optional[int] = None
    channel: Optional[str] = None
    request_id: Optional[str] = None
    policy_version: Optional[str] = None

    @classmethod
    def from_caller(cls, caller: Any, channel: Optional[str] = None) -> "Context":
        actor = getattr(caller, "user_id", None)
        return cls(actor_id=int(actor) if actor is not None and str(actor).isdigit() else None,
                   acting_agency_id=getattr(caller, "agency_id", None), channel=channel)

    def to_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in vars(self).items() if v is not None}

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "Context":
        return cls(**(data or {}))


@dataclass
class Document:
    doc_type: str
    agency_id: Optional[int]
    total: Decimal
    booking_id: Optional[int] = None
    ticket_id: Optional[int] = None
    lines: Optional[List[Dict[str, Any]]] = None


@dataclass
class Entry:
    event_type: str
    idempotency_key: str
    lines: List[Line]
    description: Optional[str] = None
    booking_id: Optional[int] = None
    ticket_id: Optional[int] = None
    ledger: str = LEDGER_PLATFORM
    ledger_agency_id: Optional[int] = None
    reversal_of_id: Optional[int] = None
    source_type: Optional[str] = None
    source_id: Optional[int] = None
    context: Context = field(default_factory=Context)
    meta: Optional[Dict[str, Any]] = None
    document: Optional[Document] = None


@dataclass
class Posted:
    entry_id: int
    entry_no: str
    doc_no: Optional[str]
    created: bool


def next_number(store: Store, doc_type: str, year: int) -> str:
    """The next gap-free number for a document type, under a row lock held until commit."""
    prefix, width = DOC_PREFIX[doc_type]
    sql = "SELECT id, next_no FROM fin_document_sequences WHERE doc_type = :t AND fiscal_year = :y" + store.lock()
    seq = store.row(sql, t=doc_type, y=year)
    if seq is None:
        now = store.now()
        store.insert("fin_document_sequences",
                     {"doc_type": doc_type, "fiscal_year": year, "next_no": 1, "created_at": now, "updated_at": now})
        seq = store.row(sql, t=doc_type, y=year)
    number = int(seq["next_no"])
    store.update("fin_document_sequences", seq["id"], {"next_no": number + 1, "updated_at": store.now()})
    return f"{prefix}-{year}-{number:0{width}d}"


def find(store: Store, idempotency_key: str) -> Optional[Posted]:
    found = store.row(
        "SELECT e.id, e.entry_no, d.doc_no FROM fin_journal_entries e "
        "LEFT JOIN fin_documents d ON d.entry_id = e.id WHERE e.idempotency_key = :k", k=idempotency_key)
    if not found:
        return None
    return Posted(entry_id=int(found["id"]), entry_no=found["entry_no"], doc_no=found["doc_no"], created=False)


def validate(entry: Entry) -> Decimal:
    if not entry.lines:
        raise UnbalancedEntryError(f"{entry.event_type}: an entry needs at least one line")
    debit = credit = ZERO
    for line in entry.lines:
        d, c = q4(line.debit), q4(line.credit)
        if d < 0 or c < 0 or (d > 0 and c > 0) or (d == 0 and c == 0):
            raise UnbalancedEntryError(
                f"{entry.event_type}: each line needs one positive side (account {line.account}: Dr {d} Cr {c})")
        debit += d
        credit += c
    if debit != credit:
        raise UnbalancedEntryError(f"{entry.event_type}: debits {debit} ≠ credits {credit}")
    return debit


def assert_period_open(store: Store, when) -> None:
    """A closed month is locked: nothing can be posted into it (reports for it never change)."""
    period = when.strftime("%Y-%m")
    if store.scalar("SELECT status FROM fin_periods WHERE period = :p", p=period) == "closed":
        raise WalletError(f"The accounting period {period} is closed. Reopen it in Finance → Periods before posting.",
                          code="period_closed", http_status=409)


def wallet_lines(agency_id: Optional[int], wallet_id: int, amount: Any, counter: str, memo: str,
                 component: str, bank_account_id: Optional[int] = None) -> List[Line]:
    """+amount credits the wallet (Dr counter / Cr 2100), −amount debits it (Dr 2100 / Cr counter)."""
    amt = abs(q4(amount))
    wallet_side = dict(agency_id=agency_id, wallet_id=wallet_id, component=component, memo=memo)
    counter_side = dict(agency_id=agency_id, bank_account_id=bank_account_id, component=component, memo=memo)
    if q4(amount) > 0:
        return [Line(counter, debit=amt, **counter_side),
                Line(AGENCY_WALLETS, credit=amt, **wallet_side)]
    return [Line(AGENCY_WALLETS, debit=amt, **wallet_side),
            Line(counter, credit=amt, **counter_side)]


HASH_FIELDS = ("account", "debit", "credit", "agency_id", "wallet_id", "supplier_id", "supplier_account_id", "ticket_id")
# Added later: hashed only when set, so the hashes of older entries stay valid
LATER_HASH_FIELDS = ("bank_account_id",)
LINE_FIELDS = HASH_FIELDS + LATER_HASH_FIELDS
# Entry fields hashed since 22 December 2026: older entries were hashed without them and still verify
HEADER_FIELDS = ("accounting_date", "ledger", "ledger_agency_id", "booking_id")


def entry_hash(prev_hash: Optional[str], entry_no: str, key: str, event_type: str, total: Any,
               lines: List[Dict[str, Any]], header: Optional[Dict[str, Any]] = None) -> str:
    """
    sha256 over the entry, its lines and the previous entry's hash — any later edit breaks the chain.
    `header` (HEADER_FIELDS) covers the date and the books the entry is in, so they can't be moved either.
    """
    def norm(field: str, value: Any) -> str:
        if field in ("debit", "credit"):
            return s4(value or 0)
        if value is None:
            return ""
        text = str(value).strip()
        return str(int(text)) if text.isdigit() else text

    parts = [prev_hash or "", entry_no, key, event_type, s4(total)]
    for line in lines:
        later = [f"{f}={norm(f, line[f])}" for f in LATER_HASH_FIELDS if line.get(f) is not None]
        parts.append("|".join([norm(f, line[f]) for f in HASH_FIELDS] + later))
    if header is not None:
        parts.append("|".join(f"{f}={norm(f, str(header[f])[:10] if f == 'accounting_date' else header[f])}"
                              for f in HEADER_FIELDS))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def post(store: Store, entry: Entry) -> Posted:
    """Writes the entry (and its document) inside the caller's transaction. Idempotent by key."""
    total = validate(entry)
    now = store.now()
    year = now.year
    assert_period_open(store, now)

    # Taking the journal number first locks the sequence row: concurrent posts queue here,
    # so the idempotency check below can't race.
    entry_no = next_number(store, "journal", year)
    existing = find(store, entry.idempotency_key)
    if existing:
        # Give the number back: the transaction keeps the sequence row locked, so nobody else took it.
        seq = store.row("SELECT id, next_no FROM fin_document_sequences WHERE doc_type = 'journal' AND fiscal_year = :y",
                        y=year)
        store.update("fin_document_sequences", seq["id"], {"next_no": int(seq["next_no"]) - 1})
        return existing

    # A reversal mirrors its entry, even one from before bank accounts were set up or on a closed account
    if entry.ledger == LEDGER_PLATFORM and not entry.reversal_of_id:
        bank_accounts.check(store, [line.bank_account_id for line in entry.lines if line.account == bank_accounts.BANK],
                            only_bank_lines=all(line.account == bank_accounts.BANK for line in entry.lines))

    ctx = entry.context or Context()
    entry_id = store.insert("fin_journal_entries", {
        "uuid": new_uuid(),
        "entry_no": entry_no,
        "ledger": entry.ledger,
        "ledger_agency_id": entry.ledger_agency_id,
        "event_type": entry.event_type,
        "idempotency_key": entry.idempotency_key,
        "accounting_date": now.date(),
        "booking_id": entry.booking_id,
        "ticket_id": entry.ticket_id,
        "source_type": entry.source_type,
        "source_id": entry.source_id,
        "reversal_of_id": entry.reversal_of_id,
        "description": (entry.description or "")[:255] or None,
        "total": s4(total),
        "actor_id": ctx.actor_id,
        "acting_agency_id": ctx.acting_agency_id,
        "channel": ctx.channel,
        "request_id": ctx.request_id,
        "policy_version": ctx.policy_version,
        "meta": json.dumps(entry.meta, default=str) if entry.meta else None,
        "created_at": now,
    })

    for no, line in enumerate(entry.lines, start=1):
        store.insert("fin_journal_lines", {
            "entry_id": entry_id,
            "line_no": no,
            "account_id": store.account_id(line.account),
            "debit": s4(line.debit),
            "credit": s4(line.credit),
            "currency_code": BASE_CURRENCY,
            "original_amount": s4(line.original_amount) if line.original_amount is not None else None,
            "original_currency": line.original_currency,
            "fx_rate": str(line.fx_rate) if line.fx_rate is not None else None,
            "agency_id": line.agency_id,
            "wallet_id": line.wallet_id,
            "supplier_id": line.supplier_id,
            "supplier_account_id": line.supplier_account_id,
            "bank_account_id": line.bank_account_id,
            "booking_id": line.booking_id if line.booking_id is not None else entry.booking_id,
            "ticket_id": line.ticket_id,
            "passenger_id": line.passenger_id,
            "component": line.component,
            "tax_code": None,
            "memo": (line.memo or "")[:255] or None,
            "created_at": now,
        })
        if line.supplier_account_id:
            # Platform books only: the supplier account's cached payable / deposit follows its lines
            if entry.ledger == LEDGER_PLATFORM:
                suppliers.apply_line(store, int(line.supplier_account_id), line.account, q4(line.debit), q4(line.credit))

    # Tamper evidence: chain this entry to the previous one (the journal sequence lock orders them)
    prev = store.scalar("SELECT hash FROM fin_journal_entries WHERE id < :id AND hash IS NOT NULL ORDER BY id DESC LIMIT 1",
                        id=entry_id)
    header = {"accounting_date": now.date(), "ledger": entry.ledger, "ledger_agency_id": entry.ledger_agency_id,
              "booking_id": entry.booking_id}
    digest = entry_hash(prev, entry_no, entry.idempotency_key, entry.event_type, total,
                        [{f: getattr(line, f) for f in LINE_FIELDS} for line in entry.lines], header)
    store.update("fin_journal_entries", entry_id, {"hash": digest, "prev_hash": prev})

    doc_no = None
    if entry.document:
        doc = entry.document
        doc_no = next_number(store, doc.doc_type, year)
        store.insert("fin_documents", {
            "uuid": new_uuid(),
            "doc_type": doc.doc_type,
            "doc_no": doc_no,
            "fiscal_year": year,
            "entry_id": entry_id,
            "agency_id": doc.agency_id,
            "booking_id": doc.booking_id if doc.booking_id is not None else entry.booking_id,
            "ticket_id": doc.ticket_id,
            "currency_code": BASE_CURRENCY,
            "total": s4(doc.total),
            "status": "issued",
            "lines": json.dumps(doc.lines, default=str) if doc.lines else None,
            "issued_at": now,
        })

    audit.record(store, audit.CREATED, audit.ENTRY_MODEL, entry_id, f"{entry_no}: {entry.description or entry.event_type}",
                 {"entry_no": entry_no, "event_type": entry.event_type, "ledger": entry.ledger, "total": s4(total),
                  "booking_id": entry.booking_id, "document": doc_no, "reversal_of_id": entry.reversal_of_id}, ctx)
    return Posted(entry_id=entry_id, entry_no=entry_no, doc_no=doc_no, created=True)
