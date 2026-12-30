"""
app/helpers/agency/issuing.py

An agency with the right to issue makes the ticket itself in the agent portal. The page shows what it pays, and the
agency agrees to that amount in BDT. The ticket is made by operations.issue_ticket, which asks the airline for its
price again: when that is higher than the agreed amount nothing is issued. Every other agency sends a request.
"""

from decimal import Decimal
from typing import Any, Dict, List, Optional

from app.helpers.agency.access import ISSUE
from app.helpers.common import write_log
from app.helpers.finance import audit
from app.helpers.finance import booking as money
from app.helpers.finance import hooks as money_hooks
from app.helpers.finance.journal import Context
from app.helpers.finance.money import q2
from app.helpers.finance.store import Store, finance_transaction
from app.helpers.finance.wallets import OTHER_WALLET_SHORT, InsufficientFundsError, WalletError, wallet_short
from app.helpers.flight import outcomes
from app.helpers.flight.access import Caller, Directory
from app.helpers.flight.booking_lock import is_busy
from app.helpers.flight.logger import get_booking_snapshot
from app.models.flight_schemas import TicketingRequest
from app.utils.flight.errors import BookingBusyError, PolicyBlockedError, PriceChangedError

CHECKING = "We are checking with the airline. Do not issue again."
BUSY = "Someone is working on this booking now. Wait a minute, then open the booking again."
STAFF_AT_WORK = "Our team is issuing this ticket now."
TOO_LATE = "The time to issue this booking has passed. Search the flight again, or ask our team."
NOT_ISSUED = "The ticket was not issued and nothing was taken from your wallet. Send the issue request to our team on this page."
NO_PRICE = "We can't work out the price of this booking now. Please ask our team to issue it."


# ── What the booking page shows ──────────────────────────────────────────────

def may_issue(store: Store, caller: Caller, booking: Dict[str, Any]) -> Dict[str, Any]:
    """
    `self_service`: this agency and this user issue tickets themselves; without it the page keeps the request form.
    `price`: what the caller's agency pays, and its wallet before and after.
    """
    if _no_right(store, caller, booking):
        return {"self_service": False, "allowed": False, "reason": None, "price": None}
    reason = _refusal(store, booking)
    price = None if reason else _price(caller, booking)
    if reason is None and price is None:
        reason = NO_PRICE
    if price and price["reason"]:
        reason = price["reason"]
    return {"self_service": True, "allowed": reason is None, "reason": reason, "price": price}


def _no_right(store: Store, caller: Caller, booking: Dict[str, Any]) -> Optional[str]:
    directory = Directory(store.db)
    if not (directory.agency(int(booking["agency_id"])) or {}).get("can_self_issue"):
        return "Your agency sends a request to our team to issue a ticket."
    if not directory.has_permission(int(caller.user_id), ISSUE):
        return "You don't have the right to issue tickets. Ask your agency's admin."
    return None


def _refusal(store: Store, booking: Dict[str, Any]) -> Optional[str]:
    from app.helpers.agency import requests
    if outcomes.is_open(int(booking["id"])):
        return CHECKING
    try:
        requests.assert_can_ask(store, booking, "issue", [])
    except ValueError as exc:
        return str(exc)
    if is_busy(booking["pnr_code"]):
        return BUSY
    if requests.staff_are_issuing(store, booking["id"]):
        return STAFF_AT_WORK
    limit = requests.as_time(booking["ticketing_time_limit"]) if booking["ticketing_time_limit"] else None
    return TOO_LATE if limit and store.now() > limit else None


def _price(caller: Caller, booking: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The booked price. The airline is asked for today's price when the ticket is issued. None when it can't be worked out."""
    from app.helpers.flight import operations
    snapshot = get_booking_snapshot(booking["pnr_code"])
    if snapshot is None:
        return None
    try:
        costs = money.issue_cost(int(booking["id"]), int(booking["agency_id"]), *operations.booked_issue_charge(snapshot))
    except WalletError as exc:
        write_log(f"No issue price for booking {booking['id']}: {exc}", source="agency.issuing", type="warning")
        return None
    mine = money.cost_of(costs, caller.agency_id)
    total = mine["amount"] + mine["fee"]
    return {"currency": "BDT", "ticket": _text(mine["amount"]), "fee": _text(mine["fee"]), "total": _text(total),
            "wallet_before": _text(mine["balance"]), "wallet_after": _text(mine["balance"] - total),
            "short": _text(mine["short"]), "reason": _money_missing(costs, mine)}


def _money_missing(costs: List[Dict[str, Any]], mine: Dict[str, Any]) -> Optional[str]:
    if mine["short"] > 0:
        return wallet_short(mine["short"], "issue the ticket")
    if any(cost["short"] > 0 for cost in costs):       # never how much the other agency has
        return OTHER_WALLET_SHORT
    return None


def _text(amount: Decimal) -> str:
    return f"{q2(amount):.2f}"


# ── Issue ────────────────────────────────────────────────────────────────────

def issue(caller: Caller, booking_id: int, agreed_price: Decimal) -> Dict[str, Any]:
    """`agreed_price`: the total in BDT the agency saw and agreed to. The airline's own amount never comes from the client."""
    from app.helpers.agency import requests
    from app.helpers.flight import operations
    booking = _assert_may_issue(caller, booking_id)
    request = TicketingRequest(pnr=booking["pnr_code"], agreed_price_bdt=float(agreed_price))
    try:
        answer = operations.issue_ticket(request, None, caller)
    except Exception as exc:
        raise _in_plain_words(exc, caller, booking) from exc
    if answer.get("status") != "success":
        write_log(f"PNR {booking['pnr_code']} was not issued: {answer}", source="agency.issuing", type="error")
        raise ValueError(NOT_ISSUED)

    unfinished = bool(answer.get("passengers_without_ticket"))
    tickets = _tickets_now(booking_id)
    money_hooks.safely("Log the issue in the agent portal", _record, caller, booking, tickets, agreed_price)
    if not unfinished:
        money_hooks.safely("Close the issue request", requests.close_issued, caller, booking_id)
    return {"pnr": booking["pnr_code"], "tickets": tickets, "unfinished": unfinished}


def _assert_may_issue(caller: Caller, booking_id: int) -> Dict[str, Any]:
    from app.helpers.agency import bookings
    with finance_transaction() as store:
        booking = bookings.find(store, caller, booking_id)
        booking["tickets"] = bookings.tickets_of(store, [booking_id])
        no_right = _no_right(store, caller, booking)
        reason = None if no_right else _refusal(store, booking)
    if no_right:
        raise PermissionError(no_right)
    if reason in (CHECKING, BUSY, STAFF_AT_WORK):
        raise BookingBusyError(reason)
    if reason:
        raise ValueError(reason)
    return booking


def _in_plain_words(exc: Exception, caller: Caller, booking: Dict[str, Any]) -> Exception:
    """The same refusal in words for an agency: nothing about the supplier, our account with it, or other agencies."""
    if isinstance(exc, PriceChangedError):
        return _price_went_up(exc)
    if isinstance(exc, BookingBusyError):
        return BookingBusyError(CHECKING if outcomes.is_open(int(booking["id"])) else BUSY)
    if money_hooks.is_unknown_outcome(exc) or outcomes.is_open(int(booking["id"])):
        return BookingBusyError(CHECKING)
    if isinstance(exc, InsufficientFundsError):
        return _not_enough_money(caller, booking)
    if isinstance(exc, (PermissionError, PolicyBlockedError)):
        return exc
    write_log(f"PNR {booking['pnr_code']} was not issued: {exc}", source="agency.issuing", type="error")
    return ValueError(NOT_ISSUED)


def _price_went_up(exc: PriceChangedError) -> Exception:
    price = exc.quote.get("agency_price")
    if price is None:
        return ValueError(NOT_ISSUED)
    return PriceChangedError(f"The price is now BDT {Decimal(price):,.2f}. Nothing is issued yet. Issue again if you agree.",
                             {"price": price, "currency": "BDT"})


def _not_enough_money(caller: Caller, booking: Dict[str, Any]) -> WalletError:
    price = _price(caller, booking) or {}
    reason = price.get("reason") or "There is not enough money in the wallet for today's price of this ticket."
    return WalletError(f"{reason} Nothing was issued.", code="insufficient_funds", http_status=402,
                       details={"short": price.get("short")})


def _tickets_now(booking_id: int) -> List[str]:
    from app.helpers.agency import bookings
    with finance_transaction() as store:
        return [t["ticket_number"] for t in bookings.tickets_of(store, [booking_id]) if t["is_live"]]


def _record(caller: Caller, booking: Dict[str, Any], tickets: List[str], agreed_price: Decimal) -> None:
    with finance_transaction() as store:
        audit.record(store, audit.UPDATED, money.BOOKING_MODEL, int(booking["id"]), "The agency issued the ticket in the agent portal",
                     {"pnr": booking["pnr_code"], "tickets": tickets, "agreed_price_bdt": str(agreed_price)},
                     Context.from_caller(caller, channel="agent_portal"))
