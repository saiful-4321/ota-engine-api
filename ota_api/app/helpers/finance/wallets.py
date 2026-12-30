"""
Agency wallets: balance (a cached total of the agency's 2100 journal lines), funds on hold and the
credit limit. Available = balance − on hold + credit limit (0 while frozen).

Every balance change also writes the back office's existing `fin_transactions` and `fin_ledger_entries`
rows, so the current wallet screens and statements keep working while the journal becomes the
source of truth.
"""

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Optional

from app.helpers.finance import audit
from app.helpers.finance.money import D, ZERO, q2, q4, s4
from app.helpers.finance.store import Store, new_uuid

AGENCY_MODEL = "App\\Modules\\Agent\\Models\\Agency"

# fin_transactions.type values (back office TransactionTypeEnum)
TX_HOLD, TX_RELEASE, TX_PAYMENT, TX_REFUND, TX_FEE = "Hold", "Release", "Payment", "Refund", "Fee"


class WalletError(Exception):
    def __init__(self, message: str, code: str = "wallet", http_status: int = 422,
                 details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.details = details or {}


class InsufficientFundsError(WalletError):
    def __init__(self, agency_name: str, available: Decimal, required: Decimal, currency: str,
                 agency_id: Optional[int] = None):
        super().__init__(
            f"{agency_name} does not have enough funds: available {available} {currency}, required {required} {currency}.",
            code="insufficient_funds", http_status=402,
            details={"available": str(available), "required": str(required), "currency": currency})
        self.agency_id = agency_id
        self.short = required - available

    def for_agency(self, reader_id: int, next_step: str) -> WalletError:
        """The same refusal for a user of an agency. The balance of another agency is never shown."""
        if self.agency_id != reader_id:
            return WalletError(OTHER_WALLET_SHORT, code=self.code, http_status=self.http_status)
        return WalletError(wallet_short(self.short, next_step), code=self.code, http_status=self.http_status,
                           details={"short": f"{q2(self.short):.2f}"})


OTHER_WALLET_SHORT = ("The other agency of this booking doesn't have enough money in its wallet for this ticket. "
                      "Please call them.")


def wallet_short(short: Decimal, next_step: str) -> str:
    return f"Your wallet is short by BDT {q2(short):,.2f}. Report a deposit, then {next_step}."


@dataclass
class Wallet:
    id: int
    agency_id: Optional[int]
    balance: Decimal
    on_hold: Decimal
    credit_limit: Decimal
    currency: str
    frozen: bool

    @property
    def available(self) -> Decimal:
        if self.frozen:
            return ZERO
        return q4(self.balance - self.on_hold + self.credit_limit)

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "Wallet":
        is_agency = row.get("payable_type") == AGENCY_MODEL and row.get("payable_id")
        return cls(id=int(row["id"]), agency_id=int(row["payable_id"]) if is_agency else None,
                   balance=D(row["balance"]), on_hold=D(row["balance_on_hold"]),
                   credit_limit=D(row["credit_limit"]), currency=(row["currency_code"] or "BDT").upper(),
                   frozen=bool(row["is_frozen"]))


def withdrawable(store: Store, w: Wallet) -> Decimal:
    """
    Cash the agency may take out: its own money only. The credit limit, an unpaid loan and a cheque
    credited before it cleared are our money, so they never count.
    """
    borrowed = store.row(
        "SELECT COALESCE(SUM(CASE WHEN type = 'loan' THEN outstanding ELSE approved_amount END), 0) AS total "
        "FROM fin_limit_requests WHERE wallet_id = :w AND ((type = 'loan' AND status = 'active') "
        "OR (type = 'deposit_in_clearing' AND status = 'credited'))", w=w.id)
    return max(ZERO, q4(w.balance - w.on_hold - D(borrowed["total"])))


_COLUMNS = "id, payable_type, payable_id, balance, balance_on_hold, credit_limit, currency_code, is_frozen"


def for_agency(store: Store, agency_id: int, lock: bool = False) -> Optional[Wallet]:
    row = store.row(
        f"SELECT {_COLUMNS} FROM fin_wallets WHERE payable_type = :t AND payable_id = :a AND deleted_at IS NULL "
        "ORDER BY id LIMIT 1" + (store.lock() if lock else ""), t=AGENCY_MODEL, a=agency_id)
    return Wallet.from_row(row) if row else None


def lock(store: Store, wallet_id: int) -> Wallet:
    row = store.row(f"SELECT {_COLUMNS} FROM fin_wallets WHERE id = :id" + store.lock(), id=wallet_id)
    if not row:
        raise WalletError(f"Wallet {wallet_id} does not exist", code="no_wallet")
    return Wallet.from_row(row)


def _transaction(store: Store, wallet_id: int, tx_type: str, amount: Decimal, balance_after: Decimal,
                 description: str, ref_type: Optional[str], ref_id: Optional[int], meta: Dict[str, Any]) -> int:
    now = store.now()
    transaction_id = store.insert("fin_transactions", {
        "uuid": new_uuid(), "wallet_id": wallet_id, "type": tx_type, "status": "approved",
        "amount": s4(amount), "balance_after": s4(balance_after),
        "reference_type": ref_type, "reference_id": str(ref_id) if ref_id is not None else None,
        "description": description, "meta": json.dumps(meta, default=str) if meta else None,
        "created_at": now, "updated_at": now,
    })
    data = {"wallet_id": wallet_id, "type": tx_type, "status": "approved", "amount": s4(amount),
            "balance_after": s4(balance_after), "description": description}
    if "hold_id" in meta:
        data["hold_id"] = meta["hold_id"]
    audit.record(store, audit.CREATED, audit.TRANSACTION_MODEL, transaction_id, f"{tx_type}: {description}", data)
    return transaction_id


def place_hold(store: Store, wallet_id: int, amount: Decimal, reason: str, agency_name: str,
               ref_type: Optional[str] = None, ref_id: Optional[int] = None, expires_at=None) -> int:
    """Reserves funds (no journal entry: a hold is not accounting). Refuses when not available."""
    amount = q4(amount)
    if amount <= 0:
        raise WalletError("Hold amount must be positive")
    w = lock(store, wallet_id)
    if w.frozen:
        raise WalletError(f"{agency_name}'s wallet is frozen.", code="wallet_frozen")
    if w.available < amount:
        raise InsufficientFundsError(agency_name, w.available, amount, w.currency, w.agency_id)
    store.update("fin_wallets", w.id, {"balance_on_hold": s4(w.on_hold + amount), "updated_at": store.now()})
    now = store.now()
    hold_id = store.insert("fin_wallet_holds", {
        "wallet_id": w.id, "amount": s4(amount), "reference_type": ref_type,
        "reference_id": str(ref_id) if ref_id is not None else None, "reason": reason,
        "expires_at": expires_at, "cleared_at": None, "created_at": now, "updated_at": now,
    })
    _transaction(store, w.id, TX_HOLD, ZERO, w.balance, f"Hold placed: {reason}", ref_type, ref_id,
                 {"hold_id": hold_id})
    return hold_id


def release_hold(store: Store, hold_id: int) -> Optional[Decimal]:
    """Gives held funds back to available. Returns the amount, or None if already cleared."""
    hold = store.row("SELECT id, wallet_id, amount, reason, reference_type, reference_id, cleared_at "
                     "FROM fin_wallet_holds WHERE id = :id" + store.lock(), id=hold_id)
    if not hold or hold["cleared_at"] is not None:
        return None
    w = lock(store, int(hold["wallet_id"]))
    amount = D(hold["amount"])
    store.update("fin_wallets", w.id, {"balance_on_hold": s4(max(ZERO, w.on_hold - amount)), "updated_at": store.now()})
    store.update("fin_wallet_holds", hold["id"], {"cleared_at": store.now(), "updated_at": store.now()})
    _transaction(store, w.id, TX_RELEASE, ZERO, w.balance, f"Hold released: {hold['reason']}",
                 hold["reference_type"], hold["reference_id"], {"hold_id": hold["id"]})
    return amount


def divide_hold(store: Store, hold_id: int, amount: Decimal, booking_id: int, reason: str) -> Optional[int]:
    """
    Moves part of an open hold to another booking: the same wallet, end time and total held. Returns the new
    hold, or None if this one is already cleared. Works on a frozen wallet too, as nothing new is held.
    """
    hold = store.row("SELECT id, wallet_id, amount, reference_type, expires_at, cleared_at FROM fin_wallet_holds "
                     "WHERE id = :id" + store.lock(), id=hold_id)
    if not hold or hold["cleared_at"] is not None:
        return None
    now = store.now()
    store.update("fin_wallet_holds", hold["id"], {"amount": s4(D(hold["amount"]) - amount), "updated_at": now})
    return store.insert("fin_wallet_holds", {
        "wallet_id": hold["wallet_id"], "amount": s4(amount), "reference_type": hold["reference_type"],
        "reference_id": str(booking_id), "reason": reason, "expires_at": hold["expires_at"], "cleared_at": None,
        "created_at": now, "updated_at": now})


def extend_hold(store: Store, hold_id: int, expires_at) -> None:
    store.update("fin_wallet_holds", hold_id, {"expires_at": expires_at, "updated_at": store.now()})


def move(store: Store, wallet_id: int, amount: Decimal, tx_type: str, description: str, agency_name: str,
         ref_type: Optional[str] = None, ref_id: Optional[int] = None, meta: Optional[Dict[str, Any]] = None,
         allow_overdraft: bool = False) -> int:
    """
    Changes the balance by `amount` (+ credit, − debit) and writes fin_ledger_entries + fin_transactions.
    Debits need available funds unless allow_overdraft (used after the supplier already issued:
    the money is owed either way, and a negative wallet is a debt the agency must clear).
    Credits are allowed on frozen wallets — that money is owed back to the agency.
    Returns the transactions.id.
    """
    meta = dict(meta or {})
    new_balance, ledger_id = change_balance(store, wallet_id, amount, tx_type, description, agency_name,
                                            ref_type, ref_id, meta, allow_overdraft)
    meta["ledger_id"] = ledger_id
    return _transaction(store, wallet_id, tx_type, q4(amount), new_balance, description, ref_type, ref_id, meta)


def change_balance(store: Store, wallet_id: int, amount: Decimal, tx_type: str, description: str, agency_name: str,
                   ref_type: Optional[str] = None, ref_id: Optional[int] = None,
                   meta: Optional[Dict[str, Any]] = None, allow_overdraft: bool = False):
    """The balance change and its fin_ledger_entries row, without a fin_transactions row. Returns (balance, ledger id)."""
    amount = q4(amount)
    if amount == 0:
        raise WalletError("Wallet movement of zero")
    w = lock(store, wallet_id)
    if amount < 0 and not allow_overdraft:
        if w.frozen:
            raise WalletError(f"{agency_name}'s wallet is frozen.", code="wallet_frozen")
        if w.available < -amount:
            raise InsufficientFundsError(agency_name, w.available, -amount, w.currency, w.agency_id)
    new_balance = q4(w.balance + amount)
    now = store.now()
    store.update("fin_wallets", w.id, {"balance": s4(new_balance), "updated_at": now})
    ledger_id = store.insert("fin_ledger_entries", {
        "uuid": new_uuid(), "wallet_id": w.id,
        "debit": s4(-amount if amount < 0 else ZERO), "credit": s4(amount if amount > 0 else ZERO),
        "balance_after": s4(new_balance), "type": tx_type, "reference_type": ref_type,
        "reference_id": ref_id, "description": description,
        "meta": json.dumps(meta, default=str) if meta else None, "created_at": now, "updated_at": now,
    })
    return new_balance, ledger_id
