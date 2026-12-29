"""
app/helpers/finance/split_booking.py

The money side of a split PNR. Passengers who move to a new booking take their own fare with them, so an infant
takes an infant's fare and not an equal share. No money is charged or returned: every total stays the same.

Journal lines are never changed. They keep the old booking, and voids and refunds find them by ticket.
"""

import copy
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.helpers.finance import passenger_shares
from app.helpers.finance.booking import EARNING_KEYS, _open_hold_entries
from app.helpers.finance.money import D, ZERO, s4, split
from app.helpers.finance.passenger_shares import PassengerShares
from app.helpers.finance.store import Store
from app.helpers.finance.wallets import divide_hold
from app.helpers.pricing.flight_fare import passenger_type

CENT = Decimal("0.01")
# breakdown field → the amount it repeats
BREAKDOWN_AMOUNTS = {"gross": "total_gross", "agent_commission": "agent_commission", "markup": "agent_markup",
                     "ait": "total_ait", "net_fare": "net_fare", "vendor_charge": "vendor_charge"}

Sides = Tuple[Decimal, Decimal]


@dataclass(frozen=True)
class Division:
    """Who moves, and what every passenger of the booking pays. Lists are in passenger order."""
    types: List[str]
    moved: List[int]             # positions, from 0
    bases: List[Any]
    taxes: List[Any]
    pricing: Dict[str, Any]

    @property
    def fares(self) -> List[Any]:
        return [None if b is None else D(b) + D(t) for b, t in zip(self.bases, self.taxes)]

    @property
    def shares(self) -> PassengerShares:
        return PassengerShares(self.fares, [], passenger_shares.type_earnings(self.pricing, self.types))

    @property
    def charges(self) -> List[Any]:
        """What the agency pays per passenger; the fare when the booking has no recorded price."""
        amounts = self.pricing.get("amounts") or {}
        if not amounts.get("net_fare"):
            return self.fares
        return self.shares.charges(amounts["net_fare"], {key: D(amounts.get(key) or 0) for key in EARNING_KEYS})

    def part(self, amount: Any, weights: Sequence[Any]) -> Sides:
        """(stays, moves) of an amount. The two always add up to it."""
        parts = split(amount, weights)
        moves = sum((parts[i] for i in self.moved), ZERO).quantize(CENT)
        return D(amount) - moves, moves

    def count(self, kind: str, moves: bool) -> int:
        return sum(1 for i, t in enumerate(self.types) if t == kind and (i in self.moved) == moves)


def load(store: Store, booking_id: int, moved_ids: Sequence[int]) -> Division:
    """Read before the passengers move."""
    people = store.rows("SELECT id, passenger_type FROM at_booking_passengers WHERE booking_id = :b ORDER BY id", b=booking_id)
    ids = [int(p["id"]) for p in people]
    types = [passenger_type(p["passenger_type"]) for p in people]
    pricing = passenger_shares.metadata(store, booking_id, "booking").get("pricing") or {}
    bases, taxes = _fares(store, booking_id, ids, types, pricing)
    return Division(types, [ids.index(int(i)) for i in moved_ids], bases, taxes, pricing)


def _fares(store: Store, booking_id: int, ids: List[int], types: List[str], pricing: Dict[str, Any]) -> Tuple[List[Any], List[Any]]:
    """Base and tax per passenger: as ticketed, else as priced at booking, else the ticket totals, else equal."""
    ticketed = passenger_shares.metadata(store, booking_id, "ticketing").get("passenger_fares") or {}
    priced = {line["type"]: line for line in (pricing.get("breakdown") or {}).get("passengers") or [] if "base" in line}
    for by_type in (ticketed, priced):
        if by_type and set(types) <= set(by_type):
            return [by_type[t]["base"] for t in types], [by_type[t]["tax"] for t in types]
    totals = passenger_shares.ticket_totals(store, booking_id, ids, types) or [None] * len(ids)
    return totals, [ZERO] * len(ids)


# ── Pricing ──────────────────────────────────────────────────────────────────

def divide_pricing(division: Division) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The booking's recorded pricing for the passengers who stay and for those who move."""
    sides = (copy.deepcopy(division.pricing), copy.deepcopy(division.pricing))
    for key in ("amounts", "amounts_bdt"):
        amounts = division.pricing.get(key)
        if amounts:
            for side, divided in zip(sides, _divide_amounts(division, amounts)):
                side[key] = divided
    for side, moves in zip(sides, (False, True)):
        _keep_passengers(side, division, moves)
    return sides


def _divide_amounts(division: Division, amounts: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    booked = {key: D(amounts.get(key) or 0) for key in EARNING_KEYS}
    earned = division.shares.earnings(booked)
    weights = {key: [own[key] for own in earned] for key in EARNING_KEYS}
    weights["net_fare"] = division.shares.charges(amounts.get("net_fare") or 0, booked)
    weights["ota_profit"] = [own["supplier_commission"] - own["agent_commission"] + own["agent_markup"] for own in earned]
    stays, moves = {}, {}
    for key, value in amounts.items():
        as_saved = str if isinstance(value, str) else float
        left, right = division.part(value or 0, weights.get(key, division.fares))
        stays[key], moves[key] = as_saved(left), as_saved(right)
    return stays, moves


def _keep_passengers(pricing: Dict[str, Any], division: Division, moves: bool) -> None:
    """Passenger counts and the shown breakdown of one side."""
    for kind, fare in ((pricing.get("inputs") or {}).get("fare") or {}).items():
        if isinstance(fare, dict) and "count" in fare:
            fare["count"] = division.count(kind, moves)

    view, amounts = pricing.get("breakdown"), pricing.get("amounts") or {}
    if not view:
        return
    for field, key in BREAKDOWN_AMOUNTS.items():
        if field in view and key in amounts:
            view[field] = amounts[key]
    for field, weights in (("base", division.bases), ("taxes", division.taxes)):
        if field in view:
            view[field] = float(division.part(view[field] or 0, weights)[moves])
    if view.get("ait_detail"):
        detail = view["ait_detail"]
        detail["amount"] = amounts.get("total_ait", detail.get("amount"))
        detail["base"] = float(division.part(detail.get("base") or 0, division.fares)[moves])

    view["passengers"] = [{**line, "count": division.count(line["type"], moves)} for line in view.get("passengers") or []
                          if division.count(line["type"], moves)]
    if "commission_parts" in view:
        view["commission_parts"] = _sum_parts(view["commission_parts"], [(line.get("commission") or {}, line["count"])
                                                                         for line in view["passengers"]])
    earnings = view.get("earnings")
    if earnings:
        for key in ("supplier_commission", "supplier_net", "ota_profit"):
            earnings[key] = amounts.get(key, earnings.get(key))
        per_pax = {t: parts for t, parts in (earnings.get("supplier_commission_per_pax") or {}).items() if division.count(t, moves)}
        earnings["supplier_commission_per_pax"] = per_pax
        earnings["supplier_commission_parts"] = _sum_parts(earnings.get("supplier_commission_parts") or {},
                                                           [(parts, division.count(t, moves)) for t, parts in per_pax.items()])


def _sum_parts(names: Dict[str, Any], lines: List[Tuple[Dict[str, Any], int]]) -> Dict[str, float]:
    return {name: float(sum((D(parts.get(name) or 0) * count for parts, count in lines), ZERO).quantize(CENT)) for name in names}


# ── Wallet holds ─────────────────────────────────────────────────────────────

def divide_holds(store: Store, division: Division, booking_id: int, new_booking_id: int, pnr: str, new_pnr: str,
                 actor_id: Optional[Any]) -> int:
    """The money held for an unticketed booking follows its passengers. The wallet's held total does not change."""
    divided = 0
    for entry in _open_hold_entries(store, booking_id=booking_id):
        stays, moves = division.part(entry["amount"], division.charges)
        if moves <= 0 or stays <= 0:
            continue
        hold_id = divide_hold(store, int(entry["wallet_hold_id"]), moves, new_booking_id, f"Booking hold ({new_pnr})")
        if hold_id is None:
            continue
        fare_stays, fare_moves = division.part(entry["fare_amount"] or 0, division.charges)
        now = store.now()
        store.update("fin_booking_wallet_entries", entry["id"],
                     {"amount": s4(stays), "fare_amount": s4(fare_stays), "updated_at": now})
        store.insert("fin_booking_wallet_entries", {
            "booking_id": new_booking_id, "reservation_key": None, "agency_id": entry["agency_id"],
            "wallet_id": entry["wallet_id"], "tier": entry["tier"], "action": "hold", "amount": s4(moves),
            "wallet_currency": "BDT", "fare_amount": s4(fare_moves), "fare_currency": entry["fare_currency"],
            "exchange_rate": entry["exchange_rate"], "wallet_hold_id": hold_id, "event": "booking",
            "note": f"Split from {pnr}", "created_by": actor_id, "created_at": now, "updated_at": now})
        divided += 1
    return divided
