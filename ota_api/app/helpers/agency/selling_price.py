"""
app/helpers/agency/selling_price.py

What an agency asks its own customers: its price from us plus its own markup, worked out in the agent portal. Here the
setting is kept, and the price given for each booking. Nothing that holds or charges money reads any of it. Every
agency has its own: a sub agency and its main agency never see each other's.
"""

from decimal import Decimal
from typing import Any, Dict, Optional

from app.helpers.finance import audit
from app.helpers.finance.booking import BOOKING_MODEL
from app.helpers.finance.journal import Context
from app.helpers.finance.store import Store, finance_transaction
from app.helpers.finance.wallets import AGENCY_MODEL
from app.helpers.flight.access import Caller

TABLE = "agency_selling_prices"
TRIPS = ("domestic", "international")


# ── The agency's setting ─────────────────────────────────────────────────────

def show(caller: Caller) -> Dict[str, Any]:
    with finance_transaction() as store:
        return of_agency(store, caller.agency_id)


def of_agency(store: Store, agency_id: int) -> Dict[str, Any]:
    row = _row(store, agency_id)
    if row is None:
        nothing = {"type": "amount", "value": "0.00"}
        return {"is_set": False, "domestic": nothing, "international": nothing, "charge_infants": False}
    markups = {trip: {"type": row[f"{trip}_type"], "value": _text(row[f"{trip}_value"])} for trip in TRIPS}
    return {"is_set": True, **markups, "charge_infants": bool(row["charge_infants"])}


def change(caller: Caller, new: Dict[str, Any]) -> Dict[str, Any]:
    """`new`: {domestic: {type, value}, international: {type, value}, charge_infants}."""
    with finance_transaction() as store:
        before = of_agency(store, caller.agency_id)
        _save(store, caller, new)
        after = of_agency(store, caller.agency_id)
        audit.record(store, audit.UPDATED, AGENCY_MODEL, caller.agency_id, "The agency changed its customer prices in the agent portal",
                     {name: {"old": before[name], "new": after[name]} for name in (*TRIPS, "charge_infants")
                      if before[name] != after[name]},
                     Context.from_caller(caller, channel="agent_portal"))
        return after


def _save(store: Store, caller: Caller, new: Dict[str, Any]) -> None:
    now = store.now()
    values = {"charge_infants": int(new["charge_infants"]), "updated_by": int(caller.user_id), "updated_at": now}
    for trip in TRIPS:
        values[f"{trip}_type"], values[f"{trip}_value"] = new[trip]["type"], str(new[trip]["value"])
    row = _row(store, caller.agency_id, lock=True)
    if row:
        store.update(TABLE, row["id"], values)
    else:
        store.insert(TABLE, {"agency_id": caller.agency_id, "created_at": now, **values})


def _row(store: Store, agency_id: int, lock: bool = False) -> Optional[Dict[str, Any]]:
    return store.row(f"SELECT * FROM {TABLE} WHERE agency_id = :id{store.lock() if lock else ''}", id=agency_id)


# ── The price given for one booking ──────────────────────────────────────────

def save_booked(booking_id: int, amount: Any) -> None:
    with finance_transaction() as store:
        store.update("at_bookings", booking_id, {"customer_price": _text(amount)})


def of_booking(store: Store, caller: Caller, booking: Dict[str, Any]) -> Dict[str, Any]:
    """Only the agency that made the booking has a customer for it."""
    if booking["agency_id"] != caller.agency_id:
        return {"is_ours": False, "amount": None}
    amount = store.scalar("SELECT customer_price FROM at_bookings WHERE id = :id", id=booking["id"])
    return {"is_ours": True, "amount": None if amount is None else _text(amount)}


def change_booked(caller: Caller, booking_id: int, amount: Decimal) -> None:
    from app.helpers.agency import bookings      # bookings shows this price, so it imports this module
    with finance_transaction() as store:
        booking = bookings.find(store, caller, booking_id, lock=True)
        before = of_booking(store, caller, booking)
        if not before["is_ours"]:
            raise PermissionError("Only the agency that made this booking sets its customer price")
        store.update("at_bookings", booking_id, {"customer_price": _text(amount)})
        audit.record(store, audit.UPDATED, BOOKING_MODEL, booking_id, "The agency changed the customer price in the agent portal",
                     {"customer_price": {"old": before["amount"], "new": _text(amount)}},
                     Context.from_caller(caller, channel="agent_portal"))


def _text(amount: Any) -> str:
    return f"{Decimal(str(amount)):.2f}"
