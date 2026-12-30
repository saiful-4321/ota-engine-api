"""
The money side of a flight booking, written by the engine for every channel (Backoffice, Agent
Portal, White-label). Replaces the back office's BookingWalletService.

  book          reserve()            hold every tier before the PNR is made → attach() to the booking
  cancel        release_holds()
  hold expiry   expire_holds()        (scheduled job)
  ticket issue  prepare_issue()      hold any shortfall before the supplier is called
                settle_issue()       after the supplier issued: release holds, debit, post the journal
                release_issue_holds() / mark_issue_unknown()  supplier refused / timed out
  void          reverse_tickets()    exact reversal of everything posted for those tickets
  refund        refund_tickets()     credit the supplier's refund (capped at what was charged)
  reissue       prepare_extra() / charge_extra()  hold, then debit the additional collection

Journal (platform ledger = our books):
  issue    Dr 2100 agency wallet / Cr 2200 supplier payable     (per ticket, invoice)
  void     mirror of every line posted for the tickets           (credit note)
  refund   Dr 2200 supplier payable / Cr 2100 agency wallet      (credit note)
           Dr 4100 supplier commission / Cr 2200, the airline's commission on the refunded fare
  reissue  Dr 2100 / Cr 2200 for the collection (debit note), plus a transfer moving the old
           ticket's lines onto the new ticket so later voids/refunds find them
Sub ledger (a main agency's books with its sub agent, ledger='sub'):
  Dr 2100 sub agent wallet / Cr 4900 sales to sub agents (agency = main agency), mirrored the same way.

Our service fees (fees.py: issue, void, refund, reissue) are posted as their own entries,
Dr 2100 / Cr 4300, attributed to the tickets — so a void's exact reversal also returns the issue fee,
while a void / refund fee is charged after (never more than what is credited back).

Pay later (paylater.py): the agency pays `upfront` (+ fees) from its wallet; the rest of the price is
Dr 1210 pay-later receivable. A void reverses it; a refund first settles 1210, then credits the wallet.

Live pricing (pricing/service.py): a booking charged "net" pays its net fare, and the issue splits it
per ticket into what it pays for:
  Dr 2100 agency wallet (net fare)     Dr 5100 agent commission given
  Cr 2200 supplier payable (gross − supplier commission)
  Cr 4100 supplier commission          Cr 4200 markup          Cr 2400 AIT payable
A booking charged "gross" (pricing switched off, or made before live pricing) is charged the supplier fare it
confirmed, all of it to the supplier.
On a net-charged booking, a refund takes back agent commission by the booking's refund_commission_mode
(Cr 5100, component commission_recall), the airline takes back ours in proportion to its refund (Dr 4100,
component supplier_commission_recall), and a reissue pays commission on the extra fare when the agent
rule allowed it at booking (Dr 5100, at the booking's reissue_commission_rate).

Every movement is also written to fin_booking_wallet_entries (operational trace shown on the booking)
with the journal entry id.
"""

import datetime
import json
import re
from collections import defaultdict
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.helpers.common import write_log
from app.helpers.finance import fees, journal, suppliers
from app.helpers.finance.journal import (
    AGENCY_DISCOUNTS, AGENCY_WALLETS, COMMISSION_INCOME, LEDGER_PLATFORM, LEDGER_SUB, MARKUP_INCOME, SUB_AGENT_SALES,
    SUPPLIER_PAYABLES, TAXES_PAYABLE, Context, Document, Entry, Line,
)

PAY_LATER_RECEIVABLE = "1210"
SUSPENSE = "2900"
from app.helpers.finance import passenger_shares
from app.helpers.finance.money import BASE_CURRENCY, D, ZERO, q2, q4, s4, split
from app.helpers.finance.pricing import TIER_PLATFORM, TIER_SUB, Tier, quote, rate
from app.helpers.finance.store import Store, agency_name, in_transaction, new_uuid
from app.helpers.finance.wallets import (
    TX_FEE, TX_PAYMENT, TX_REFUND, WalletError, extend_hold, lock as lock_wallet, move, place_hold,
    release_hold,
)
from app.services.monitoring.activities import money_moved

BOOKING_MODEL = "App\\Modules\\Flight\\Models\\AtBooking"

HOLD, RELEASE, CAPTURE, DEBIT, CREDIT = "hold", "release", "capture", "debit", "credit"

ISSUE_HOLD_MINUTES = 30
UNKNOWN_HOLD_HOURS = 24


# ── Lookups ──────────────────────────────────────────────────────────────────

def _booking(store: Store, booking_id: int, lock: bool = False) -> Dict[str, Any]:
    row = store.row("SELECT id, pnr_code, agency_id, gds_source, supplier_id, pcc FROM at_bookings WHERE id = :id"
                    + (store.lock() if lock else ""), id=booking_id)
    if not row:
        raise WalletError(f"Booking {booking_id} does not exist", code="no_booking")
    return row


def lock_booking(store: Store, booking_id: int) -> Dict[str, Any]:
    """
    Money going back or an extra charge: a second request for the same booking waits here until the first is
    saved. Call it before any other read, or MySQL keeps showing the amounts from before the wait.
    """
    return _booking(store, booking_id, lock=True)


def _supplier_id(store: Store, booking: Dict[str, Any]) -> Optional[int]:
    return suppliers.booking_supplier_id(store, booking)


def _cost_line(account: Optional[suppliers.SupplierAccount], supplier_id: Optional[int], **kwargs) -> Line:
    """The supplier side of an issue / reissue: credits the payable (BSP, credit) or draws the deposit (prepaid)."""
    return Line(account.cost_account if account else SUPPLIER_PAYABLES, supplier_id=supplier_id,
                supplier_account_id=account.id if account else None, **kwargs)


EARNING_KEYS = ("supplier_commission", "agent_commission", "agent_markup", "total_ait")


def _net_pricing(store: Store, booking_id: int) -> Optional[Dict[str, Any]]:
    """The pricing recorded on a booking charged its net fare (live pricing); None for a gross-charged one."""
    row = store.row("SELECT metadata FROM at_pricing_snapshots WHERE booking_id = :b AND snapshot_type = 'booking' "
                    "ORDER BY id DESC LIMIT 1", b=booking_id)
    metadata = row["metadata"] if row else None
    if isinstance(metadata, (str, bytes)):
        metadata = json.loads(metadata)
    pricing = (metadata or {}).get("pricing") or {}
    return pricing if pricing.get("charged") == "net" else None


def _booking_earnings(store: Store, booking_id: int) -> Optional[Dict[str, Decimal]]:
    """Commission, markup and AIT (BDT) locked on a booking charged its net fare; None for a gross-charged one."""
    pricing = _net_pricing(store, booking_id)
    if not pricing:
        return None
    amounts = pricing.get("amounts_bdt") or {}
    return {key: q4(D(amounts.get(key) or 0)) for key in EARNING_KEYS}


def _pricing_of_tickets(store: Store, booking_id: int, tickets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The booking's pricing with only these tickets' fare and commission; None for a gross-charged booking."""
    pricing = _net_pricing(store, booking_id)
    if not pricing:
        return None
    shares = passenger_shares.load(store, booking_id, tickets)
    earnings = shares.earnings(_booking_earnings(store, booking_id))
    fares = split((pricing.get("amounts_bdt") or {}).get("total_gross") or 0, shares.fares)
    amounts = {key: sum((earnings[i][key] for i in shares.mine), ZERO) for key in EARNING_KEYS}
    return {**pricing, "amounts_bdt": {**amounts, "total_gross": sum((fares[i] for i in shares.mine), ZERO)}}


def _part_of_fare_returned(pricing: Optional[Dict[str, Any]], tickets: List[Dict[str, Any]], refund_bdt: Decimal,
                           tax_bdt: Optional[Decimal]) -> Decimal:
    """
    How much of the fare came back, 0 to 1 (more when the airline returns more than was paid). Without the tax
    part (None) fare and taxes are taken together, as one amount.
    """
    paid = D(((pricing or {}).get("amounts_bdt") or {}).get("total_gross") or 0)
    if tax_bdt is None:
        return refund_bdt / paid if paid > 0 else ZERO
    totals = sum((D(t["total_amount"] or 0) for t in tickets), ZERO)
    taxes = sum((D(t["tax_amount"] or 0) for t in tickets), ZERO)
    fare_paid = paid * (totals - taxes) / totals if ZERO < taxes < totals else paid
    return (refund_bdt - tax_bdt) / fare_paid if fare_paid > 0 else ZERO


def _booked_part(pricing: Dict[str, Any], key: str, returned: Decimal, left: Decimal) -> Decimal:
    """The part of a booked commission or markup that belongs to what came back; never more than is left of it."""
    booked = D((pricing.get("amounts_bdt") or {}).get(key) or 0)
    return q4(min(left, booked * returned))


def _markup_to_return(pricing: Optional[Dict[str, Any]], refund_bdt: Decimal, left: Dict[Any, Decimal],
                      still_paid: Decimal) -> Dict[Any, Decimal]:
    """
    Our markup per ticket that goes back when the airline cancelled the flight: all of it with a full refund, the same
    part as the refund otherwise. `still_paid` is what the agency paid and the airline's refund doesn't return.
    """
    paid = D(((pricing or {}).get("amounts_bdt") or {}).get("total_gross") or 0)
    if paid <= 0 or not left:
        return {}
    markup = _booked_part(pricing, "agent_markup", min(D(1), refund_bdt / paid), sum(left.values(), ZERO))
    return dict(zip(left, split(max(ZERO, min(markup, still_paid)), list(left.values()))))


def _commission_recall(pricing: Optional[Dict[str, Any]], fare_returned: Decimal, given: Decimal,
                       refund_bdt: Decimal) -> Decimal:
    """
    The agent commission the agency gives back from a refund, by the booking's refund_commission_mode:
    proportional (to the part of the fare that came back), full, or none. Never more than the commission given
    on the refunded tickets, nor more than the refund. Nothing when only taxes came back.
    """
    if not pricing or given <= 0 or fare_returned <= 0:
        return ZERO
    mode = (pricing.get("policies") or {}).get("refund_commission_mode") or "proportional"
    if mode == "none":
        return ZERO
    if mode == "full":
        recall = given
    else:
        recall = _booked_part(pricing, "agent_commission", fare_returned, given)
    return q4(min(recall, refund_bdt))


def _recall_lines(account: Optional[suppliers.SupplierAccount], supplier_id: Optional[int], agency_id: int,
                  recall: Decimal, given: Dict[Any, Decimal]) -> List[Line]:
    """The recalled commission: part of the supplier's refund that we keep instead of the agency (reverses 5100)."""
    lines: List[Line] = []
    ticket_ids = list(given)
    for tid, part in zip(ticket_ids, split(recall, [given[t] for t in ticket_ids])):
        if part <= 0:
            continue
        lines.append(Line(account.refund_account if account else SUPPLIER_PAYABLES, debit=part, supplier_id=supplier_id,
                          supplier_account_id=account.id if account else None, ticket_id=tid,
                          component="commission_recall"))
        lines.append(Line(AGENCY_DISCOUNTS, credit=part, agency_id=agency_id, ticket_id=tid,
                          component="commission_recall"))
    return lines


def _supplier_recall_lines(account: Optional[suppliers.SupplierAccount], supplier_id: Optional[int],
                           recall: Decimal, earned: Dict[Any, Decimal]) -> List[Line]:
    """Our commission the airline takes back: its refund is worth that much less to us (reverses 4100)."""
    lines: List[Line] = []
    ticket_ids = list(earned)
    for tid, part in zip(ticket_ids, split(recall, [earned[t] for t in ticket_ids])):
        if part <= 0:
            continue
        common = dict(supplier_id=supplier_id, ticket_id=tid, component="supplier_commission_recall")
        lines.append(Line(COMMISSION_INCOME, debit=part, **common))
        lines.append(Line(account.refund_account if account else SUPPLIER_PAYABLES, credit=part,
                          supplier_account_id=account.id if account else None, **common))
    return lines


# What the airline pays us on a reissue's extra fare: nothing, the reissue ticket claims no commission
# (sabre_service reissue). Raise it only when reissues really claim commission from the airline.
SUPPLIER_REISSUE_COMMISSION_RATE = ZERO


def _reissue_commission(pricing: Optional[Dict[str, Any]], fare_difference_bdt: Decimal, collection: Decimal) -> Decimal:
    """
    Agent commission on a reissue's extra fare, at the rate locked on the booking (zero unless its rule allows it).
    Margin guard: never more than the airline pays us on that extra fare, so a reissue can't cost us money.
    """
    if not pricing or fare_difference_bdt <= 0:
        return ZERO
    rate_given = min(D(pricing.get("reissue_commission_rate") or 0), SUPPLIER_REISSUE_COMMISSION_RATE)
    return q4(min(fare_difference_bdt * rate_given, collection))


def _platform_credits(account: Optional[suppliers.SupplierAccount], supplier_id: Optional[int], agency_id: int,
                      charged: Decimal, earnings: Optional[Dict[str, Decimal]], ticket: Dict[str, Any]) -> List[Line]:
    """Where the platform tier's charge for one ticket goes: all to the supplier, or (net-charged) split up."""
    if not earnings:
        return [_cost_line(account, supplier_id, credit=charged, component="fare", **ticket)]

    supplier_commission = earnings["supplier_commission"]
    agent_commission = earnings["agent_commission"]
    markup = earnings["agent_markup"]
    ait = earnings["total_ait"]
    to_supplier = q4(charged + agent_commission - markup - ait - supplier_commission)

    lines = [_cost_line(account, supplier_id, credit=to_supplier, component="fare", **ticket)]
    if supplier_commission > 0:
        lines.append(Line(COMMISSION_INCOME, credit=supplier_commission, supplier_id=supplier_id,
                          component="supplier_commission", **ticket))
    if agent_commission > 0:
        lines.append(Line(AGENCY_DISCOUNTS, debit=agent_commission, agency_id=agency_id,
                          component="agent_commission", **ticket))
    if markup > 0:
        lines.append(Line(MARKUP_INCOME, credit=markup, agency_id=agency_id, component="markup", **ticket))
    if ait > 0:
        lines.append(Line(TAXES_PAYABLE, credit=ait, component="ait", **ticket))
    return lines


def _pax_count(store: Store, booking_id: int) -> int:
    return max(1, int(store.scalar("SELECT COUNT(*) FROM at_booking_passengers WHERE booking_id = :b",
                                   b=booking_id) or 0))


def passengers_without_ticket(booking_id: int, store: Optional[Store] = None) -> int:
    """How many passengers of the booking have no live ticket in our records."""
    def run(s: Store) -> int:
        return int(s.scalar(
            "SELECT COUNT(*) FROM at_booking_passengers p WHERE p.booking_id = :b AND NOT EXISTS ("
            "  SELECT 1 FROM at_flight_tickets t WHERE t.booking_id = p.booking_id AND t.passenger_id = p.id "
            "     AND t.ticket_number IS NOT NULL AND t.status IN ('ISSUED', 'REISSUE_PENDING'))", b=booking_id) or 0)
    return in_transaction(store, run)


def _tickets_by_number(store: Store, booking_id: int, numbers: Sequence[str]) -> List[Dict[str, Any]]:
    if not numbers:
        return []
    params = {f"n{i}": n for i, n in enumerate(numbers)}
    placeholders = ", ".join(f":n{i}" for i in range(len(numbers)))
    return store.rows(f"SELECT id, ticket_number, passenger_id, tax_amount, total_amount, original_ticket_id "
                      f"FROM at_flight_tickets WHERE booking_id = :b AND ticket_number IN ({placeholders}) ORDER BY id", b=booking_id, **params)


def _ids_clause(name: str, ids: Sequence[int]) -> Tuple[str, Dict[str, Any]]:
    params = {f"{name}{i}": v for i, v in enumerate(ids)}
    return ", ".join(f":{name}{i}" for i in range(len(ids))), params


def _ticket_nets(store: Store, ticket_ids: Sequence[int]) -> List[Dict[str, Any]]:
    """
    Net of every journal line attributed to these tickets, per ledger/account/party/ticket/component. Found by
    ticket and not by booking: a split PNR moves the ticket to a new booking, its older lines keep the first one.
    """
    if not ticket_ids:
        return []
    clause, params = _ids_clause("t", ticket_ids)
    rows = store.rows(
        "SELECT e.ledger, e.ledger_agency_id, a.code AS account, l.agency_id, l.wallet_id, l.supplier_id, "
        "       l.supplier_account_id, "
        "       l.ticket_id, l.passenger_id, l.component, SUM(l.debit) AS dr, SUM(l.credit) AS cr "
        "  FROM fin_journal_lines l JOIN fin_journal_entries e ON e.id = l.entry_id "
        "  JOIN fin_accounts a ON a.id = l.account_id "
        f" WHERE l.ticket_id IN ({clause}) "
        " GROUP BY e.ledger, e.ledger_agency_id, a.code, l.agency_id, l.wallet_id, l.supplier_id, l.supplier_account_id, "
        "          l.ticket_id, l.passenger_id, l.component", **params)
    out = []
    for r in rows:
        net = q4(D(r["dr"]) - D(r["cr"]))
        if net != 0:
            out.append({**r, "net": net})
    return out


def _refunded_ticket_ids(store: Store, ticket_ids: Sequence[int]) -> set:
    """Tickets that already have a refund posted: voiding them as well would pay the agency twice."""
    if not ticket_ids:
        return set()
    clause, params = _ids_clause("t", ticket_ids)
    rows = store.rows(
        "SELECT DISTINCT l.ticket_id FROM fin_journal_lines l JOIN fin_journal_entries e ON e.id = l.entry_id "
        f"WHERE e.event_type = 'refund' AND l.ticket_id IN ({clause})", **params)
    return {int(r["ticket_id"]) for r in rows}


def plain_reference(reference: Optional[str]) -> str:
    """The airline's refund number without the ways of typing it: "RF-1", "rf 1" and "RF1" are one refund."""
    return re.sub(r"[^A-Z0-9]", "", str(reference or "").upper())


def earlier_refunds(store: Store, ticket_ids: Sequence[int]) -> List[Dict[str, Any]]:
    """The refunds already posted for any of these tickets: entry_no, document number and airline reference."""
    if not ticket_ids:
        return []
    clause, params = _ids_clause("t", ticket_ids)
    rows = store.rows(
        "SELECT DISTINCT e.id, e.entry_no, e.meta FROM fin_journal_lines l "
        "JOIN fin_journal_entries e ON e.id = l.entry_id "
        f"WHERE e.event_type = 'refund' AND e.ledger = '{LEDGER_PLATFORM}' AND l.ticket_id IN ({clause}) ORDER BY e.id",
        **params)
    for row in rows:
        meta = row.pop("meta")
        row["reference"] = (json.loads(meta) if isinstance(meta, (str, bytes)) else meta or {}).get("reference")
    return rows


def _refund_with_reference(store: Store, ticket_ids: Sequence[int], reference: str) -> Optional[Dict[str, Any]]:
    if not reference:
        return None
    return next((r for r in earlier_refunds(store, ticket_ids) if plain_reference(r["reference"]) == reference), None)


def _wallet_charged(nets: List[Dict[str, Any]]) -> Dict[Tuple[str, int], Dict[str, Any]]:
    """What is still charged per (ledger, wallet): the debit-side net of 2100 lines."""
    out: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for r in nets:
        if r["account"] != AGENCY_WALLETS or r["net"] <= 0 or r["wallet_id"] is None:
            continue
        k = (r["ledger"], int(r["wallet_id"]))
        row = out.setdefault(k, {"agency_id": r["agency_id"], "ledger_agency_id": r["ledger_agency_id"],
                                 "net": ZERO, "by_ticket": defaultdict(lambda: ZERO)})
        row["net"] += r["net"]
        row["by_ticket"][r["ticket_id"]] += r["net"]
    return out


def _record(store: Store, *, booking_id: Optional[int], agency_id: int, wallet_id: int, tier: str, action: str,
            amount: Any, event: str, ctx: Context, key: Optional[str] = None, fare_amount: Any = None,
            fare_currency: Optional[str] = None, rate_value: Any = 1, hold_id: Optional[int] = None,
            transaction_id: Optional[int] = None, ticket_id: Optional[int] = None,
            journal_entry_id: Optional[int] = None, note: Optional[str] = None) -> int:
    now = store.now()
    money_moved(store.db, action=action, amount=s4(amount), reason=event, booking_id=booking_id, agency_id=agency_id,
                tier=tier, note=note)
    return store.insert("fin_booking_wallet_entries", {
        "booking_id": booking_id, "reservation_key": key, "agency_id": agency_id, "wallet_id": wallet_id,
        "tier": tier, "action": action, "amount": s4(amount), "wallet_currency": BASE_CURRENCY,
        "fare_amount": s4(fare_amount) if fare_amount is not None else None, "fare_currency": fare_currency,
        "exchange_rate": str(rate_value), "wallet_hold_id": hold_id, "transaction_id": transaction_id,
        "ticket_id": ticket_id, "journal_entry_id": journal_entry_id, "event": event, "note": note,
        "created_by": ctx.actor_id, "created_at": now, "updated_at": now,
    })


def _open_hold_entries(store: Store, booking_id: Optional[int] = None, key: Optional[str] = None,
                       event: Optional[str] = None) -> List[Dict[str, Any]]:
    where, params = ["e.action = 'hold'", "h.cleared_at IS NULL"], {}
    if booking_id is not None:
        where.append("e.booking_id = :b")
        params["b"] = booking_id
    if key is not None:
        where.append("e.reservation_key = :k")
        params["k"] = key
    if event is not None:
        where.append("e.event = :ev")
        params["ev"] = event
    return store.rows(
        "SELECT e.id, e.booking_id, e.reservation_key, e.agency_id, e.wallet_id, e.tier, e.amount, e.fare_amount, "
        "       e.fare_currency, e.exchange_rate, e.wallet_hold_id, h.expires_at "
        "  FROM fin_booking_wallet_entries e JOIN fin_wallet_holds h ON h.id = e.wallet_hold_id "
        f" WHERE {' AND '.join(where)} ORDER BY e.id", **params)


def _release_entry(store: Store, entry: Dict[str, Any], event: str, note: Optional[str], ctx: Context) -> None:
    if release_hold(store, int(entry["wallet_hold_id"])) is None:
        return
    _record(store, booking_id=entry["booking_id"], key=entry["reservation_key"], agency_id=entry["agency_id"],
            wallet_id=entry["wallet_id"], tier=entry["tier"], action=RELEASE, amount=entry["amount"],
            fare_amount=entry["fare_amount"], fare_currency=entry["fare_currency"],
            rate_value=entry["exchange_rate"], hold_id=entry["wallet_hold_id"], event=event, note=note, ctx=ctx)


def _assert_base_currency(tier: Tier) -> None:
    if tier.wallet.currency != BASE_CURRENCY:
        raise WalletError(f"{tier.agency_name}'s wallet is stored in {tier.wallet.currency}; wallets must be in "
                          f"{BASE_CURRENCY}.", code="wallet_currency")


# ── Booking: hold ────────────────────────────────────────────────────────────

def reserve(acting_agency_id: int, fare_amount: Any, fare_currency: str, passengers: int,
            expires_at: Optional[datetime.datetime], ctx: Context, store: Optional[Store] = None) -> str:
    """Holds the fare on every tier before the PNR is made. Returns the reservation key."""
    def run(s: Store) -> str:
        key = new_uuid()
        for t in quote(s, acting_agency_id, fare_amount, fare_currency, passengers):
            _assert_base_currency(t)
            hold_id = place_hold(s, t.wallet.id, t.amount, "Booking hold (pending)", t.agency_name, expires_at=expires_at)
            _record(s, booking_id=None, key=key, agency_id=t.agency_id, wallet_id=t.wallet.id, tier=t.tier,
                    action=HOLD, amount=t.amount, fare_amount=t.fare_amount, fare_currency=t.fare_currency,
                    rate_value=t.rate, hold_id=hold_id, event="booking", ctx=ctx)
        return key
    return in_transaction(store, run, ctx)


def attach(reservation_key: str, booking_id: int, pnr: Optional[str], expires_at: Optional[datetime.datetime],
           store: Optional[Store] = None, booked: Optional[Tuple[Any, str]] = None, ctx: Optional[Context] = None) -> None:
    """
    Links a reservation's holds to the booking the supplier created. `booked`: the price recorded on the booking
    (amount, currency). When the airline booked at another price than was held, the holds are set to it here as well.
    """
    def run(s: Store) -> None:
        expires = expires_at
        if expires is None:
            # Released by the scheduler if never ticketed: the airline's time limit, else a day
            b = s.row("SELECT ticketing_time_limit, booking_expiry FROM at_bookings WHERE id = :id", id=booking_id) or {}
            limit = b.get("ticketing_time_limit") or b.get("booking_expiry")
            expires = limit if limit and str(limit)[:4] not in ("1970", "0000") else s.now() + datetime.timedelta(days=1)
        for e in s.rows("SELECT id, wallet_hold_id FROM fin_booking_wallet_entries WHERE reservation_key = :k", k=reservation_key):
            s.update("fin_booking_wallet_entries", e["id"], {"booking_id": booking_id, "updated_at": s.now()})
            if e["wallet_hold_id"]:
                s.update("fin_wallet_holds", e["wallet_hold_id"], {
                    "reference_type": BOOKING_MODEL, "reference_id": str(booking_id),
                    "reason": f"Booking hold ({pnr or booking_id})", "expires_at": expires, "updated_at": s.now()})
        if booked and D(booked[0]) > 0:
            _try_to_hold_booked_price(s, booking_id, booked[0], booked[1], ctx or Context())
    in_transaction(store, run, ctx)


def _try_to_hold_booked_price(s: Store, booking_id: int, amount: Any, currency: str, ctx: Context) -> None:
    """When it fails, only the correction is undone: the hold must stay linked to its booking."""
    try:
        with s.db.begin_nested():
            _hold_booked_price(s, booking_id, amount, currency, ctx)
    except Exception as exc:
        write_log(f"The hold of booking {booking_id} was not set to its booked price: {exc}", source="finance.booking", type="error")


def _hold_booked_price(s: Store, booking_id: int, amount: Any, currency: str, ctx: Context) -> None:
    """Every hold of the booking becomes what its agency pays at this price."""
    agency_id = int(s.scalar("SELECT agency_id FROM at_bookings WHERE id = :b", b=booking_id))
    # already_issued: the airline has made the booking, so a wallet frozen meanwhile must not stop the correction
    prices = {t.tier: t for t in quote(s, agency_id, amount, currency, _pax_count(s, booking_id), already_issued=True)}
    wrong = [e for e in _open_hold_entries(s, booking_id=booking_id, event="booking")
             if e["tier"] in prices and q2(e["amount"]) != q2(prices[e["tier"]].amount)]
    if any(_cannot_hold(s, e, prices[e["tier"]].amount) for e in wrong):
        write_log(f"Booking {booking_id} costs more than was held and the wallet can't hold it. The old hold stays; "
                  f"the issue asks for the rest.", source="finance.booking", type="warning")
        return
    for e in wrong:
        price = prices[e["tier"]]
        _release_entry(s, e, "price_change", "The airline booked at another price", ctx)
        hold_id = place_hold(s, price.wallet.id, price.amount, f"Booking hold ({booking_id}), airline's price",
                             price.agency_name, BOOKING_MODEL, booking_id, expires_at=e["expires_at"])
        _record(s, booking_id=booking_id, key=e["reservation_key"], agency_id=price.agency_id, wallet_id=price.wallet.id,
                tier=price.tier, action=HOLD, amount=price.amount, fare_amount=price.fare_amount,
                fare_currency=price.fare_currency, rate_value=price.rate, hold_id=hold_id, event="booking", ctx=ctx)


def _cannot_hold(s: Store, entry: Dict[str, Any], amount: Decimal) -> bool:
    """The money already held for the booking counts too."""
    return lock_wallet(s, int(entry["wallet_id"])).available + D(entry["amount"]) < amount


def held_for(booking_id: int, agency_id: int, store: Optional[Store] = None) -> Decimal:
    """What is on hold in this agency's own wallet for the booking."""
    def run(s: Store) -> Decimal:
        return sum((D(e["amount"]) for e in _open_hold_entries(s, booking_id=booking_id, event="booking")
                    if int(e["agency_id"]) == agency_id), ZERO)
    return in_transaction(store, run)


def cancel_reservation(reservation_key: str, why: str, ctx: Context, store: Optional[Store] = None) -> None:
    def run(s: Store) -> None:
        for e in _open_hold_entries(s, key=reservation_key):
            if e["booking_id"] is None:
                _release_entry(s, e, "cancel", why, ctx)
    in_transaction(store, run, ctx)


def keep_reservation(reservation_key: Optional[str], store: Optional[Store] = None) -> None:
    """The booking's answer was lost: its hold stays another day, until a person has looked at the airline."""
    def run(s: Store) -> None:
        until = s.now() + datetime.timedelta(hours=UNKNOWN_HOLD_HOURS)
        for e in _open_hold_entries(s, key=reservation_key):
            extend_hold(s, int(e["wallet_hold_id"]), until)
    if reservation_key:
        in_transaction(store, run)


def release_holds(booking_id: int, event: str, note: Optional[str], ctx: Context, store: Optional[Store] = None) -> int:
    def run(s: Store) -> int:
        entries = _open_hold_entries(s, booking_id=booking_id)
        for e in entries:
            _release_entry(s, e, event, note, ctx)
        return len(entries)
    return in_transaction(store, run, ctx)


def keep_holds_until(booking_id: int, time_limit: datetime.datetime, store: Optional[Store] = None) -> int:
    """The airline gave more time: the booking's hold must not end before it. Never makes a hold shorter."""
    def run(s: Store) -> int:
        entries = [e for e in _open_hold_entries(s, booking_id=booking_id, event="booking")
                   if e["expires_at"] and s.now().isoformat(sep=" ") <= str(e["expires_at"]) < time_limit.isoformat(sep=" ")]
        for e in entries:
            extend_hold(s, int(e["wallet_hold_id"]), time_limit)
        return len(entries)
    return in_transaction(store, run)


def expire_holds(store: Optional[Store] = None) -> int:
    """Releases holds whose time limit passed (scheduled job). Returns how many."""
    def run(s: Store) -> int:
        due = s.rows(
            "SELECT e.id, e.booking_id, e.reservation_key, e.agency_id, e.wallet_id, e.tier, e.amount, e.fare_amount, "
            "       e.fare_currency, e.exchange_rate, e.wallet_hold_id "
            "  FROM fin_booking_wallet_entries e JOIN fin_wallet_holds h ON h.id = e.wallet_hold_id "
            " WHERE e.action = 'hold' AND h.cleared_at IS NULL AND h.expires_at IS NOT NULL AND h.expires_at < :now",
            now=s.now())
        for e in due:
            _release_entry(s, e, "expiry", "Booking time limit passed", Context(channel="job:expire_holds"))
        return len(due)
    return in_transaction(store, run)


# ── Ticket issue ─────────────────────────────────────────────────────────────

def _post_fee(s: Store, *, event: str, b: Dict[str, Any], agency_id: int, wallet_id: int, fee: "fees.Fee",
              ticket_ids: Sequence[Optional[int]], key: str, ctx: Context) -> Optional[journal.Posted]:
    """Our service fee as its own entry: Dr 2100 agency wallet / Cr 4300, split across the tickets."""
    if fee.amount <= 0:
        return None
    existing = journal.find(s, key)
    if existing:
        return existing
    targets = list(ticket_ids) or [None]
    lines: List[Line] = []
    for tid, part in zip(targets, split(fee.amount, [1] * len(targets))):
        if part <= 0:
            continue
        common = dict(ticket_id=tid, component=f"{event}_fee", memo=fee.name)
        lines.append(Line(AGENCY_WALLETS, debit=part, agency_id=agency_id, wallet_id=wallet_id, **common))
        lines.append(Line(fees.SERVICE_FEES, credit=part, **common))
    fee_ctx = Context(**{**ctx.to_dict(), "policy_version": fee.policy_version})
    posted = journal.post(s, Entry(event_type=f"{event}_fee", idempotency_key=key, lines=lines, booking_id=b["id"],
                                   description=f"{event.capitalize()} fee — {b['pnr_code']}", source_type=BOOKING_MODEL,
                                   source_id=b["id"], context=fee_ctx))
    tx_id = move(s, wallet_id, -fee.amount, TX_FEE, f"{event.capitalize()} fee — {b['pnr_code']}", agency_name(s, agency_id),
                 ref_type=BOOKING_MODEL, ref_id=b["id"], meta={"booking_id": b["id"], "fee": event}, allow_overdraft=True)
    _record(s, booking_id=b["id"], agency_id=agency_id, wallet_id=wallet_id, tier=TIER_PLATFORM, action=DEBIT,
            amount=fee.amount, transaction_id=tx_id, journal_entry_id=posted.entry_id, event=f"{event}_fee", ctx=ctx,
            note=fee.name)
    return posted


def _hold_up_to(s: Store, b: Dict[str, Any], t: Tier, target: Any, held: Dict[int, Any], event: str, label: str,
                ctx: Context) -> Any:
    """Places a hold for whatever part of `target` isn't already held on this wallet. Returns the shortfall held."""
    shortfall = q4(D(target) - held[t.wallet.id])
    if shortfall > 0:
        hold_id = place_hold(s, t.wallet.id, shortfall, f"{label} ({b['pnr_code']})", t.agency_name,
                             ref_type=BOOKING_MODEL, ref_id=b["id"],
                             expires_at=s.now() + datetime.timedelta(minutes=ISSUE_HOLD_MINUTES))
        _record(s, booking_id=b["id"], agency_id=t.agency_id, wallet_id=t.wallet.id, tier=t.tier, action=HOLD,
                amount=shortfall, fare_currency=t.fare_currency, rate_value=t.rate, hold_id=hold_id, event=event, ctx=ctx)
        held[t.wallet.id] += shortfall
    return max(ZERO, shortfall)


def prepare_issue(booking_id: int, acting_agency_id: int, fare_amount: Any, fare_currency: str, ctx: Context,
                  upfront: Any = None, store: Optional[Store] = None) -> List[Dict[str, Any]]:
    """
    Before the supplier is called: make sure each tier has the issued price (+ our issue fee) on hold.
    Money already held for the booking counts; only the shortfall is held now (402 if it isn't available).
    The supplier account must cover the cost: a short prepaid deposit or a full credit line refuses (409).
    `upfront` (pay later) holds only that part of the platform price; the rest becomes pay-later receivable.
    """
    def run(s: Store) -> List[Dict[str, Any]]:
        b = _booking(s, booking_id)
        held: Dict[int, Any] = defaultdict(lambda: ZERO)
        for e in _open_hold_entries(s, booking_id=booking_id):
            held[int(e["wallet_id"])] += D(e["amount"])
        tiers, issue_fee = _issue_tiers(s, booking_id, acting_agency_id, fare_amount, fare_currency)
        platform = next(t for t in tiers if t.tier == TIER_PLATFORM)
        suppliers.assert_can_issue(s, suppliers.require_for_booking(s, b), platform.amount, f"PNR {b['pnr_code']}")
        out = []
        for t in tiers:
            _assert_base_currency(t)
            if t.tier == TIER_PLATFORM:
                pays_now = q4(upfront) if upfront is not None else t.amount
                target = pays_now + issue_fee.amount
            else:
                target = t.amount
            shortfall = _hold_up_to(s, b, t, target, held, "ticket_issue", "Ticket issue hold", ctx)
            out.append({"tier": t.tier, "agency_id": t.agency_id, "amount": str(t.amount),
                        "fee": str(issue_fee.amount) if t.tier == TIER_PLATFORM else "0",
                        "currency": t.wallet.currency, "newly_held": str(shortfall)})
        return out
    return in_transaction(store, run, ctx)


def _issue_tiers(s: Store, booking_id: int, acting_agency_id: int, fare_amount: Any, fare_currency: str) -> Tuple[List[Tier], Any]:
    """What each agency pays when the whole booking is issued, and our issue fee (paid by the main agency)."""
    pax = _pax_count(s, booking_id)
    tiers = quote(s, acting_agency_id, fare_amount, fare_currency, pax)
    platform = next(t for t in tiers if t.tier == TIER_PLATFORM)
    return tiers, fees.compute(s, fees.ISSUE, platform.agency_id, platform.amount, booking_id, tickets=pax)


def issue_cost(booking_id: int, acting_agency_id: int, fare_amount: Any, fare_currency: str,
               store: Optional[Store] = None) -> List[Dict[str, Any]]:
    """
    What prepare_issue would take, without taking it. Per agency: amount, fee, wallet balance, and `short`: the money
    missing after what is already on hold for this booking.
    """
    def run(s: Store) -> List[Dict[str, Any]]:
        held: Dict[int, Any] = defaultdict(lambda: ZERO)
        for e in _open_hold_entries(s, booking_id=booking_id):
            held[int(e["wallet_id"])] += D(e["amount"])
        tiers, issue_fee = _issue_tiers(s, booking_id, acting_agency_id, fare_amount, fare_currency)
        costs = []
        for t in tiers:
            fee = issue_fee.amount if t.tier == TIER_PLATFORM else ZERO
            to_hold = max(ZERO, q4(t.amount + fee - held[t.wallet.id]))
            costs.append({"agency_id": t.agency_id, "amount": t.amount, "fee": fee, "balance": t.wallet.balance,
                          "short": max(ZERO, q4(to_hold - t.wallet.available)) if to_hold else ZERO})
        return costs
    return in_transaction(store, run)


def cost_of(costs: List[Dict[str, Any]], agency_id: Optional[int]) -> Dict[str, Any]:
    """The part of this agency. Our staff see the main agency's: the one we charge."""
    return next((cost for cost in costs if cost["agency_id"] == agency_id), costs[0])


def hold_missing_tickets(booking_id: int, acting_agency_id: int, fare_amount: Any, fare_currency: str, ctx: Context,
                         upfront: Any = None, store: Optional[Store] = None) -> None:
    """Some passengers got no ticket: hold their part of the price until the case is settled."""
    def run(s: Store) -> None:
        b = _booking(s, booking_id)
        shares = passenger_shares.load(s, booking_id, s.rows(
            "SELECT passenger_id, total_amount FROM at_flight_tickets WHERE booking_id = :b AND status = 'ISSUED' "
            "AND ticket_number IS NOT NULL", b=booking_id))
        held: Dict[int, Any] = defaultdict(lambda: ZERO)
        for e in _open_hold_entries(s, booking_id=booking_id):
            held[int(e["wallet_id"])] += D(e["amount"])
        tiers = quote(s, acting_agency_id, fare_amount, fare_currency, len(shares), already_issued=True)
        charges = shares.charges(tiers[0].amount, _booking_earnings(s, booking_id))
        for t in tiers:
            pays_now = min(D(upfront), t.amount) if upfront is not None and t.tier == TIER_PLATFORM else t.amount
            parts = split(pays_now, charges)
            _hold_up_to(s, b, t, sum((parts[i] for i in shares.others), ZERO), held, "ticket_issue",
                        "Hold for missing tickets", ctx)
    in_transaction(store, run, ctx)


def release_issue_holds(booking_id: int, ctx: Context, store: Optional[Store] = None) -> None:
    """The supplier refused to issue: give back the extra hold placed for the issue (the booking hold stays)."""
    def run(s: Store) -> None:
        for e in _open_hold_entries(s, booking_id=booking_id, event="ticket_issue"):
            _release_entry(s, e, "ticket_issue", "Issue not completed", ctx)
    in_transaction(store, run, ctx)


def mark_issue_unknown(booking_id: int, store: Optional[Store] = None) -> None:
    """The supplier timed out: we don't know if tickets exist, so keep every hold until it is resolved."""
    def run(s: Store) -> None:
        until = s.now() + datetime.timedelta(hours=UNKNOWN_HOLD_HOURS)
        for e in _open_hold_entries(s, booking_id=booking_id):
            extend_hold(s, int(e["wallet_hold_id"]), until)
    in_transaction(store, run)


def _charged_ticket_ids(store: Store, booking_id: int) -> set:
    return {int(r["ticket_id"]) for r in store.rows(
        "SELECT DISTINCT l.ticket_id FROM fin_journal_lines l JOIN fin_accounts a ON a.id = l.account_id "
        " WHERE l.ticket_id IN (SELECT id FROM at_flight_tickets WHERE booking_id = :b) AND a.code IN (:w, :r) AND l.debit > 0 "
        "   AND (l.component IS NULL OR l.component NOT LIKE '%_fee')",
        b=booking_id, w=AGENCY_WALLETS, r=PAY_LATER_RECEIVABLE)}


def settle_issue(booking_id: int, acting_agency_id: int, fare_amount: Any, fare_currency: str, ctx: Context,
                 pay_later: Optional[Dict[str, Any]] = None, store: Optional[Store] = None) -> Dict[str, Any]:
    """
    After the supplier issued: release the holds, debit each tier and post the journal (one entry per
    ledger, lines per ticket, invoice), then our issue fee. Idempotent — tickets already charged are never
    charged again. `pay_later` = {mode, upfront, deadline_at, departure_at}: the platform tier pays the
    upfront from its wallet and the rest is Dr 1210 pay-later receivable (fin_pay_later row opened).
    """
    def run(s: Store) -> Dict[str, Any]:
        b = _booking(s, booking_id)
        tickets = s.rows("SELECT id, ticket_number, passenger_id, total_amount FROM at_flight_tickets "
                         "WHERE booking_id = :b AND status = 'ISSUED' AND ticket_number IS NOT NULL ORDER BY id",
                         b=booking_id)
        if not tickets:
            raise WalletError(f"No issued tickets are recorded for booking {booking_id}; the charge can't be posted yet.",
                              code="tickets_not_recorded", http_status=409)
        charged = _charged_ticket_ids(s, booking_id)
        tickets = [t for t in tickets if int(t["id"]) not in charged]
        if not tickets:
            return {"status": "already_charged"}

        key = f"ticket_issue:{booking_id}:" + ",".join(sorted(t["ticket_number"] for t in tickets))
        existing = journal.find(s, key)
        if existing:
            return {"status": "already_charged", "entry_no": existing.entry_no, "invoice": existing.doc_no}

        shares = passenger_shares.load(s, booking_id, tickets)
        tiers = quote(s, acting_agency_id, fare_amount, fare_currency, len(shares), already_issued=True)
        supplier_id = _supplier_id(s, b)
        account = suppliers.for_booking(s, b)
        result: Dict[str, Any] = {"status": "charged", "tiers": [],
                                  "supplier_account": account.name if account else None}
        platform = next(t for t in tiers if t.tier == TIER_PLATFORM)
        platform_agency = platform.agency_id
        booked = _booking_earnings(s, booking_id)
        charges, all_earnings = shares.charges(platform.amount, booked), shares.earnings(booked)
        earnings = [all_earnings[i] for i in shares.mine]

        def share(amount: Any) -> List[Any]:
            """The part of `amount` for each of these tickets."""
            parts = split(amount, charges)
            return [parts[i] for i in shares.mine]

        if sum(share(platform.amount), ZERO) <= 0:
            return {"status": "nothing_to_charge"}      # only a free infant's ticket is left
        for e in _open_hold_entries(s, booking_id=booking_id):
            _release_entry(s, e, "ticket_issue", "Released into ticket payment", ctx)

        issue_fee = fees.compute(s, fees.ISSUE, platform_agency, sum(share(platform.amount), ZERO), booking_id,
                                 tickets=len(tickets))

        for t in tiers:
            _assert_base_currency(t)
            if t.tier == TIER_SUB and t.amount <= 0:
                continue   # a sub agent its main agency gives the ticket free to owes nothing: no entry
            later = pay_later if (pay_later and t.tier == TIER_PLATFORM) else None
            parts, fare_parts = share(t.amount), share(t.fare_amount)
            due = sum(parts, ZERO)
            now_parts = share(min(q4(later["upfront"]), t.amount)) if later else parts
            later_parts = [part - now_part for part, now_part in zip(parts, now_parts)]
            pays_now, receivable = sum(now_parts, ZERO), sum(later_parts, ZERO)
            tx_id = None
            if pays_now > 0:
                tx_id = move(s, t.wallet.id, -pays_now, TX_PAYMENT, f"Ticket issued — {b['pnr_code']}", t.agency_name,
                             ref_type=BOOKING_MODEL, ref_id=booking_id,
                             meta={"booking_id": booking_id, "tier": t.tier, "pay_later": bool(later)}, allow_overdraft=True)
            lines: List[Line] = []
            for tk, part, fare_part, now_part, later_part, earned in zip(tickets, parts, fare_parts, now_parts,
                                                                          later_parts, earnings):
                ticket = dict(ticket_id=tk["id"], passenger_id=tk["passenger_id"])
                if now_part > 0:
                    lines.append(Line(AGENCY_WALLETS, debit=now_part, agency_id=t.agency_id, wallet_id=t.wallet.id,
                                      component="fare", original_amount=fare_part, original_currency=t.fare_currency,
                                      fx_rate=t.rate, memo=f"Ticket {tk['ticket_number']}", **ticket))
                if later_part > 0:
                    lines.append(Line(PAY_LATER_RECEIVABLE, debit=later_part, agency_id=t.agency_id, component="fare",
                                      memo=f"Ticket {tk['ticket_number']} (pay later)", **ticket))
                if t.tier == TIER_PLATFORM:
                    lines.extend(_platform_credits(account, supplier_id, t.agency_id, part, earned, ticket))
                else:
                    lines.append(Line(SUB_AGENT_SALES, credit=part, agency_id=platform_agency, component="fare", **ticket))
            lines = [line for line in lines if q4(line.debit) or q4(line.credit)]      # a free infant has no money to post
            invoice_total = due + (issue_fee.amount if t.tier == TIER_PLATFORM else ZERO)
            entry = Entry(
                event_type="ticket_issue", idempotency_key=key if t.tier == TIER_PLATFORM else f"{key}:sub",
                lines=lines, booking_id=booking_id, description=f"Ticket issued — {b['pnr_code']}",
                ledger=LEDGER_PLATFORM if t.tier == TIER_PLATFORM else LEDGER_SUB,
                ledger_agency_id=None if t.tier == TIER_PLATFORM else platform_agency,
                source_type=BOOKING_MODEL, source_id=booking_id, context=ctx,
                meta={"pay_later": {k: str(v) for k, v in later.items()}} if later else None,
                document=Document("invoice", t.agency_id, invoice_total, booking_id=booking_id,
                                  lines=[{"ticket": tk["ticket_number"], "amount": str(p)} for tk, p in zip(tickets, parts)]
                                  + ([{"item": issue_fee.name or "Issue fee", "amount": str(issue_fee.amount)}]
                                     if issue_fee.amount > 0 else []))
                if t.tier == TIER_PLATFORM else None,
            )
            posted = journal.post(s, entry)
            _record(s, booking_id=booking_id, agency_id=t.agency_id, wallet_id=t.wallet.id, tier=t.tier, action=CAPTURE,
                    amount=pays_now, fare_amount=sum(fare_parts, ZERO), fare_currency=t.fare_currency, rate_value=t.rate,
                    transaction_id=tx_id, journal_entry_id=posted.entry_id, event="ticket_issue", ctx=ctx,
                    note=f"pay later: {receivable} receivable" if later else None)
            tier_result = {"tier": t.tier, "agency_id": t.agency_id, "amount": str(due),
                           "entry_no": posted.entry_no, "invoice": posted.doc_no}
            if t.tier == TIER_PLATFORM:
                fee_entry = _post_fee(s, event=fees.ISSUE, b=b, agency_id=t.agency_id, wallet_id=t.wallet.id, fee=issue_fee,
                                      ticket_ids=[tk["id"] for tk in tickets], key=f"{key}:fee", ctx=ctx)
                tier_result["fee"] = str(issue_fee.amount) if fee_entry else "0"
                if later:
                    _open_pay_later(s, b, t.agency_id, later, due, pays_now, receivable)
                    tier_result.update({"pay_later": later["mode"], "upfront": str(pays_now), "outstanding": str(receivable),
                                        "deadline_at": str(later["deadline_at"])})
            result["tiers"].append(tier_result)
        return result
    return in_transaction(store, run, ctx)


def _open_pay_later(s: Store, b: Dict[str, Any], agency_id: int, later: Dict[str, Any], price, upfront, outstanding) -> None:
    now = s.now()
    found = s.row("SELECT id, status, price, upfront, outstanding FROM fin_pay_later WHERE booking_id = :b", b=b["id"])
    if found and found["status"] in ("open", "escalated"):
        # The other passengers' tickets came later: one deadline, the amounts add up
        price, upfront = D(price) + D(found["price"]), D(upfront) + D(found["upfront"])
        outstanding = D(outstanding) + D(found["outstanding"])
    values = {"agency_id": agency_id, "mode": later["mode"], "price": s4(price), "upfront": s4(upfront),
              "outstanding": s4(outstanding), "deadline_at": later["deadline_at"], "departure_at": later.get("departure_at"),
              "status": "open" if outstanding > 0 else "paid", "last_error": None, "updated_at": now}
    if found:
        s.update("fin_pay_later", int(found["id"]), values)
    else:
        s.insert("fin_pay_later", {**values, "booking_id": b["id"], "extensions": 0, "created_at": now})


def _close_pay_later(s: Store, booking_id: int, status: str) -> None:
    """After a void / refund: settle the pay-later row when nothing is left in 1210 for the booking."""
    row = s.row("SELECT id FROM fin_pay_later WHERE booking_id = :b AND status IN ('open', 'escalated')", b=booking_id)
    if not row:
        return
    left = s.scalar("SELECT COALESCE(SUM(l.debit), 0) - COALESCE(SUM(l.credit), 0) FROM fin_journal_lines l "
                    "JOIN fin_accounts a ON a.id = l.account_id WHERE l.booking_id = :b AND a.code = :r",
                    b=booking_id, r=PAY_LATER_RECEIVABLE)
    left = q4(left or 0)
    s.update("fin_pay_later", int(row["id"]), {"outstanding": s4(max(ZERO, left)),
                                               "status": status if left <= 0 else "open", "updated_at": s.now()})


# ── Void: exact reversal ─────────────────────────────────────────────────────

def _mirror(nets: List[Dict[str, Any]], ledger: str, memo: str) -> List[Line]:
    lines = []
    for r in nets:
        if r["ledger"] != ledger:
            continue
        amt = abs(r["net"])
        common = dict(agency_id=r["agency_id"], wallet_id=r["wallet_id"], supplier_id=r["supplier_id"],
                      supplier_account_id=r["supplier_account_id"], ticket_id=r["ticket_id"],
                      passenger_id=r["passenger_id"], component=r["component"], memo=memo)
        lines.append(Line(r["account"], credit=amt, **common) if r["net"] > 0 else Line(r["account"], debit=amt, **common))
    return lines


def reverse_tickets(booking_id: int, ticket_numbers: Sequence[str], release_booking_holds: bool, ctx: Context,
                    event: str = "void", store: Optional[Store] = None) -> Dict[str, Any]:
    """
    Credits back everything charged for the tickets (void) with an exact reversal of their journal lines —
    fare, issue fee and any pay-later receivable — then charges our void fee (capped at what was credited).
    """
    def run(s: Store) -> Dict[str, Any]:
        b = lock_booking(s, booking_id)
        tickets = _tickets_by_number(s, booking_id, ticket_numbers)
        key = f"{event}:{booking_id}:" + ",".join(sorted(ticket_numbers))
        existing = journal.find(s, key)
        if existing:
            return {"status": "already_posted", "entry_no": existing.entry_no, "credit_note": existing.doc_no}

        refunded = _refunded_ticket_ids(s, [int(t["id"]) for t in tickets])
        tickets = [t for t in tickets if int(t["id"]) not in refunded]
        if not tickets:
            return {"status": "already_refunded", "tiers": []}

        nets = _ticket_nets(s, [int(t["id"]) for t in tickets])
        charged = _wallet_charged(nets)
        result: Dict[str, Any] = {"status": "credited" if nets else "nothing_charged", "tiers": []}
        for ledger in (LEDGER_PLATFORM, LEDGER_SUB):
            lines = _mirror(nets, ledger, f"{event.capitalize()} of {', '.join(ticket_numbers)}")
            if not lines:
                continue
            wallets_here = {w: c for (lg, w), c in charged.items() if lg == ledger}
            first = next(iter(wallets_here.values()), None)
            doc_agency = first["agency_id"] if first else next((r["agency_id"] for r in nets if r["ledger"] == ledger), None)
            posted = journal.post(s, Entry(
                event_type=event, idempotency_key=key if ledger == LEDGER_PLATFORM else f"{key}:sub",
                lines=lines, booking_id=booking_id, description=f"{event.capitalize()} — {b['pnr_code']}",
                ledger=ledger, ledger_agency_id=first["ledger_agency_id"] if first else None,
                source_type=BOOKING_MODEL, source_id=booking_id, context=ctx,
                document=Document("credit_note", doc_agency,
                                  sum((c["net"] for c in wallets_here.values()), ZERO), booking_id=booking_id)
                if ledger == LEDGER_PLATFORM else None))
            for wallet_id, c in wallets_here.items():
                tier = TIER_PLATFORM if ledger == LEDGER_PLATFORM else TIER_SUB
                tx_id = move(s, wallet_id, c["net"], TX_REFUND, f"{event.capitalize()} — {b['pnr_code']}",
                             str(c["agency_id"]), ref_type=BOOKING_MODEL, ref_id=booking_id,
                             meta={"booking_id": booking_id, "tier": tier, "tickets": list(ticket_numbers)})
                _record(s, booking_id=booking_id, agency_id=c["agency_id"], wallet_id=wallet_id, tier=tier, action=CREDIT,
                        amount=c["net"], transaction_id=tx_id, journal_entry_id=posted.entry_id,
                        ticket_id=tickets[0]["id"] if len(tickets) == 1 else None, event=event, ctx=ctx)
                tier_result = {"tier": tier, "agency_id": c["agency_id"], "amount": str(c["net"]),
                               "entry_no": posted.entry_no, "credit_note": posted.doc_no}
                if tier == TIER_PLATFORM and event == "void":
                    void_fee = fees.compute(s, fees.VOID, c["agency_id"], c["net"], booking_id, tickets=len(tickets), cap=c["net"])
                    if _post_fee(s, event=fees.VOID, b=b, agency_id=c["agency_id"], wallet_id=wallet_id, fee=void_fee,
                                 ticket_ids=[t["id"] for t in tickets], key=f"{key}:fee", ctx=ctx):
                        tier_result["fee"] = str(void_fee.amount)
                result["tiers"].append(tier_result)
        _close_pay_later(s, booking_id, "voided")
        if release_booking_holds:
            for e in _open_hold_entries(s, booking_id=booking_id):
                _release_entry(s, e, event, None, ctx)
        return result
    return in_transaction(store, run, ctx)


# ── Refund ───────────────────────────────────────────────────────────────────

def _credit_note_lines(refund_bdt: Decimal, tax_bdt: Optional[Decimal], recall: Decimal,
                       to_review: Decimal, markup: Decimal) -> List[Dict[str, Any]]:
    """How the airline's refund became the amount on the credit note."""
    if tax_bdt is None:
        lines = [("Refund from the airline", refund_bdt)]
    else:
        lines = [("Fare from the airline", refund_bdt - tax_bdt), ("Taxes from the airline", tax_bdt)]
    lines += [("Commission taken back", -recall), ("Above what was paid", -to_review), ("Service charge returned", markup)]
    return [{"item": item, "amount": str(amount)} for item, amount in lines if amount != 0]


def _was_charged(store: Store, tickets: List[Dict[str, Any]]) -> bool:
    """The books know these tickets, even when everything charged for them was already given back."""
    if not tickets:
        return False
    clause, params = _ids_clause("t", [int(t["id"]) for t in tickets])
    return bool(store.scalar(f"SELECT COUNT(*) FROM fin_journal_lines WHERE ticket_id IN ({clause})", **params))


def _post_refund_to_review(s: Store, b: Dict[str, Any], account: Optional[suppliers.SupplierAccount],
                           supplier_id: Optional[int], amount: Decimal, tickets: List[Dict[str, Any]], key: str,
                           meta: Dict[str, Any], ctx: Context) -> None:
    """The supplier owes us this money but no agency paid it: it waits in Suspense until finance decides."""
    ticket_id = int(tickets[0]["id"]) if len(tickets) == 1 else None
    memo = "The airline refunded more than the agency paid"
    common = dict(ticket_id=ticket_id, component="refund_above_paid", memo=memo)
    journal.post(s, Entry(
        event_type="refund", idempotency_key=f"{key}:review", booking_id=b["id"], source_type=BOOKING_MODEL,
        source_id=b["id"], context=ctx, meta=meta, description=f"Refund to review — {b['pnr_code']}",
        lines=[Line(account.refund_account if account else SUPPLIER_PAYABLES, debit=amount, supplier_id=supplier_id,
                    supplier_account_id=account.id if account else None, **common),
               Line(SUSPENSE, credit=amount, **common)]))
    write_log(f"Refund on {b['pnr_code']}: the airline returned BDT {amount} more than the agency paid. It waits in "
              f"Suspense ({SUSPENSE}) for finance.", source="finance.booking", type="critical")


def refund_tickets(booking_id: int, ticket_numbers: Sequence[str], net_refund: Any, refund_currency: str,
                   ctx: Context, store: Optional[Store] = None, reference: Optional[str] = None,
                   tax: Any = None, airline_cancelled: bool = False) -> Dict[str, Any]:
    """
    Credits the supplier's refund for the tickets. The main agency gets the refund — first settling any
    pay-later receivable (1210), then crediting its wallet — never more than it was charged; then our
    refund fee (capped at what was credited). Its sub agent gets the same fare amount back, never more than
    it paid — the main agency keeps its own markup on a voluntary refund (blueprint default).
    `reference` is the airline's refund number: a later refund of the same tickets (unused taxes returned
    weeks after the fare) posts under its own reference; the same reference posts once per ticket.
    `tax` is the part of the refund that is taxes, None when the airline doesn't say: no commission is earned on
    taxes, so none is taken back from them. What the airline returns above all that goes to Suspense (`to_review`),
    for finance to decide.
    `airline_cancelled`: the passenger didn't ask for this refund, so our markup goes back too and no refund fee is
    taken. AIT stays as it is.
    """
    def run(s: Store) -> Dict[str, Any]:
        b = lock_booking(s, booking_id)
        tickets = _tickets_by_number(s, booking_id, ticket_numbers)
        plain = plain_reference(reference)
        key = f"refund:{booking_id}:" + ",".join(sorted(ticket_numbers)) + (f":{plain}" if plain else "")
        existing = journal.find(s, key)
        if existing:
            return {"status": "already_posted", "entry_no": existing.entry_no, "credit_note": existing.doc_no}
        same_refund = _refund_with_reference(s, [int(t["id"]) for t in tickets], plain)
        if same_refund:
            return {"status": "already_posted", "entry_no": same_refund["entry_no"], "credit_note": None}

        refund_bdt = q4(D(net_refund) * rate(s, refund_currency, BASE_CURRENCY))
        nets = _ticket_nets(s, [int(t["id"]) for t in tickets])
        charged = _wallet_charged(nets)
        supplier_id = _supplier_id(s, b)
        charged_to = next((r["supplier_account_id"] for r in nets
                           if r["ledger"] == LEDGER_PLATFORM and r["supplier_account_id"]), None)
        account = suppliers.get(s, int(charged_to)) if charged_to else suppliers.for_booking(s, b)
        result: Dict[str, Any] = {"status": "nothing_charged", "tiers": []}
        if refund_bdt <= 0:
            result["status"] = "no_refund"
            return result

        # Per ticket, what the platform tier still carries: wallet charge (2100) and pay-later receivable (1210),
        # and on a net-charged booking the agent commission given (5100) and the supplier's earned (4100)
        fare_only = [r for r in nets if not str(r["component"] or "").endswith("_fee")]
        owed: Dict[Any, Dict[str, Any]] = defaultdict(lambda: {"wallet": ZERO, "receivable": ZERO})
        given: Dict[Any, Decimal] = defaultdict(lambda: ZERO)
        earned: Dict[Any, Decimal] = defaultdict(lambda: ZERO)
        markup: Dict[Any, Decimal] = defaultdict(lambda: ZERO)
        platform_wallet = platform_agency = None
        # Net every line of a ticket first (a later payment may sit in another group), then keep what is positive
        for r in fare_only:
            if r["ledger"] != LEDGER_PLATFORM:
                continue
            if r["account"] == AGENCY_WALLETS:
                owed[r["ticket_id"]]["wallet"] += r["net"]
                if r["wallet_id"] is not None:
                    platform_wallet, platform_agency = r["wallet_id"], r["agency_id"]
            elif r["account"] == PAY_LATER_RECEIVABLE:
                owed[r["ticket_id"]]["receivable"] += r["net"]
                platform_agency = platform_agency or r["agency_id"]
            elif r["account"] == AGENCY_DISCOUNTS:
                given[r["ticket_id"]] += r["net"]
            elif r["account"] == COMMISSION_INCOME:
                earned[r["ticket_id"]] -= r["net"]
            elif r["account"] == MARKUP_INCOME:
                markup[r["ticket_id"]] -= r["net"]
        for v in owed.values():
            v["wallet"], v["receivable"] = max(ZERO, v["wallet"]), max(ZERO, v["receivable"])
        given = {tid: amount for tid, amount in given.items() if amount > 0}
        earned = {tid: amount for tid, amount in earned.items() if amount > 0}
        markup = {tid: amount for tid, amount in markup.items() if amount > 0 and tid in owed}
        total_given = sum(given.values(), ZERO)
        pricing = _pricing_of_tickets(s, booking_id, tickets)
        tax_bdt = None if tax is None else min(refund_bdt, q4(D(tax) * rate(s, refund_currency, BASE_CURRENCY)))
        fare_returned = _part_of_fare_returned(pricing, tickets, refund_bdt, tax_bdt)
        recall = _commission_recall(pricing, fare_returned, total_given, refund_bdt)
        agency_refund = q4(refund_bdt - recall)
        if platform_wallet is None and platform_agency:
            w = s.row("SELECT id FROM fin_wallets WHERE payable_type = :t AND payable_id = :a AND deleted_at IS NULL",
                      t="App\\Modules\\Agent\\Models\\Agency", a=platform_agency)
            platform_wallet = int(w["id"]) if w else None

        meta = {"supplier_refund": str(net_refund), "currency": refund_currency.upper(), "reference": reference,
                "airline_cancelled": airline_cancelled}
        total_owed = sum((v["wallet"] + v["receivable"] for v in owed.values()), ZERO)
        to_review = refund_bdt if _was_charged(s, tickets) else ZERO
        markup_back: Dict[Any, Decimal] = {}
        if total_owed > 0 and platform_wallet:
            from_airline = min(agency_refund, q4(total_owed))
            # What the cap keeps from the agency is commission it doesn't get to keep
            recall = min(total_given, q4(refund_bdt - from_airline))
            to_review = q4(refund_bdt - from_airline - recall)
            if airline_cancelled:
                markup_back = _markup_to_return(pricing, refund_bdt, markup, q4(total_owed) - from_airline)
            markup_total = sum(markup_back.values(), ZERO)
            amount = q4(from_airline + markup_total)
            ticket_ids = list(owed)
            airline_parts = split(from_airline, [owed[t]["wallet"] + owed[t]["receivable"] for t in ticket_ids])
            lines: List[Line] = []
            to_wallet = ZERO
            for tid, airline_part in zip(ticket_ids, airline_parts):
                markup_part = markup_back.get(tid, ZERO)
                part = q4(airline_part + markup_part)
                if part <= 0:
                    continue
                to_receivable = min(part, owed[tid]["receivable"])
                to_this_wallet = q4(part - to_receivable)
                if airline_part > 0:
                    lines.append(Line(account.refund_account if account else SUPPLIER_PAYABLES, debit=airline_part,
                                      supplier_id=supplier_id, supplier_account_id=account.id if account else None,
                                      ticket_id=tid, component="refund"))
                if markup_part > 0:
                    lines.append(Line(MARKUP_INCOME, debit=markup_part, agency_id=platform_agency, ticket_id=tid,
                                      component="markup_returned"))
                if to_receivable > 0:
                    lines.append(Line(PAY_LATER_RECEIVABLE, credit=to_receivable, agency_id=platform_agency, ticket_id=tid,
                                      component="refund", memo="Settles the pay-later receivable"))
                if to_this_wallet > 0:
                    lines.append(Line(AGENCY_WALLETS, credit=to_this_wallet, agency_id=platform_agency,
                                      wallet_id=platform_wallet, ticket_id=tid, component="refund",
                                      original_currency=refund_currency.upper()))
                to_wallet += to_this_wallet
            if recall > 0:
                lines.extend(_recall_lines(account, supplier_id, platform_agency, recall, given))
            if pricing and earned:
                supplier_recall = _booked_part(pricing, "supplier_commission", fare_returned,
                                                        sum(earned.values(), ZERO))
                lines.extend(_supplier_recall_lines(account, supplier_id, supplier_recall, earned))
            posted = journal.post(s, Entry(
                event_type="refund", idempotency_key=key, lines=lines, booking_id=booking_id,
                description=f"Refund — {b['pnr_code']}", source_type=BOOKING_MODEL, source_id=booking_id, context=ctx,
                meta=meta,
                document=Document("credit_note", platform_agency, amount, booking_id=booking_id,
                                  lines=_credit_note_lines(refund_bdt, tax_bdt, recall, to_review, markup_total))))
            tier_result = {"tier": TIER_PLATFORM, "agency_id": platform_agency, "amount": str(amount),
                           "to_wallet": str(to_wallet), "commission_recalled": str(recall),
                           "markup_returned": str(markup_total), "entry_no": posted.entry_no, "credit_note": posted.doc_no}
            if to_wallet > 0:
                tx_id = move(s, platform_wallet, to_wallet, TX_REFUND, f"Refund — {b['pnr_code']}", str(platform_agency),
                             ref_type=BOOKING_MODEL, ref_id=booking_id,
                             meta={"booking_id": booking_id, "tier": TIER_PLATFORM, "tickets": list(ticket_numbers)})
                _record(s, booking_id=booking_id, agency_id=platform_agency, wallet_id=platform_wallet, tier=TIER_PLATFORM,
                        action=CREDIT, amount=to_wallet, transaction_id=tx_id, journal_entry_id=posted.entry_id,
                        ticket_id=tickets[0]["id"] if len(tickets) == 1 else None, event="refund", ctx=ctx)
                if not airline_cancelled:
                    refund_fee = fees.compute(s, fees.REFUND, platform_agency, to_wallet, booking_id, tickets=len(tickets),
                                              cap=to_wallet)
                    if _post_fee(s, event=fees.REFUND, b=b, agency_id=platform_agency, wallet_id=platform_wallet,
                                 fee=refund_fee, ticket_ids=[t["id"] for t in tickets], key=f"{key}:fee", ctx=ctx):
                        tier_result["fee"] = str(refund_fee.amount)
            result["status"] = "credited"
            result["tiers"].append(tier_result)
            _close_pay_later(s, booking_id, "refunded")

        if to_review > 0:
            _post_refund_to_review(s, b, account, supplier_id, to_review, tickets, key, meta, ctx)
            result["to_review"] = str(to_review)

        # Sub ledger: the sub agent gets the same amount back, never more than it paid
        for (ledger, wallet_id), c in sorted(charged.items()):
            if ledger != LEDGER_SUB:
                continue
            amount = min(agency_refund + sum(markup_back.values(), ZERO), q4(c["net"]))
            if amount <= 0:
                continue
            ticket_ids = list(c["by_ticket"])
            lines = []
            for tid, part in zip(ticket_ids, split(amount, [c["by_ticket"][t] for t in ticket_ids])):
                if part <= 0:
                    continue
                lines.append(Line(SUB_AGENT_SALES, debit=part, agency_id=c["ledger_agency_id"], ticket_id=tid, component="refund"))
                lines.append(Line(AGENCY_WALLETS, credit=part, agency_id=c["agency_id"], wallet_id=wallet_id, ticket_id=tid,
                                  component="refund"))
            posted = journal.post(s, Entry(
                event_type="refund", idempotency_key=f"{key}:sub", lines=lines, booking_id=booking_id,
                description=f"Refund — {b['pnr_code']}", ledger=LEDGER_SUB,
                ledger_agency_id=c["ledger_agency_id"] or platform_agency, source_type=BOOKING_MODEL, source_id=booking_id,
                context=ctx))
            tx_id = move(s, wallet_id, amount, TX_REFUND, f"Refund — {b['pnr_code']}", str(c["agency_id"]),
                         ref_type=BOOKING_MODEL, ref_id=booking_id,
                         meta={"booking_id": booking_id, "tier": TIER_SUB, "tickets": list(ticket_numbers)})
            _record(s, booking_id=booking_id, agency_id=c["agency_id"], wallet_id=wallet_id, tier=TIER_SUB, action=CREDIT,
                    amount=amount, transaction_id=tx_id, journal_entry_id=posted.entry_id,
                    ticket_id=tickets[0]["id"] if len(tickets) == 1 else None, event="refund", ctx=ctx)
            result["status"] = "credited"
            result["tiers"].append({"tier": TIER_SUB, "agency_id": c["agency_id"], "amount": str(amount),
                                    "entry_no": posted.entry_no})
        return result
    return in_transaction(store, run, ctx)


# ── Reissue (exchange) ───────────────────────────────────────────────────────

def prepare_extra(booking_id: int, amount: Any, currency: str, ctx: Context, tickets: Optional[int] = None,
                  store: Optional[Store] = None) -> None:
    """Holds an additional collection (reissue) plus our reissue fee on each tier before the airline is asked."""
    def run(s: Store) -> None:
        b = _booking(s, booking_id)
        if not b.get("agency_id"):
            raise WalletError("This booking is not linked to an agency, so its wallet can't be charged.", code="no_agency")
        tiers = quote(s, int(b["agency_id"]), max(D(amount), ZERO), currency, _pax_count(s, booking_id), apply_sub_rule=False)
        platform = next(t for t in tiers if t.tier == TIER_PLATFORM)
        reissue_fee = fees.compute(s, fees.REISSUE, platform.agency_id, platform.amount, booking_id,
                                   tickets=tickets or _pax_count(s, booking_id))
        if q4(amount) <= 0 and reissue_fee.amount <= 0:
            return
        if q4(amount) > 0:
            suppliers.assert_can_issue(s, suppliers.require_for_booking(s, b), platform.amount, f"the reissue of PNR {b['pnr_code']}")
        held: Dict[int, Any] = defaultdict(lambda: ZERO)
        for t in tiers:
            _assert_base_currency(t)
            target = t.amount + (reissue_fee.amount if t.tier == TIER_PLATFORM else ZERO)
            if target > 0:
                _hold_up_to(s, b, t, target, held, "reissue", "Reissue hold", ctx)
    in_transaction(store, run, ctx)


def release_extra_holds(booking_id: int, ctx: Context, store: Optional[Store] = None) -> None:
    def run(s: Store) -> None:
        for e in _open_hold_entries(s, booking_id=booking_id, event="reissue"):
            _release_entry(s, e, "reissue", "Reissue not completed", ctx)
    in_transaction(store, run, ctx)


def charge_extra(booking_id: int, amount: Any, currency: str, old_ticket_numbers: Sequence[str], reference: str,
                 ctx: Context, store: Optional[Store] = None, fare_difference: Any = 0) -> Dict[str, Any]:
    """
    After the airline reissued: move the old tickets' lines onto the new tickets, debit the collection
    (sub agent pays the same amount — the main agency has no reissue rule yet), then our reissue fee.
    A net-charged booking whose agent rule pays commission on reissue gets that commission on the extra
    fare (`fare_difference`, in `currency`): the agency pays less, Dr 5100 agent commission.
    """
    def run(s: Store) -> Dict[str, Any]:
        b = lock_booking(s, booking_id)
        key = f"reissue:{booking_id}:{reference}"
        existing = journal.find(s, key)
        if existing:
            return {"status": "already_posted", "entry_no": existing.entry_no, "debit_note": existing.doc_no}

        old = _tickets_by_number(s, booking_id, old_ticket_numbers)
        old_ids = [int(t["id"]) for t in old]
        new_tickets: List[Dict[str, Any]] = []
        if old_ids:
            clause, params = _ids_clause("o", old_ids)
            new_tickets = s.rows(f"SELECT id, ticket_number, passenger_id, total_amount, original_ticket_id FROM at_flight_tickets "
                                 f"WHERE original_ticket_id IN ({clause}) ORDER BY id", **params)
        replaced_by = {int(t["original_ticket_id"]): t for t in new_tickets}

        # 1. Transfer: the old tickets' lines now belong to their replacement tickets
        transfer = []
        for r in _ticket_nets(s, list(replaced_by)):
            new = replaced_by[int(r["ticket_id"])]
            amt = abs(r["net"])
            common = dict(agency_id=r["agency_id"], wallet_id=r["wallet_id"], supplier_id=r["supplier_id"],
                          supplier_account_id=r["supplier_account_id"], passenger_id=r["passenger_id"],
                          component=r["component"])
            out_side, in_side = ("credit", "debit") if r["net"] > 0 else ("debit", "credit")
            transfer.append((r["ledger"], r["ledger_agency_id"],
                             Line(r["account"], **{out_side: amt}, ticket_id=r["ticket_id"], memo="Reissued", **common),
                             Line(r["account"], **{in_side: amt}, ticket_id=new["id"], memo=f"Reissue of {r['ticket_id']}", **common)))
        for ledger in (LEDGER_PLATFORM, LEDGER_SUB):
            lines = [ln for lg, _, a, bb in transfer if lg == ledger for ln in (a, bb)]
            if lines:
                ledger_agency = next((la for lg, la, _, _ in transfer if lg == ledger), None)
                journal.post(s, Entry(event_type="reissue_transfer",
                                      idempotency_key=f"reissue_transfer:{booking_id}:{reference}:{ledger}",
                                      lines=lines, booking_id=booking_id, ledger=ledger, ledger_agency_id=ledger_agency,
                                      description=f"Reissue — {b['pnr_code']} (tickets replaced)", context=ctx))

        # 2. The additional collection, then our reissue fee
        for e in _open_hold_entries(s, booking_id=booking_id, event="reissue"):
            _release_entry(s, e, "reissue", "Released into reissue payment", ctx)
        result: Dict[str, Any] = {"status": "no_collection", "tiers": []}
        if not b.get("agency_id"):
            raise WalletError("This booking is not linked to an agency, so its wallet can't be charged.", code="no_agency")

        targets = new_tickets or []
        old_fares = {int(t["id"]): t["total_amount"] for t in old}
        weights = [old_fares[int(t["original_ticket_id"])] for t in targets] if targets else [1]
        supplier_id = _supplier_id(s, b)
        account = suppliers.for_booking(s, b)
        tiers = quote(s, int(b["agency_id"]), max(D(amount), ZERO), currency, _pax_count(s, booking_id), apply_sub_rule=False,
                      already_issued=True)
        platform = next(t for t in tiers if t.tier == TIER_PLATFORM)
        platform_agency = platform.agency_id
        fare_difference_bdt = q4(max(D(fare_difference or 0), ZERO) * rate(s, currency, BASE_CURRENCY))
        commission = _reissue_commission(_net_pricing(s, booking_id), fare_difference_bdt, platform.amount)
        for t in tiers:
            _assert_base_currency(t)
            if t.amount <= 0:
                continue
            given = commission if t.tier == TIER_PLATFORM else ZERO
            paid = q4(t.amount - given)
            tx_id = None
            if paid > 0:
                tx_id = move(s, t.wallet.id, -paid, TX_PAYMENT, f"Reissue — {b['pnr_code']}", t.agency_name,
                             ref_type=BOOKING_MODEL, ref_id=booking_id, meta={"booking_id": booking_id, "tier": t.tier},
                             allow_overdraft=True)
            lines = []
            for idx, (part, given_part) in enumerate(zip(split(t.amount, weights), split(given, weights))):
                tk = targets[idx] if targets else None
                tid = tk["id"] if tk else None
                if part - given_part > 0:
                    lines.append(Line(AGENCY_WALLETS, debit=q4(part - given_part), agency_id=t.agency_id,
                                      wallet_id=t.wallet.id, ticket_id=tid, component="reissue",
                                      original_currency=t.fare_currency, fx_rate=t.rate))
                if given_part > 0:
                    lines.append(Line(AGENCY_DISCOUNTS, debit=given_part, agency_id=t.agency_id, ticket_id=tid,
                                      component="agent_commission"))
                if t.tier == TIER_PLATFORM:
                    lines.append(_cost_line(account, supplier_id, credit=part, ticket_id=tid, component="reissue"))
                else:
                    lines.append(Line(SUB_AGENT_SALES, credit=part, agency_id=platform_agency, ticket_id=tid, component="reissue"))
            posted = journal.post(s, Entry(
                event_type="reissue", idempotency_key=key if t.tier == TIER_PLATFORM else f"{key}:sub",
                lines=lines, booking_id=booking_id, description=f"Reissue — {b['pnr_code']}",
                ledger=LEDGER_PLATFORM if t.tier == TIER_PLATFORM else LEDGER_SUB,
                ledger_agency_id=None if t.tier == TIER_PLATFORM else platform_agency,
                source_type=BOOKING_MODEL, source_id=booking_id, context=ctx,
                document=Document("debit_note", t.agency_id, paid, booking_id=booking_id)
                if t.tier == TIER_PLATFORM else None))
            _record(s, booking_id=booking_id, agency_id=t.agency_id, wallet_id=t.wallet.id, tier=t.tier, action=DEBIT,
                    amount=paid, fare_amount=t.fare_amount, fare_currency=t.fare_currency, rate_value=t.rate,
                    transaction_id=tx_id, journal_entry_id=posted.entry_id, event="reissue", ctx=ctx)
            result["status"] = "charged"
            tier_result = {"tier": t.tier, "agency_id": t.agency_id, "amount": str(paid),
                           "entry_no": posted.entry_no, "debit_note": posted.doc_no}
            if given > 0:
                tier_result["agent_commission"] = str(given)
            result["tiers"].append(tier_result)

        reissue_fee = fees.compute(s, fees.REISSUE, platform_agency, platform.amount, booking_id, tickets=len(targets) or 1)
        if _post_fee(s, event=fees.REISSUE, b=b, agency_id=platform_agency, wallet_id=platform.wallet.id, fee=reissue_fee,
                     ticket_ids=[t["id"] for t in targets], key=f"{key}:fee", ctx=ctx):
            result["fee"] = str(reissue_fee.amount)
            result["status"] = "charged"
            # The reissue record shows our fee per ticket (BDT), written with the fee entry itself
            for tk, part in zip(targets, split(reissue_fee.amount, [1] * len(targets))):
                for row in s.rows("SELECT id FROM at_flight_reissues WHERE new_ticket_id = :t", t=tk["id"]):
                    s.update("at_flight_reissues", int(row["id"]), {"service_fee": s4(part)})
        return result
    return in_transaction(store, run, ctx)
