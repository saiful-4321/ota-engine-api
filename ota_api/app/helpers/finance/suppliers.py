"""
Supplier accounts: who we actually settle a ticket with (fin_supplier_accounts — supplier × ticketing
PCC × settlement type). The booking's supplier and ticketing PCC pick the account, falling back to the
supplier's default account.

  bsp      issue credits 2200 supplier payable; voids / refunds reduce it; remitted per BSP period
  prepaid  issue draws down 1300 supplier deposit and is refused when the deposit is short;
           a refund is owed back by the airline (1310 refund receivable) until it lands in the deposit
  credit   issue credits 2200 and is refused when the payable would pass the credit limit

`balance` (payable owed, or deposit left) is a cached total of the account's journal lines; journal.post
keeps it in step in the same transaction.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Optional

from app.helpers.finance.money import D, q4
from app.helpers.finance.store import Store
from app.helpers.finance.wallets import WalletError

BSP, PREPAID, CREDIT = "bsp", "prepaid", "credit"

SUPPLIER_PAYABLES = "2200"
SUPPLIER_DEPOSITS = "1300"
REFUND_RECEIVABLE = "1310"

# Which accounts move the cached balance, and in which direction (+1: debit raises it)
BALANCE_ACCOUNTS = {SUPPLIER_PAYABLES: -1, SUPPLIER_DEPOSITS: +1}


@dataclass
class SupplierAccount:
    id: int
    supplier_id: int
    name: str
    settlement_type: str
    currency: str
    balance: Decimal
    credit_limit: Decimal

    @classmethod
    def from_row(cls, r: Dict[str, Any]) -> "SupplierAccount":
        return cls(id=int(r["id"]), supplier_id=int(r["supplier_id"]), name=r["name"],
                   settlement_type=r["settlement_type"], currency=(r["currency_code"] or "BDT").upper(),
                   balance=D(r["balance"]), credit_limit=D(r["credit_limit"]))

    @property
    def cost_account(self) -> str:
        """Where an issued ticket's supplier cost is credited."""
        return SUPPLIER_DEPOSITS if self.settlement_type == PREPAID else SUPPLIER_PAYABLES

    @property
    def refund_account(self) -> str:
        """Where a supplier refund is debited until it is settled."""
        return REFUND_RECEIVABLE if self.settlement_type == PREPAID else SUPPLIER_PAYABLES


_COLUMNS = "id, supplier_id, name, settlement_type, currency_code, balance, credit_limit"


def get(store: Store, account_id: int, lock: bool = False) -> Optional[SupplierAccount]:
    row = store.row(f"SELECT {_COLUMNS} FROM fin_supplier_accounts WHERE id = :id AND deleted_at IS NULL"
                    + (store.lock() if lock else ""), id=account_id)
    return SupplierAccount.from_row(row) if row else None


def booking_supplier_id(store: Store, booking: Dict[str, Any]) -> Optional[int]:
    if booking.get("supplier_id"):
        return int(booking["supplier_id"])
    if booking.get("gds_source"):
        found = store.scalar("SELECT id FROM suppliers WHERE code = :c AND deleted_at IS NULL", c=booking["gds_source"])
        return int(found) if found else None
    return None


def for_booking(store: Store, booking: Dict[str, Any]) -> Optional[SupplierAccount]:
    """The account for the booking's supplier and ticketing PCC, else the supplier's default account."""
    supplier_id = booking_supplier_id(store, booking)
    if not supplier_id:
        return None
    base = (f"SELECT {_COLUMNS} FROM fin_supplier_accounts "
            "WHERE supplier_id = :s AND is_active = 1 AND deleted_at IS NULL")
    row = None
    if booking.get("pcc"):
        row = store.row(base + " AND pcc = :p", s=supplier_id, p=str(booking["pcc"]).strip())
    if row is None:
        row = store.row(base + " AND is_default = 1 ORDER BY id LIMIT 1", s=supplier_id)
    return SupplierAccount.from_row(row) if row else None


def require_for_booking(store: Store, booking: Dict[str, Any]) -> SupplierAccount:
    """for_booking(), refusing when there is none: without an account nobody knows whom the ticket is owed to."""
    account = for_booking(store, booking)
    if account is None:
        name = store.scalar("SELECT name FROM suppliers WHERE id = :id", id=booking_supplier_id(store, booking))
        raise WalletError(
            f"{name or 'The supplier'} has no active default account, so PNR {booking['pnr_code']} can't be ticketed. "
            "Add or activate one in Finance → Supplier Accounts.",
            code="no_supplier_account", http_status=409)
    return account


def assert_can_issue(store: Store, account: SupplierAccount, amount_bdt: Decimal, label: str) -> None:
    """Refuses before the supplier is called when a prepaid deposit is short or a credit line is full."""
    acct = get(store, account.id, lock=True) or account
    amount = q4(amount_bdt)
    if acct.settlement_type == PREPAID and acct.balance < amount:
        raise WalletError(
            f"The {acct.name} deposit has {acct.balance} {acct.currency} left; {label} needs {amount}. "
            "Top up the supplier deposit before issuing.",
            code="supplier_deposit_short", http_status=409,
            details={"supplier_account": acct.name, "available": str(acct.balance), "required": str(amount)})
    if acct.settlement_type == CREDIT and acct.credit_limit > 0 and acct.balance + amount > acct.credit_limit:
        raise WalletError(
            f"{acct.name} credit line is full: {acct.balance} of {acct.credit_limit} {acct.currency} used; "
            f"{label} needs {amount}. Pay the supplier or raise the line before issuing.",
            code="supplier_credit_exceeded", http_status=409,
            details={"supplier_account": acct.name, "used": str(acct.balance), "limit": str(acct.credit_limit),
                     "required": str(amount)})


def apply_line(store: Store, supplier_account_id: int, account_code: str, debit: Decimal, credit: Decimal) -> None:
    """Keeps the cached balance in step with a posted line (called by journal.post)."""
    sign = BALANCE_ACCOUNTS.get(account_code)
    if sign is None:
        return
    delta = q4((debit - credit) * sign)
    if delta == 0:
        return
    row = store.row("SELECT id, balance FROM fin_supplier_accounts WHERE id = :id" + store.lock(), id=supplier_account_id)
    if row:
        store.update("fin_supplier_accounts", row["id"], {"balance": str(q4(D(row["balance"]) + delta)),
                                                          "updated_at": store.now()})
