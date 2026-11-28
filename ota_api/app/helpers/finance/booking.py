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
  reissue  Dr 2100 / Cr 2200 for the collection (debit note), plus a transfer moving the old
           ticket's lines onto the new ticket so later voids/refunds find them
Sub ledger (a main agency's books with its sub agent, ledger='sub'):
  Dr 2100 sub agent wallet / Cr 4900 sales to sub agents (agency = main agency), mirrored the same way.

Commission, markup, discount and fee lines are added here once those figures are captured; today
the agency is charged the supplier fare it confirmed, so the issue posts the fare only.

Every movement is also written to fin_booking_wallet_entries (operational trace shown on the booking)
with the journal entry id.
"""

import datetime
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.helpers.finance import journal
from app.helpers.finance.journal import (
    AGENCY_WALLETS, LEDGER_PLATFORM, LEDGER_SUB, SUB_AGENT_SALES, SUPPLIER_PAYABLES, Context, Document, Entry, Line,
)
from app.helpers.finance.money import BASE_CURRENCY, D, ZERO, q4, s4, split
from app.helpers.finance.pricing import TIER_PLATFORM, TIER_SUB, Tier, quote, rate
from app.helpers.finance.store import Store, finance_transaction, new_uuid
from app.helpers.finance.wallets import (
    TX_PAYMENT, TX_REFUND, WalletError, extend_hold, move, place_hold, release_hold,
)

BOOKING_MODEL = "App\\Modules\\Flight\\Models\\AtBooking"

HOLD, RELEASE, CAPTURE, DEBIT, CREDIT = "hold", "release", "capture", "debit", "credit"

ISSUE_HOLD_MINUTES = 30
UNKNOWN_HOLD_HOURS = 24


def _in_tx(store: Optional[Store], fn: Callable[[Store], Any]) -> Any:
    if store is not None:
        return fn(store)
    with finance_transaction() as s:
        return fn(s)


# ── Lookups ──────────────────────────────────────────────────────────────────

def _booking(store: Store, booking_id: int) -> Dict[str, Any]:
    row = store.row("SELECT id, pnr_code, agency_id, gds_source FROM at_bookings WHERE id = :id", id=booking_id)
    if not row:
        raise WalletError(f"Booking {booking_id} does not exist", code="no_booking")
    return row


def _supplier_id(store: Store, booking: Dict[str, Any]) -> Optional[int]:
    if not booking.get("gds_source"):
        return None
    found = store.scalar("SELECT id FROM suppliers WHERE code = :c AND deleted_at IS NULL", c=booking["gds_source"])
    return int(found) if found else None


def _pax_count(store: Store, booking_id: int) -> int:
    return max(1, int(store.scalar("SELECT COUNT(*) FROM at_booking_passengers WHERE booking_id = :b",
                                   b=booking_id) or 0))


def _tickets_by_number(store: Store, booking_id: int, numbers: Sequence[str]) -> List[Dict[str, Any]]:
    if not numbers:
        return []
    params = {f"n{i}": n for i, n in enumerate(numbers)}
    placeholders = ", ".join(f":n{i}" for i in range(len(numbers)))
    return store.rows(f"SELECT id, ticket_number, passenger_id, total_amount, original_ticket_id FROM at_flight_tickets "
                      f"WHERE booking_id = :b AND ticket_number IN ({placeholders}) ORDER BY id", b=booking_id, **params)


def _ids_clause(name: str, ids: Sequence[int]) -> Tuple[str, Dict[str, Any]]:
    params = {f"{name}{i}": v for i, v in enumerate(ids)}
    return ", ".join(f":{name}{i}" for i in range(len(ids))), params


def _ticket_nets(store: Store, booking_id: int, ticket_ids: Sequence[int]) -> List[Dict[str, Any]]:
    """Net of every journal line attributed to these tickets, per ledger/account/party/ticket/component."""
    if not ticket_ids:
        return []
    clause, params = _ids_clause("t", ticket_ids)
    rows = store.rows(
        "SELECT e.ledger, e.ledger_agency_id, a.code AS account, l.agency_id, l.wallet_id, l.supplier_id, "
        "       l.ticket_id, l.passenger_id, l.component, SUM(l.debit) AS dr, SUM(l.credit) AS cr "
        "  FROM fin_journal_lines l JOIN fin_journal_entries e ON e.id = l.entry_id "
        "  JOIN fin_accounts a ON a.id = l.account_id "
        f" WHERE l.booking_id = :b AND l.ticket_id IN ({clause}) "
        " GROUP BY e.ledger, e.ledger_agency_id, a.code, l.agency_id, l.wallet_id, l.supplier_id, "
        "          l.ticket_id, l.passenger_id, l.component", b=booking_id, **params)
    out = []
    for r in rows:
        net = q4(D(r["dr"]) - D(r["cr"]))
        if net != 0:
            out.append({**r, "net": net})
    return out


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
    return _in_tx(store, run)


def attach(reservation_key: str, booking_id: int, pnr: Optional[str], expires_at: Optional[datetime.datetime],
           store: Optional[Store] = None) -> None:
    """Links a reservation's holds to the booking the supplier created."""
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
    _in_tx(store, run)


def cancel_reservation(reservation_key: str, why: str, ctx: Context, store: Optional[Store] = None) -> None:
    def run(s: Store) -> None:
        for e in _open_hold_entries(s, key=reservation_key):
            if e["booking_id"] is None:
                _release_entry(s, e, "cancel", why, ctx)
    _in_tx(store, run)


def release_holds(booking_id: int, event: str, note: Optional[str], ctx: Context, store: Optional[Store] = None) -> int:
    def run(s: Store) -> int:
        entries = _open_hold_entries(s, booking_id=booking_id)
        for e in entries:
            _release_entry(s, e, event, note, ctx)
        return len(entries)
    return _in_tx(store, run)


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
    return _in_tx(store, run)


# ── Ticket issue ─────────────────────────────────────────────────────────────

def prepare_issue(booking_id: int, acting_agency_id: int, fare_amount: Any, fare_currency: str, ctx: Context,
                  store: Optional[Store] = None) -> List[Dict[str, Any]]:
    """
    Before the supplier is called: make sure each tier has the issued price on hold. Money already held
    for the booking counts; only the shortfall is held now (refused with 402 if it isn't available).
    """
    def run(s: Store) -> List[Dict[str, Any]]:
        b = _booking(s, booking_id)
        held: Dict[int, Any] = defaultdict(lambda: ZERO)
        for e in _open_hold_entries(s, booking_id=booking_id):
            held[int(e["wallet_id"])] += D(e["amount"])
        out = []
        for t in quote(s, acting_agency_id, fare_amount, fare_currency, _pax_count(s, booking_id)):
            _assert_base_currency(t)
            shortfall = q4(t.amount - held[t.wallet.id])
            if shortfall > 0:
                hold_id = place_hold(s, t.wallet.id, shortfall, f"Ticket issue hold ({b['pnr_code']})", t.agency_name,
                                     ref_type=BOOKING_MODEL, ref_id=booking_id,
                                     expires_at=s.now() + datetime.timedelta(minutes=ISSUE_HOLD_MINUTES))
                _record(s, booking_id=booking_id, agency_id=t.agency_id, wallet_id=t.wallet.id, tier=t.tier,
                        action=HOLD, amount=shortfall, fare_currency=t.fare_currency, rate_value=t.rate,
                        hold_id=hold_id, event="ticket_issue", ctx=ctx)
            out.append({"tier": t.tier, "agency_id": t.agency_id, "amount": str(t.amount),
                        "currency": t.wallet.currency, "newly_held": str(max(ZERO, shortfall))})
        return out
    return _in_tx(store, run)


def release_issue_holds(booking_id: int, ctx: Context, store: Optional[Store] = None) -> None:
    """The supplier refused to issue: give back the extra hold placed for the issue (the booking hold stays)."""
    def run(s: Store) -> None:
        for e in _open_hold_entries(s, booking_id=booking_id, event="ticket_issue"):
            _release_entry(s, e, "ticket_issue", "Issue not completed", ctx)
    _in_tx(store, run)


def mark_issue_unknown(booking_id: int, store: Optional[Store] = None) -> None:
    """The supplier timed out: we don't know if tickets exist, so keep every hold until it is resolved."""
    def run(s: Store) -> None:
        until = s.now() + datetime.timedelta(hours=UNKNOWN_HOLD_HOURS)
        for e in _open_hold_entries(s, booking_id=booking_id):
            extend_hold(s, int(e["wallet_hold_id"]), until)
    _in_tx(store, run)


def _charged_ticket_ids(store: Store, booking_id: int) -> set:
    return {int(r["ticket_id"]) for r in store.rows(
        "SELECT DISTINCT l.ticket_id FROM fin_journal_lines l JOIN fin_accounts a ON a.id = l.account_id "
        " WHERE l.booking_id = :b AND a.code = :acct AND l.ticket_id IS NOT NULL AND l.debit > 0",
        b=booking_id, acct=AGENCY_WALLETS)}


def settle_issue(booking_id: int, acting_agency_id: int, fare_amount: Any, fare_currency: str, ctx: Context,
                 store: Optional[Store] = None) -> Dict[str, Any]:
    """
    After the supplier issued: release the holds, debit each tier and post the journal (one entry per
    ledger, lines per ticket, invoice). Idempotent — tickets already charged are never charged again.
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

        tiers = quote(s, acting_agency_id, fare_amount, fare_currency, len(tickets))
        for e in _open_hold_entries(s, booking_id=booking_id):
            _release_entry(s, e, "ticket_issue", "Released into ticket payment", ctx)

        supplier_id = _supplier_id(s, b)
        weights = [t["total_amount"] for t in tickets]
        result: Dict[str, Any] = {"status": "charged", "tiers": []}
        platform_agency = next(t.agency_id for t in tiers if t.tier == TIER_PLATFORM)

        for t in tiers:
            _assert_base_currency(t)
            tx_id = move(s, t.wallet.id, -t.amount, TX_PAYMENT, f"Ticket issued — {b['pnr_code']}", t.agency_name,
                         ref_type=BOOKING_MODEL, ref_id=booking_id,
                         meta={"booking_id": booking_id, "tier": t.tier}, allow_overdraft=True)
            parts, fare_parts = split(t.amount, weights), split(t.fare_amount, weights)
            lines: List[Line] = []
            for tk, part, fare_part in zip(tickets, parts, fare_parts):
                lines.append(Line(AGENCY_WALLETS, debit=part, agency_id=t.agency_id, wallet_id=t.wallet.id,
                                  ticket_id=tk["id"], passenger_id=tk["passenger_id"], component="fare",
                                  original_amount=fare_part, original_currency=t.fare_currency, fx_rate=t.rate,
                                  memo=f"Ticket {tk['ticket_number']}"))
                if t.tier == TIER_PLATFORM:
                    lines.append(Line(SUPPLIER_PAYABLES, credit=part, supplier_id=supplier_id, ticket_id=tk["id"],
                                      passenger_id=tk["passenger_id"], component="fare"))
                else:
                    lines.append(Line(SUB_AGENT_SALES, credit=part, agency_id=platform_agency, ticket_id=tk["id"],
                                      passenger_id=tk["passenger_id"], component="fare"))
            entry = Entry(
                event_type="ticket_issue", idempotency_key=key if t.tier == TIER_PLATFORM else f"{key}:sub",
                lines=lines, booking_id=booking_id, description=f"Ticket issued — {b['pnr_code']}",
                ledger=LEDGER_PLATFORM if t.tier == TIER_PLATFORM else LEDGER_SUB,
                ledger_agency_id=None if t.tier == TIER_PLATFORM else platform_agency,
                source_type=BOOKING_MODEL, source_id=booking_id, context=ctx,
                document=Document("invoice", t.agency_id, t.amount, booking_id=booking_id,
                                  lines=[{"ticket": tk["ticket_number"], "amount": str(p)} for tk, p in zip(tickets, parts)])
                if t.tier == TIER_PLATFORM else None,
            )
            posted = journal.post(s, entry)
            _record(s, booking_id=booking_id, agency_id=t.agency_id, wallet_id=t.wallet.id, tier=t.tier, action=CAPTURE,
                    amount=t.amount, fare_amount=t.fare_amount, fare_currency=t.fare_currency, rate_value=t.rate,
                    transaction_id=tx_id, journal_entry_id=posted.entry_id, event="ticket_issue", ctx=ctx)
            result["tiers"].append({"tier": t.tier, "agency_id": t.agency_id, "amount": str(t.amount),
                                    "entry_no": posted.entry_no, "invoice": posted.doc_no})
        return result
    return _in_tx(store, run)


# ── Void: exact reversal ─────────────────────────────────────────────────────

def _mirror(nets: List[Dict[str, Any]], ledger: str, memo: str) -> List[Line]:
    lines = []
    for r in nets:
        if r["ledger"] != ledger:
            continue
        amt = abs(r["net"])
        common = dict(agency_id=r["agency_id"], wallet_id=r["wallet_id"], supplier_id=r["supplier_id"],
                      ticket_id=r["ticket_id"], passenger_id=r["passenger_id"], component=r["component"], memo=memo)
        lines.append(Line(r["account"], credit=amt, **common) if r["net"] > 0 else Line(r["account"], debit=amt, **common))
    return lines


def reverse_tickets(booking_id: int, ticket_numbers: Sequence[str], release_booking_holds: bool, ctx: Context,
                    event: str = "void", store: Optional[Store] = None) -> Dict[str, Any]:
    """Credits back everything charged for the tickets (void) with an exact reversal of their journal lines."""
    def run(s: Store) -> Dict[str, Any]:
        b = _booking(s, booking_id)
        tickets = _tickets_by_number(s, booking_id, ticket_numbers)
        key = f"{event}:{booking_id}:" + ",".join(sorted(ticket_numbers))
        existing = journal.find(s, key)
        if existing:
            return {"status": "already_posted", "entry_no": existing.entry_no, "credit_note": existing.doc_no}

        nets = _ticket_nets(s, booking_id, [int(t["id"]) for t in tickets])
        charged = _wallet_charged(nets)
        result: Dict[str, Any] = {"status": "credited" if charged else "nothing_charged", "tiers": []}
        for ledger in (LEDGER_PLATFORM, LEDGER_SUB):
            lines = _mirror(nets, ledger, f"{event.capitalize()} of {', '.join(ticket_numbers)}")
            if not lines:
                continue
            wallets_here = {w: c for (lg, w), c in charged.items() if lg == ledger}
            first = next(iter(wallets_here.values()), None)
            posted = journal.post(s, Entry(
                event_type=event, idempotency_key=key if ledger == LEDGER_PLATFORM else f"{key}:sub",
                lines=lines, booking_id=booking_id, description=f"{event.capitalize()} — {b['pnr_code']}",
                ledger=ledger, ledger_agency_id=first["ledger_agency_id"] if first else None,
                source_type=BOOKING_MODEL, source_id=booking_id, context=ctx,
                document=Document("credit_note", first["agency_id"] if first else None,
                                  sum((c["net"] for c in wallets_here.values()), ZERO), booking_id=booking_id)
                if ledger == LEDGER_PLATFORM and first else None))
            for wallet_id, c in wallets_here.items():
                tier = TIER_PLATFORM if ledger == LEDGER_PLATFORM else TIER_SUB
                tx_id = move(s, wallet_id, c["net"], TX_REFUND, f"{event.capitalize()} — {b['pnr_code']}",
                             str(c["agency_id"]), ref_type=BOOKING_MODEL, ref_id=booking_id,
                             meta={"booking_id": booking_id, "tier": tier, "tickets": list(ticket_numbers)})
                _record(s, booking_id=booking_id, agency_id=c["agency_id"], wallet_id=wallet_id, tier=tier, action=CREDIT,
                        amount=c["net"], transaction_id=tx_id, journal_entry_id=posted.entry_id,
                        ticket_id=tickets[0]["id"] if len(tickets) == 1 else None, event=event, ctx=ctx)
                result["tiers"].append({"tier": tier, "agency_id": c["agency_id"], "amount": str(c["net"]),
                                        "entry_no": posted.entry_no, "credit_note": posted.doc_no})
        if release_booking_holds:
            for e in _open_hold_entries(s, booking_id=booking_id):
                _release_entry(s, e, event, None, ctx)
        return result
    return _in_tx(store, run)


# ── Refund ───────────────────────────────────────────────────────────────────

def refund_tickets(booking_id: int, ticket_numbers: Sequence[str], net_refund: Any, refund_currency: str,
                   ctx: Context, store: Optional[Store] = None) -> Dict[str, Any]:
    """
    Credits the supplier's refund for the tickets. The main agency gets the refund (never more than it
    was charged for them); its sub agent gets the same fare amount back, never more than it paid —
    the main agency keeps its own markup on a voluntary refund (blueprint default).
    """
    def run(s: Store) -> Dict[str, Any]:
        b = _booking(s, booking_id)
        tickets = _tickets_by_number(s, booking_id, ticket_numbers)
        key = f"refund:{booking_id}:" + ",".join(sorted(ticket_numbers))
        existing = journal.find(s, key)
        if existing:
            return {"status": "already_posted", "entry_no": existing.entry_no, "credit_note": existing.doc_no}

        refund_bdt = q4(D(net_refund) * rate(s, refund_currency, BASE_CURRENCY))
        nets = _ticket_nets(s, booking_id, [int(t["id"]) for t in tickets])
        charged = _wallet_charged(nets)
        supplier_id = _supplier_id(s, b)
        result: Dict[str, Any] = {"status": "nothing_charged", "tiers": []}
        if refund_bdt <= 0:
            result["status"] = "no_refund"
            return result

        platform_agency = next((c["agency_id"] for (lg, _), c in charged.items() if lg == LEDGER_PLATFORM), None)
        for (ledger, wallet_id), c in sorted(charged.items()):
            amount = min(refund_bdt, q4(c["net"]))
            if amount <= 0:
                continue
            ticket_ids = list(c["by_ticket"])
            parts = split(amount, [c["by_ticket"][t] for t in ticket_ids])
            lines: List[Line] = []
            for tid, part in zip(ticket_ids, parts):
                if part <= 0:
                    continue
                if ledger == LEDGER_PLATFORM:
                    lines.append(Line(SUPPLIER_PAYABLES, debit=part, supplier_id=supplier_id, ticket_id=tid, component="refund"))
                else:
                    lines.append(Line(SUB_AGENT_SALES, debit=part, agency_id=c["ledger_agency_id"], ticket_id=tid,
                                      component="refund"))
                lines.append(Line(AGENCY_WALLETS, credit=part, agency_id=c["agency_id"], wallet_id=wallet_id,
                                  ticket_id=tid, component="refund",
                                  original_amount=q4(D(net_refund) * part / amount) if amount else None,
                                  original_currency=refund_currency.upper()))
            posted = journal.post(s, Entry(
                event_type="refund", idempotency_key=key if ledger == LEDGER_PLATFORM else f"{key}:sub",
                lines=lines, booking_id=booking_id, description=f"Refund — {b['pnr_code']}", ledger=ledger,
                ledger_agency_id=None if ledger == LEDGER_PLATFORM else (c["ledger_agency_id"] or platform_agency),
                source_type=BOOKING_MODEL, source_id=booking_id, context=ctx,
                meta={"supplier_refund": str(net_refund), "currency": refund_currency.upper()},
                document=Document("credit_note", c["agency_id"], amount, booking_id=booking_id)
                if ledger == LEDGER_PLATFORM else None))
            tier = TIER_PLATFORM if ledger == LEDGER_PLATFORM else TIER_SUB
            tx_id = move(s, wallet_id, amount, TX_REFUND, f"Refund — {b['pnr_code']}", str(c["agency_id"]),
                         ref_type=BOOKING_MODEL, ref_id=booking_id,
                         meta={"booking_id": booking_id, "tier": tier, "tickets": list(ticket_numbers)})
            _record(s, booking_id=booking_id, agency_id=c["agency_id"], wallet_id=wallet_id, tier=tier, action=CREDIT,
                    amount=amount, transaction_id=tx_id, journal_entry_id=posted.entry_id,
                    ticket_id=tickets[0]["id"] if len(tickets) == 1 else None, event="refund", ctx=ctx)
            result["status"] = "credited"
            result["tiers"].append({"tier": tier, "agency_id": c["agency_id"], "amount": str(amount),
                                    "entry_no": posted.entry_no, "credit_note": posted.doc_no})
        return result
    return _in_tx(store, run)


# ── Reissue (exchange) ───────────────────────────────────────────────────────

def prepare_extra(booking_id: int, amount: Any, currency: str, ctx: Context, store: Optional[Store] = None) -> None:
    """Holds an additional collection (reissue) on each tier before the airline is asked for it."""
    def run(s: Store) -> None:
        b = _booking(s, booking_id)
        if not b.get("agency_id"):
            raise WalletError("This booking is not linked to an agency, so its wallet can't be charged.", code="no_agency")
        if q4(amount) <= 0:
            return
        for t in quote(s, int(b["agency_id"]), amount, currency, _pax_count(s, booking_id), apply_sub_rule=False):
            _assert_base_currency(t)
            hold_id = place_hold(s, t.wallet.id, t.amount, f"Reissue hold ({b['pnr_code']})", t.agency_name,
                                 ref_type=BOOKING_MODEL, ref_id=booking_id,
                                 expires_at=s.now() + datetime.timedelta(minutes=ISSUE_HOLD_MINUTES))
            _record(s, booking_id=booking_id, agency_id=t.agency_id, wallet_id=t.wallet.id, tier=t.tier, action=HOLD,
                    amount=t.amount, fare_amount=t.fare_amount, fare_currency=t.fare_currency, rate_value=t.rate,
                    hold_id=hold_id, event="reissue", ctx=ctx)
    _in_tx(store, run)


def release_extra_holds(booking_id: int, ctx: Context, store: Optional[Store] = None) -> None:
    def run(s: Store) -> None:
        for e in _open_hold_entries(s, booking_id=booking_id, event="reissue"):
            _release_entry(s, e, "reissue", "Reissue not completed", ctx)
    _in_tx(store, run)


def charge_extra(booking_id: int, amount: Any, currency: str, old_ticket_numbers: Sequence[str], reference: str,
                 ctx: Context, store: Optional[Store] = None) -> Dict[str, Any]:
    """
    After the airline reissued: move the old tickets' lines onto the new tickets, then debit the
    collection (sub agent pays the same amount — the main agency has no reissue rule yet).
    """
    def run(s: Store) -> Dict[str, Any]:
        b = _booking(s, booking_id)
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
        for r in _ticket_nets(s, booking_id, list(replaced_by)):
            new = replaced_by[int(r["ticket_id"])]
            amt = abs(r["net"])
            common = dict(agency_id=r["agency_id"], wallet_id=r["wallet_id"], supplier_id=r["supplier_id"],
                          passenger_id=r["passenger_id"], component=r["component"])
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

        # 2. The additional collection
        for e in _open_hold_entries(s, booking_id=booking_id, event="reissue"):
            _release_entry(s, e, "reissue", "Released into reissue payment", ctx)
        result: Dict[str, Any] = {"status": "no_collection", "tiers": []}
        if q4(amount) <= 0:
            return result
        if not b.get("agency_id"):
            raise WalletError("This booking is not linked to an agency, so its wallet can't be charged.", code="no_agency")

        targets = new_tickets or []
        weights = [t["total_amount"] for t in targets] if targets else [1]
        supplier_id = _supplier_id(s, b)
        tiers = quote(s, int(b["agency_id"]), amount, currency, _pax_count(s, booking_id), apply_sub_rule=False)
        platform_agency = next(t.agency_id for t in tiers if t.tier == TIER_PLATFORM)
        for t in tiers:
            _assert_base_currency(t)
            tx_id = move(s, t.wallet.id, -t.amount, TX_PAYMENT, f"Reissue — {b['pnr_code']}", t.agency_name,
                         ref_type=BOOKING_MODEL, ref_id=booking_id, meta={"booking_id": booking_id, "tier": t.tier},
                         allow_overdraft=True)
            lines = []
            for idx, part in enumerate(split(t.amount, weights)):
                tk = targets[idx] if targets else None
                tid = tk["id"] if tk else None
                lines.append(Line(AGENCY_WALLETS, debit=part, agency_id=t.agency_id, wallet_id=t.wallet.id, ticket_id=tid,
                                  component="reissue", original_currency=t.fare_currency, fx_rate=t.rate))
                if t.tier == TIER_PLATFORM:
                    lines.append(Line(SUPPLIER_PAYABLES, credit=part, supplier_id=supplier_id, ticket_id=tid, component="reissue"))
                else:
                    lines.append(Line(SUB_AGENT_SALES, credit=part, agency_id=platform_agency, ticket_id=tid, component="reissue"))
            posted = journal.post(s, Entry(
                event_type="reissue", idempotency_key=key if t.tier == TIER_PLATFORM else f"{key}:sub",
                lines=lines, booking_id=booking_id, description=f"Reissue — {b['pnr_code']}",
                ledger=LEDGER_PLATFORM if t.tier == TIER_PLATFORM else LEDGER_SUB,
                ledger_agency_id=None if t.tier == TIER_PLATFORM else platform_agency,
                source_type=BOOKING_MODEL, source_id=booking_id, context=ctx,
                document=Document("debit_note", t.agency_id, t.amount, booking_id=booking_id)
                if t.tier == TIER_PLATFORM else None))
            _record(s, booking_id=booking_id, agency_id=t.agency_id, wallet_id=t.wallet.id, tier=t.tier, action=DEBIT,
                    amount=t.amount, fare_amount=t.fare_amount, fare_currency=t.fare_currency, rate_value=t.rate,
                    transaction_id=tx_id, journal_entry_id=posted.entry_id, event="reissue", ctx=ctx)
            result["status"] = "charged"
            result["tiers"].append({"tier": t.tier, "agency_id": t.agency_id, "amount": str(t.amount),
                                    "entry_no": posted.entry_no, "debit_note": posted.doc_no})
        return result
    return _in_tx(store, run)
