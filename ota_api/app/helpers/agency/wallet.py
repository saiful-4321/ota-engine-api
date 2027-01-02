"""
app/helpers/agency/wallet.py

The agency's own wallet in the agent portal: its statement, and the deposits it reports. A sub agency has its own
wallet, so nobody sees another agency's here.

A reported deposit waits in fin_portal_deposits. The back office takes it from there every minute
(finance:take-portal-deposits), checks it by its own rules and sends it for approval as a limit request.
"""

import base64
import datetime
import re
from decimal import Decimal
from typing import Any, Dict, Optional

from app.helpers.agency import contact
from app.helpers.finance import audit, settings
from app.helpers.finance.journal import Context
from app.helpers.finance.store import Store, finance_transaction, new_uuid
from app.helpers.finance.wallets import AGENCY_MODEL
from app.helpers.flight.access import Caller

DEPOSIT_MODEL = "App\\Modules\\Finance\\Models\\FinPortalDeposit"
MAX_SLIP_BYTES = 5 * 1024 * 1024
# Back office FinSetting::DEPOSIT_LIMIT: the largest single deposit (BDT). 0 = no limit
SETTING_DEPOSIT_LIMIT = "deposit_limit"
DEFAULT_DEPOSIT_LIMIT = Decimal("5000000")
SLIP_STARTS = (b"%PDF", b"\xff\xd8\xff", b"\x89PNG")

# The same words as BooksService::TAGS in the back office
TAGS = {"ticket_issue": "Ticket sale", "issue_fee": "Fee", "void_fee": "Fee", "refund_fee": "Fee", "reissue_fee": "Fee",
        "reissue_transfer": "Reissue", "wallet_deposit": "Deposit", "wallet_withdrawal": "Withdrawal",
        "wallet_adjustment": "Adjustment", "loan_disburse": "Loan", "loan_fee": "Fee", "deposit_clearing": "Deposit",
        "deposit_cleared": "Deposit", "pay_later_payment": "Pay later", "hold_capture": "Adjustment", "adm_recover": "ADM",
        "acm_pass_on": "ACM", "reissue_residual_hold": "Residual held", "residual_settlement": "Residual credited",
        "reissue_residual_reversal": "Residual reversed"}


# ── Statement ────────────────────────────────────────────────────────────────

def statement(caller: Caller, first: Optional[datetime.date] = None, last: Optional[datetime.date] = None,
              number: int = 1, size: int = 20) -> Dict[str, Any]:
    """The wallet's movements, newest first, each with the balance after it."""
    with finance_transaction() as store:
        source = "FROM fin_journal_lines l JOIN fin_journal_entries e ON e.id = l.entry_id"
        own = "WHERE l.wallet_id = :wallet AND l.account_id = :account"
        lines = f"{source} {own}"
        params: Dict[str, Any] = {"wallet": (_wallet(store, caller) or {}).get("id", 0), "account": store.account_id("2100")}
        dates, limits = "", {}
        if first:
            dates, limits["first"] = dates + " AND l.created_at >= :first", first
        if last:
            dates, limits["after"] = dates + " AND l.created_at < :after", last + datetime.timedelta(days=1)

        rows = store.rows(f"SELECT l.id, l.credit, l.debit, l.created_at, e.event_type, e.description, e.entry_no, "
                          f"COALESCE(l.booking_id, e.booking_id) AS booking_id, t.ticket_number, p.first_name, p.last_name "
                          f"{source} LEFT JOIN at_flight_tickets t ON t.id = l.ticket_id "
                          f"LEFT JOIN at_booking_passengers p ON p.id = COALESCE(l.passenger_id, t.passenger_id) {own}{dates} "
                          f"ORDER BY l.id DESC LIMIT :size OFFSET :skip", **params, **limits, size=size, skip=(number - 1) * size)
        balance = _balance_after(store, lines, params, rows[0]["id"]) if rows else Decimal(0)
        shown = []
        for row in rows:
            added, taken = Decimal(str(row["credit"])), Decimal(str(row["debit"]))
            shown.append({"entry_no": row["entry_no"], "at": row["created_at"], "description": row["description"],
                          "kind": TAGS.get(row["event_type"]) or str(row["event_type"]).replace("_", " ").capitalize(),
                          "added": f"{added:.2f}", "taken": f"{taken:.2f}", "balance": f"{balance:.2f}",
                          "booking_id": row["booking_id"], "ticket_number": row["ticket_number"],
                          "passenger": f"{row['first_name'] or ''} {row['last_name'] or ''}".strip()})
            balance -= added - taken
        return {"lines": shown, "total": int(store.scalar(f"SELECT COUNT(*) {lines}{dates}", **params, **limits)),
                "page": number, "per_page": size}


def _balance_after(store: Store, lines: str, params: Dict[str, Any], line_id: int) -> Decimal:
    return Decimal(str(store.scalar(f"SELECT COALESCE(SUM(l.credit), 0) - COALESCE(SUM(l.debit), 0) {lines} AND l.id <= :line",
                                    **params, line=line_id)))


# ── Deposits ─────────────────────────────────────────────────────────────────

def deposits(caller: Caller, number: int = 1, size: int = 20) -> Dict[str, Any]:
    """Every deposit request of the agency, wherever it was entered."""
    source = (
        "FROM (SELECT uuid, NULL AS number, requested_amount, NULL AS approved_amount, method, bank_account, reference, "
        "deposit_date, status, answer, created_at FROM fin_portal_deposits WHERE agency_id = :agency AND status <> 'taken' "
        "UNION ALL SELECT r.uuid, r.number, r.requested_amount, r.approved_amount, r.method, r.bank_account, r.reference, "
        "r.deposit_date, r.status, CASE WHEN r.status = 'rejected' THEN (SELECT v.remark FROM fin_limit_request_events v "
        "WHERE v.limit_request_id = r.id AND v.to_status = 'rejected' ORDER BY v.id DESC LIMIT 1) END, r.created_at "
        "FROM fin_limit_requests r WHERE r.agency_id = :agency AND r.type = 'deposit_in_clearing') d")
    with finance_transaction() as store:
        rows = store.rows(f"SELECT * {source} ORDER BY created_at DESC, uuid LIMIT :size OFFSET :skip",
                          agency=caller.agency_id, size=size, skip=(number - 1) * size)
        for row in rows:
            for key in ("requested_amount", "approved_amount"):
                row[key] = None if row[key] is None else f"{row[key]:.2f}"
        return {"deposits": rows, "total": int(store.scalar(f"SELECT COUNT(*) {source}", agency=caller.agency_id)),
                "page": number, "per_page": size}


def deposit_limit(store: Store) -> Optional[Decimal]:
    """The largest single deposit, None when there is no limit."""
    limit = settings.amount(store, SETTING_DEPOSIT_LIMIT, DEFAULT_DEPOSIT_LIMIT)
    return limit if limit > 0 else None


def how_to_pay() -> Dict[str, Any]:
    """What the deposit form shows: our accounts and the largest deposit it takes."""
    with finance_transaction() as store:
        limit = deposit_limit(store)
    return {"bank_accounts": contact.bank_accounts(), "deposit_limit": None if limit is None else f"{limit:.2f}"}


def report_deposit(caller: Caller, deposit: Dict[str, Any], slip_name: str, slip: bytes) -> Dict[str, Any]:
    """Keeps a deposit for the back office. Only what the agency can correct at once is refused here."""
    _assert_slip(slip)
    if not re.search(r"\w", deposit["reference"].replace("_", "")):
        raise ValueError("Write the reference or cheque number of the payment.")
    with finance_transaction() as store:
        if deposit["deposit_date"] > store.now().date():
            raise ValueError("The deposit date can't be in the future.")
        limit = deposit_limit(store)
        if limit is not None and deposit["requested_amount"] > limit:
            raise ValueError(f"One deposit can be up to BDT {limit:,.2f}. Please contact us for a larger one.")
        wallet = _wallet(store, caller, lock=True)      # two clicks: the second waits, then finds the first
        if not wallet or wallet["is_frozen"]:
            raise ValueError("Your wallet can't take a deposit now. Please contact us.")
        if store.scalar("SELECT COUNT(*) FROM fin_portal_deposits WHERE agency_id = :agency AND reference = :reference "
                        "AND status = 'waiting'", agency=caller.agency_id, reference=deposit["reference"]):
            raise ValueError("You already sent this deposit.")
        now, uuid = store.now(), new_uuid()
        deposit_id = store.insert("fin_portal_deposits", {
            **deposit, "requested_amount": f"{deposit['requested_amount']:.2f}", "uuid": uuid, "agency_id": caller.agency_id, "user_id": int(caller.user_id), "slip_name": slip_name[-150:],
            "slip": base64.b64encode(slip).decode(), "status": "waiting", "created_at": now, "updated_at": now})
        audit.record(store, audit.CREATED, DEPOSIT_MODEL, deposit_id, "The agency reported a deposit in the agent portal",
                     {"requested_amount": str(deposit["requested_amount"]), "reference": deposit["reference"]},
                     Context.from_caller(caller, channel="agent_portal"))
        return {"uuid": uuid, "status": "waiting"}


def _assert_slip(slip: bytes) -> None:
    if len(slip) > MAX_SLIP_BYTES:
        raise ValueError("The deposit slip is larger than 5 MB.")
    if not slip.startswith(SLIP_STARTS):
        raise ValueError("The deposit slip must be a JPG, PNG or PDF file.")


def _wallet(store: Store, caller: Caller, lock: bool = False) -> Optional[Dict[str, Any]]:
    return store.row("SELECT id, is_frozen FROM fin_wallets WHERE payable_type = :model AND payable_id = :id "
                     f"AND deleted_at IS NULL{store.lock() if lock else ''}", model=AGENCY_MODEL, id=caller.agency_id)
