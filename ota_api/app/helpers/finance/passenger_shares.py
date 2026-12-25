"""
app/helpers/finance/passenger_shares.py

How a booking's price divides over its passengers. An infant pays an infant's fare and an adult an adult's, so each
ticket is charged, voided and refunded with its own amount. Commission and markup follow the passenger type too.
"""

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from app.helpers.finance.money import D, ZERO, split
from app.helpers.finance.store import Store
from app.helpers.pricing.flight_fare import passenger_type

Earnings = Optional[Dict[str, Decimal]]


class PassengerShares:
    """
    `fares`: one weight per passenger (all empty means equal shares). `mine`: the positions of the given tickets, so a
    booking with only some tickets issued is charged for those alone. `earned`: weights of a booked earning by passenger.
    """

    def __init__(self, fares: List[Any], mine: List[int], earned: Optional[Dict[str, List[Any]]] = None):
        self.fares, self.mine, self._earned = fares, mine, earned or {}

    def __len__(self) -> int:
        return len(self.fares)

    @property
    def others(self) -> List[int]:
        """Positions of the passengers without one of the given tickets."""
        return [i for i in range(len(self)) if i not in self.mine]

    def earnings(self, booked: Earnings) -> List[Earnings]:
        if not booked:
            return [None] * len(self)
        parts = {key: split(amount, self._earned.get(key) or self.fares) for key, amount in booked.items()}
        return [{key: parts[key][i] for key in booked} for i in range(len(self))]

    def charges(self, total: Any, booked: Earnings) -> List[Decimal]:
        """What the agency pays per passenger: the airline fare, less its commission, plus markup and AIT."""
        if not booked:
            return split(total, self.fares)
        airline_fare = D(total) + booked["agent_commission"] - booked["agent_markup"] - booked["total_ait"]
        charges = [fare - own["agent_commission"] + own["agent_markup"] + own["total_ait"]
                   for fare, own in zip(split(airline_fare, self.fares), self.earnings(booked))]
        return charges if min(charges) >= 0 else split(total, self.fares)


def load(store: Store, booking_id: int, tickets: Sequence[Dict[str, Any]]) -> PassengerShares:
    passengers = store.rows("SELECT id, passenger_type FROM at_booking_passengers WHERE booking_id = :b ORDER BY id",
                            b=booking_id)
    ids = [int(p["id"]) for p in passengers]
    holders = [int(t["passenger_id"] or 0) for t in tickets]
    if len(set(holders)) < len(holders) or not set(holders) <= set(ids):
        # Tickets not linked to passengers one to one: the price divides over the tickets themselves
        return PassengerShares([t["total_amount"] for t in tickets], list(range(len(tickets))))

    types = [passenger_type(p["passenger_type"]) for p in passengers]
    mine = [ids.index(holder) for holder in holders]
    pricing = _metadata(store, booking_id, "booking").get("pricing") or {}
    fares = _type_fares(_metadata(store, booking_id, "ticketing").get("passenger_fares") or {}, types)
    fares = fares or _ticket_totals(store, booking_id, ids, types)
    return PassengerShares(fares or [None] * len(ids), mine, _type_earnings(pricing, types))


def _metadata(store: Store, booking_id: int, snapshot_type: str) -> Dict[str, Any]:
    row = store.row("SELECT metadata FROM at_pricing_snapshots WHERE booking_id = :b AND snapshot_type = :t "
                    "ORDER BY id DESC LIMIT 1", b=booking_id, t=snapshot_type)
    metadata = row["metadata"] if row else None
    return (json.loads(metadata) if isinstance(metadata, (str, bytes)) else metadata) or {}


def _type_fares(fares: Dict[str, Dict[str, Any]], types: List[str]) -> List[Decimal]:
    if not set(types) <= set(fares):
        return []
    return [D(fares[t]["base"]) + D(fares[t]["tax"]) for t in types]


def _ticket_totals(store: Store, booking_id: int, passenger_ids: List[int], types: List[str]) -> List[Any]:
    """The totals staff entered on offline tickets; [] unless every passenger has one. An infant without one is free."""
    totals = {int(t["passenger_id"]): t["total_amount"] for t in store.rows(
        "SELECT passenger_id, total_amount FROM at_flight_tickets WHERE booking_id = :b AND total_amount > 0 "
        "AND passenger_id IS NOT NULL ORDER BY id", b=booking_id)}
    unknown = [i for i, kind in zip(passenger_ids, types) if i not in totals and kind != "infant"]
    return [] if unknown or not totals else [totals.get(i, ZERO) for i in passenger_ids]


def _type_earnings(pricing: Dict[str, Any], types: List[str]) -> Dict[str, List[Decimal]]:
    """Commission and markup of one passenger of each type, as priced at booking. AIT follows the fare."""
    breakdown = pricing.get("breakdown") or {}
    lines = {line["type"]: line for line in breakdown.get("passengers") or []}
    supplier = (breakdown.get("earnings") or {}).get("supplier_commission_per_pax") or {}
    by_type = {
        "supplier_commission": {t: _parts(parts) for t, parts in supplier.items()},
        "agent_commission": {t: _parts(line.get("commission") or {}) for t, line in lines.items()},
        "agent_markup": {t: D(line.get("markup") or 0) for t, line in lines.items()},
    }
    # Unknown for a type, or zero for everyone: left out, so it follows the fare
    return {key: [values[t] for t in types] for key, values in by_type.items()
            if set(types) <= set(values) and sum(values[t] for t in types) > 0}


def _parts(commission: Dict[str, Any]) -> Decimal:
    return sum((D(commission.get(part) or 0) for part in ("base", "additional", "tax", "segment")), ZERO)
