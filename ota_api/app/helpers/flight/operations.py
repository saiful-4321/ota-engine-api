"""
app/helpers/flight/operations.py

Pricing, booking, post-booking and ancillary workflows behind the flight endpoints. Every money-moving action
(issue, exchange/reissue, refund) re-checks the price with the supplier through the price guard
before anything is submitted.

Each function takes the validated request, the optional `?supplier=` value and the caller
(access.Caller), and returns the response body. Every operation on an existing PNR first checks that
the caller may act on that booking (access.authorize). Errors are raised and mapped to HTTP statuses
by responses.handle_errors.

Money (app/helpers/finance): every channel books, issues, voids, refunds and reissues through
here, so the agency's wallet is held / charged / credited here — never by the calling app.
Before the supplier is called the money is reserved (refusal → HTTP 402); after the supplier acted
the posting is attempted and, if it fails, queued for retry. The result is under "wallet".
"""

import datetime
from typing import Any, Dict, List, Optional

from app.helpers.common import write_log
from app.helpers.finance import booking as money
from app.helpers.finance import hooks as money_hooks
from app.helpers.finance import paylater as money_paylater
from app.helpers.finance.journal import Context
from app.helpers.finance.store import local_now
from app.helpers.finance.wallets import WalletError
from app.helpers.flight.access import Caller, authorize, require_agency
from app.helpers.flight.logger import (
    get_booking_snapshot, log_booking, log_refund, log_reissue, log_ticket, log_ticket_status_change, to_bdt,
)
from app.helpers.flight.price_guard import (
    assert_charge_confirmed, assert_refund_confirmed, consume_quote, load_quote, save_quote,
    supplier_tolerance, update_quote,
)
from app.helpers.flight.registry import resolve_request_service, resolve_supplier
from app.utils.flight.errors import PartialExchangeError, PriceChangedError
from app.models.flight_schemas import (
    BaggageAllowanceRequest, CancelItineraryRequest, ExchangeQuoteRequest, ExchangeTicketRequest,
    FareRulesRequest, FlightBookingRequest, FlightPricingRequest, PNRDetailsRequest, QueueRequest,
    RefundQuoteRequest, RefundTicketRequest, RepricePNRRequest, SeatMapRequest, TicketingRequest,
    VoidTicketRequest,
)
from app.utils.flight import (
    format_baggage_response, format_cancel_response, format_exchange_response, format_fare_rules_response,
    format_pnr_details_response, format_pnr_response, format_pricing_response, format_refund_response,
    format_seat_map_response, format_ticketing_response,
)


def _booking(pnr: str, caller: Caller) -> Optional[Dict[str, Any]]:
    """Our record of the PNR (None when unknown), after checking the caller may act on it."""
    snapshot = get_booking_snapshot(pnr)
    authorize(caller, snapshot, pnr)
    return snapshot


def _live_tickets(svc: Any, pnr: str, snapshot: Optional[Dict[str, Any]]) -> List[str]:
    """
    Issued tickets on the PNR: what the supplier reports now, plus what our records hold as issued
    (covers a supplier listing that came back empty), minus tickets we recorded as voided/refunded/exchanged.
    """
    inactive = set((snapshot or {}).get("inactive_tickets") or [])
    live = set(svc.issued_tickets(pnr)) | set((snapshot or {}).get("issued_tickets") or [])
    return sorted(live - inactive)


def _payer(snapshot: Optional[Dict[str, Any]], caller: Caller):
    """(booking id, agency that pays). Money moves only for bookings we hold a record of, made for an agency."""
    if not snapshot:
        raise WalletError("This PNR is not in our records, so no wallet can be charged for it.", code="no_booking")
    agency_id = snapshot.get("agency_id") or caller.agency_id
    if not agency_id:
        raise WalletError("This booking is not linked to an agency, so its wallet can't be charged.", code="no_agency")
    return int(snapshot["booking_id"]), int(agency_id)


def _public_quote(quote: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in quote.items() if k not in ("context", "raw_response")}


def _client_total(price_info: Dict[str, Any]) -> Optional[float]:
    for key in ("total_fare", "totalFare", "total_amount", "total_price", "total", "numericPrice"):
        if price_info.get(key) not in (None, ""):
            try:
                return float(price_info[key])
            except (TypeError, ValueError):
                return None
    return None


# ── Pricing ──────────────────────────────────────────────────────────────────

def price_flight(request: FlightPricingRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    require_agency(caller)
    svc = resolve_request_service(request, query_supplier)
    formatted = format_pricing_response(svc.integration_provider, svc.price_flight(request))
    if isinstance(formatted, dict):
        formatted["supplier_code"] = svc.supplier_code
    return formatted


# ── Booking ──────────────────────────────────────────────────────────────────

def _verified_booking_price(svc: Any, request: FlightBookingRequest, response: Dict[str, Any]):
    """
    Compares the supplier's stored PNR fare with the client's price.
    Returns (price_check, request_to_log) — the logged request carries the supplier fare, never the client's.
    """
    booked = svc.extract_booked_price(response)
    client_total = _client_total(request.price_info)
    price_check = {
        "verified": bool(booked.get("total_fare")),
        "supplier_total": booked.get("total_fare"),
        "supplier_currency": booked.get("currency"),
        "client_total": client_total,
        "changed": False,
    }
    if not booked.get("total_fare"):
        write_log(f"[Book] Supplier price not found in {svc.supplier_code} response; recording client price",
                  source="flight.operations.book", type="warning")
        return price_check, request

    currency = booked.get("currency") or request.price_info.get("currency") or "BDT"
    price_check["changed"] = (
        client_total is not None
        and str(request.price_info.get("currency") or currency).upper() == str(currency).upper()
        and abs(client_total - booked["total_fare"]) > float(supplier_tolerance(svc))
    )
    log_request = request.copy(update={"price_info": {
        "total_fare": booked["total_fare"],
        "base_fare":  booked.get("base_fare") or 0,
        "tax_amount": booked.get("tax_amount") or 0,
        "currency":   currency,
        "trip_type":  request.price_info.get("trip_type") or request.price_info.get("tripType"),
    }})
    return price_check, log_request


def _pnr_of(formatted: Any) -> Optional[str]:
    if not isinstance(formatted, dict):
        return None
    return formatted.get("pnr") or (formatted.get("data") or {}).get("pnr")


def book(request: FlightBookingRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    """
    Creates the PNR and records it as a booking of the caller's agency, made by the acting user.
    The fare is held on the agency's wallet(s) first: an agency never gets a PNR it can't pay for.
    """
    agency_id = require_agency(caller)
    svc = resolve_request_service(request, query_supplier)
    ctx = Context.from_caller(caller)

    fare = _client_total(request.price_info)
    reservation = None
    if fare and fare > 0:
        reservation = money.reserve(agency_id, fare, str(request.price_info.get("currency") or "BDT"),
                                    len(request.passengers), local_now() + datetime.timedelta(hours=1), ctx)
    try:
        response = svc.create_pnr(request)
    except Exception:
        if reservation:
            money_hooks.safely("Release booking hold", money.cancel_reservation, reservation, "Supplier did not create the booking", ctx)
        raise
    formatted = format_pnr_response(svc.integration_provider, response)

    price_check, log_request = _verified_booking_price(svc, request, response)
    record_saved = log_booking(request=log_request, response=response, supplier_code=svc.supplier_code,
                               user_id=caller.user_id, agency_id=agency_id)
    if not record_saved:
        write_log(f"[Book] BOOKING NOT RECORDED in DB for supplier {svc.supplier_code}: {formatted}",
                  source="flight.operations.book", type="error")

    if reservation:
        pnr = _pnr_of(formatted)
        snapshot = get_booking_snapshot(pnr) if (record_saved and pnr) else None
        if snapshot:
            money_hooks.safely("Attach booking hold", money.attach, reservation, snapshot["booking_id"], pnr, None)
        else:
            money_hooks.safely("Release booking hold", money.cancel_reservation, reservation, "Booking not recorded", ctx)

    if isinstance(formatted, dict):
        formatted["supplier_code"] = svc.supplier_code
        formatted["price_check"] = price_check
        formatted["record_saved"] = record_saved
        formatted["ticketable"] = price_check["verified"]
        if not price_check["verified"]:
            formatted["warning"] = (
                "The supplier did not store a price for this booking, so it cannot be ticketed. "
                "Reprice the PNR (/pnr/reprice) once all segments are confirmed, or cancel and rebook."
            )
    return formatted


def pnr_details(request: PNRDetailsRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc = resolve_request_service(request, query_supplier, _booking(request.pnr, caller))
    return format_pnr_details_response(svc.integration_provider, svc.get_pnr_details(request))


def cancel_pnr(request: CancelItineraryRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    snapshot = _booking(request.pnr, caller)
    svc = resolve_request_service(request, query_supplier, snapshot)
    # Checked live with the supplier, so a PNR missing from our records (or tickets issued outside
    # this system) can never be cancelled with live tickets on it.
    tickets = _live_tickets(svc, request.pnr, snapshot)
    if tickets:
        raise ValueError(
            f"PNR {request.pnr} has issued tickets {tickets}. "
            f"Void (/ticket/void) or refund (/ticket/refund) them before cancelling."
        )
    formatted = format_cancel_response(svc.integration_provider, svc.cancel_itinerary(request))
    if isinstance(formatted, dict) and formatted.get("status") == "success":
        log_ticket_status_change(request.pnr, [], "CANCELLED", "CANCEL",
                                 user_id=caller.user_id, booking_status="CANCELLED")
        if snapshot:
            money_hooks.safely("Release booking hold", money.release_holds, snapshot["booking_id"], "cancel",
                               "Booking cancelled", Context.from_caller(caller))
    return formatted


def reprice_pnr(request: RepricePNRRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    snapshot = _booking(request.pnr, caller)
    svc = resolve_request_service(request, query_supplier, snapshot)
    result = svc.reprice_pnr(
        pnr=request.pnr,
        passenger_types=request.passenger_types or (snapshot or {}).get("passenger_types"),
        validating_carrier=request.validating_carrier,
    )
    return {
        "status": "success",
        "message": result.get("message", "PNR repriced successfully"),
        "pricing": result.get("pricing", {}),
    }


def queue_pnr(request: QueueRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc = resolve_request_service(request, query_supplier, _booking(request.pnr, caller))
    return svc.place_in_queue(request)


# ── Ticketing ────────────────────────────────────────────────────────────────

def _guard_issue_price(svc: Any, request: TicketingRequest, snapshot: Optional[Dict[str, Any]],
                       quote: Dict[str, Any]) -> None:
    """Live fare vs confirmed_total, else vs the booked fare on record (in BDT), else confirmation required."""
    tolerance = supplier_tolerance(svc)
    public_quote = _public_quote(quote)
    if request.confirmed_total is not None:
        assert_charge_confirmed(quote["amount"], quote["currency"], request.confirmed_total, tolerance,
                                request.confirmed_currency, public_quote)
    elif snapshot and snapshot["booked_fare_bdt"] > 0:
        assert_charge_confirmed(to_bdt(quote["amount"], quote["currency"]), "BDT",
                                snapshot["booked_fare_bdt"], tolerance, quote_extra=public_quote)
    else:
        assert_charge_confirmed(quote["amount"], quote["currency"], None, quote_extra=public_quote)


def issue_ticket(request: TicketingRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    user_id = caller.user_id
    snapshot = _booking(request.pnr, caller)
    svc = resolve_request_service(request, query_supplier, snapshot)

    # 0. Never ticket twice: a retried or double-clicked request would issue (and charge) duplicate tickets
    already = _live_tickets(svc, request.pnr, snapshot)
    if already:
        raise ValueError(
            f"PNR {request.pnr} already has issued tickets {already} — nothing was issued. "
            f"Retrieve the PNR (/pnr/details) to check them; void them first if they must be re-issued."
        )

    # 1. Live re-check of the fare, 2. price guard
    quote = svc.quote_issue(
        request.pnr,
        passenger_types=(snapshot or {}).get("passenger_types"),
        validating_carrier=request.validating_carrier,
    )
    try:
        _guard_issue_price(svc, request, snapshot, quote)
    except PriceChangedError:
        svc.release_quote(quote)
        raise

    # 3. Payment: hold the price on the booking agency's wallet(s) — refused (402) before anything is issued
    ctx = Context.from_caller(caller)
    booking_id, agency_id = _payer(snapshot, caller)
    if request.confirmed_total is not None:
        charge_amount, charge_currency = request.confirmed_total, request.confirmed_currency or quote["currency"]
    else:
        charge_amount, charge_currency = quote["amount"], quote["currency"]
    pay_later = None
    try:
        if request.pay_later:
            # Rules checked before the airline is called; only the upfront part (+ fees) is held now
            pay_later = money_paylater.plan_for(booking_id, agency_id, charge_amount, charge_currency,
                                                request.upfront_amount, request.pay_later_mode)
        money.prepare_issue(booking_id, agency_id, charge_amount, charge_currency, ctx,
                            upfront=pay_later["upfront"] if pay_later else None)
    except Exception:
        svc.release_quote(quote)
        raise

    # 4. Issue
    try:
        response = svc.issue_ticket(request, quote)
    except Exception as exc:
        if money_hooks.is_unknown_outcome(exc):
            # Tickets may exist: keep every hold until the PNR is checked
            money_hooks.safely("Keep issue holds", money.mark_issue_unknown, booking_id)
            write_log(f"[Ticket] Issue outcome UNKNOWN for PNR {request.pnr}; wallet holds kept: {exc}",
                      source="flight.operations.issue_ticket", type="error")
        else:
            money_hooks.safely("Release issue hold", money.release_issue_holds, booking_id, ctx)
        raise
    formatted = format_ticketing_response(svc.integration_provider, response)

    record_saved = log_ticket(request=request, response=response,
                              supplier_code=svc.supplier_code, user_id=user_id)
    if not record_saved and formatted.get("status") == "success":
        write_log(f"[Ticket] TICKETS NOT RECORDED in DB for PNR {request.pnr}: {formatted}",
                  source="flight.operations.issue_ticket", type="error")

    # 5. Charge (or queue it — the tickets exist either way)
    if formatted.get("status") == "success":
        formatted["wallet"] = money_hooks.issued(booking_id, agency_id, charge_amount, charge_currency, ctx,
                                                 pay_later=pay_later)
    else:
        money_hooks.safely("Release issue hold", money.release_issue_holds, booking_id, ctx)

    formatted["price_check"] = _public_quote(quote)
    formatted["record_saved"] = record_saved
    return formatted


def void_ticket(request: VoidTicketRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    user_id = caller.user_id
    snapshot = _booking(request.pnr, caller)
    svc = resolve_request_service(request, query_supplier, snapshot)
    response = svc.void_ticket(request)

    errors = response.get("errors") if isinstance(response, dict) else None
    if errors:
        return {"status": "error", "message": "Void failed", "errors": errors}

    body: Dict[str, Any] = {"status": "success", "message": f"Ticket {request.ticket_number} voided",
                            "supplier_response": response, "itinerary_cancelled": False}
    try:
        remaining: Optional[List[str]] = [t for t in _live_tickets(svc, request.pnr, snapshot) if t != request.ticket_number]
    except Exception as exc:
        # The void itself succeeded — only the follow-up check failed; never cancel without knowing
        remaining = None
        write_log(f"[Void] Could not list tickets on {request.pnr} after voiding: {exc}",
                  source="flight.operations.void_ticket", type="warning")

    body["record_saved"] = log_ticket_status_change(
        request.pnr, [request.ticket_number], "VOIDED", "VOID",
        user_id=user_id, booking_status="VOIDED" if remaining == [] else None,
    )
    body["remaining_tickets"] = remaining

    # Credit back exactly what this ticket was charged (the other tickets on the PNR stay charged)
    if snapshot and snapshot.get("booking_id"):
        body["wallet"] = money_hooks.voided(int(snapshot["booking_id"]), [request.ticket_number],
                                            remaining == [], Context.from_caller(caller))

    # A voided PNR still holds its seats: release them, or the airline charges a no-show (ADM)
    if remaining == [] and request.cancel_itinerary:
        try:
            cancelled = format_cancel_response(
                svc.integration_provider, svc.cancel_itinerary(CancelItineraryRequest(pnr=request.pnr)))
            if isinstance(cancelled, dict) and cancelled.get("status") == "success":
                body["itinerary_cancelled"] = True
                body["message"] += "; flights cancelled"
                log_ticket_status_change(request.pnr, [], "CANCELLED", "CANCEL", user_id=user_id,
                                         booking_status="CANCELLED", details={"after": "VOID"})
            else:
                body["warning"] = f"Ticket voided but the flights could not be cancelled: {cancelled}. Cancel the PNR (/pnr/cancel)."
        except Exception as exc:
            body["warning"] = f"Ticket voided but the flights could not be cancelled: {exc}. Cancel the PNR (/pnr/cancel)."
    elif remaining is None:
        body["warning"] = "Ticket voided. The flights were left booked because the remaining tickets could not be checked."
    return body


# ── Exchange (reissue) ───────────────────────────────────────────────────────

def quote_exchange(request: ExchangeQuoteRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    snapshot = _booking(request.pnr, caller)
    svc = resolve_request_service(request, query_supplier, snapshot)
    passenger_types = request.passenger_types or (snapshot or {}).get("passenger_types")
    quote = svc.quote_exchange(request, passenger_types)
    quote_id = save_quote("exchange", {
        "pnr": request.pnr,
        "original_ticket_number": request.original_ticket_number,
        "supplier_code": svc.supplier_code,
        "new_flight_segments": request.new_flight_segments,
        "passenger_types": passenger_types,
        "amount": quote["amount"],
        "currency": quote["currency"],
    })
    body = format_exchange_response(quote, quote_id=quote_id)
    if isinstance(body, dict) and snapshot:
        body["our_fee"] = money_hooks.fee_preview("reissue", snapshot.get("booking_id"), snapshot.get("agency_id"),
                                                  quote.get("amount"), quote.get("currency") or "BDT")
    return body


def exchange_ticket(request: ExchangeTicketRequest, caller: Caller) -> Dict[str, Any]:
    user_id = caller.user_id
    snapshot = _booking(request.pnr, caller)
    saved = load_quote(request.quote_id, "exchange", request.pnr)
    if saved["original_ticket_number"] != request.original_ticket_number:
        raise ValueError("Quote was issued for a different ticket")
    svc = resolve_supplier(saved["supplier_code"])
    tolerance = supplier_tolerance(svc)

    if saved.get("pqr_number"):
        # A previous confirm already changed the itinerary and stored the reissue record at the
        # confirmed price — retry only the reissue, never the exchange itself.
        live = {"amount": saved.get("amount"), "currency": saved.get("currency"), "breakdown": saved.get("breakdown"),
                "context": {"pqr_number": saved["pqr_number"]}}
    else:
        # 1. Live re-check of the exchange price (Travelport keeps its workbench open for the commit)
        live = svc.quote_exchange(
            ExchangeQuoteRequest(
                pnr=request.pnr,
                original_ticket_number=request.original_ticket_number,
                new_flight_segments=saved["new_flight_segments"],
            ),
            saved.get("passenger_types"),
            keep_open=True,
        )
        live["context"] = {**(live.get("context") or {}),
                           "new_flight_segments": saved["new_flight_segments"], "tolerance": float(tolerance)}

        # 2. Price guard
        try:
            assert_charge_confirmed(live["amount"], live["currency"], request.confirmed_amount,
                                    tolerance, request.confirmed_currency, _public_quote(live))
        except PriceChangedError:
            svc.release_quote(live)
            raise

    # 3. Payment: hold the collection on the booking agency's wallet(s) — refused (402) before the airline is asked
    ctx = Context.from_caller(caller)
    booking_id, _ = _payer(snapshot, caller)
    collection = live.get("amount") or 0
    if not saved.get("hold_placed"):
        try:
            money.prepare_extra(booking_id, collection, live["currency"], ctx)
        except Exception:
            svc.release_quote(live)
            raise

    # 4. Reissue
    try:
        response = svc.exchange_ticket(request, live)
    except PartialExchangeError as exc:
        # The itinerary changed but the reissue didn't complete: keep the hold for the retry
        update_quote(request.quote_id, {"pqr_number": exc.pqr_number, "amount": live["amount"],
                                        "currency": live["currency"], "breakdown": live.get("breakdown"),
                                        "hold_placed": True},
                     ttl_minutes=24 * 60)
        money_hooks.safely("Keep reissue hold", money.mark_issue_unknown, booking_id)
        log_ticket_status_change(
            request.pnr, [request.original_ticket_number], "ISSUED", "REISSUE_PENDING",
            details={"pqr_number": exc.pqr_number, "error": str(exc)[:500]}, user_id=user_id,
        )
        raise
    except Exception as exc:
        if money_hooks.is_unknown_outcome(exc):
            money_hooks.safely("Keep reissue hold", money.mark_issue_unknown, booking_id)
        else:
            money_hooks.safely("Release reissue hold", money.release_extra_holds, booking_id, ctx)
        raise
    consume_quote(request.quote_id)

    # The supplier says which tickets the exchange replaced (Travelport: every traveller on the reservation)
    exchanged = response.get("exchanged_tickets") or [request.original_ticket_number]
    known = (snapshot or {}).get("issued_tickets")
    if known:
        exchanged = [t for t in exchanged if t in known] or [request.original_ticket_number]
    record_saved = log_reissue(
        request.pnr, exchanged,
        [t for t in response.get("TicketDetails", []) if isinstance(t, dict)],
        saved["new_flight_segments"], live["amount"], live["currency"],
        supplier_reference=response.get("pqr_number"), user_id=user_id,
    )
    if not record_saved:
        write_log(f"[Exchange] REISSUE NOT RECORDED in DB for PNR {request.pnr}: {response.get('TicketDetails')}",
                  source="flight.operations.exchange_ticket", type="error")
    formatted = format_exchange_response(live, response)
    formatted["exchange"]["exchanged_tickets"] = exchanged
    formatted["record_saved"] = record_saved
    formatted["wallet"] = money_hooks.reissued(booking_id, collection, live["currency"], exchanged,
                                               request.quote_id, ctx)
    return formatted


# ── Refund ───────────────────────────────────────────────────────────────────

def quote_refund(request: RefundQuoteRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    snapshot = _booking(request.pnr, caller)
    svc = resolve_request_service(request, query_supplier, snapshot)
    live = svc.quote_refund(request)
    body = format_refund_response(live)
    if isinstance(body, dict) and snapshot:
        # Our refund fee, so the agent sees what reaches the wallet before confirming
        body["our_fee"] = money_hooks.fee_preview("refund", snapshot.get("booking_id"), snapshot.get("agency_id"),
                                                  live.get("amount"), live.get("currency") or "BDT", len(request.ticket_numbers))
    return body


def refund_ticket(request: RefundTicketRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    user_id = caller.user_id
    snapshot = _booking(request.pnr, caller)
    svc = resolve_request_service(request, query_supplier, snapshot)

    # Sabre refunds by ticket number alone — make sure every ticket really belongs to this PNR
    # (our records first, then the supplier's live list for tickets issued outside this system)
    known = set((snapshot or {}).get("issued_tickets") or []) | set((snapshot or {}).get("inactive_tickets") or [])
    foreign = [t for t in request.ticket_numbers if t not in known]
    if foreign:
        on_pnr = set(svc.issued_tickets(request.pnr))
        foreign = [t for t in foreign if t not in on_pnr]
        if foreign:
            raise ValueError(f"Tickets {foreign} are not live tickets on PNR {request.pnr}")

    # 1. Live re-quote
    live = svc.quote_refund(request)
    if not live["refundable"]:
        reason = live.get("reason") or "not refundable through the API"
        raise ValueError(f"Tickets {request.ticket_numbers} cannot be refunded: {reason}")

    # 2. Price guard
    assert_refund_confirmed(live["amount"], live["currency"], request.confirmed_refund_amount,
                            supplier_tolerance(svc), request.confirmed_currency, _public_quote(live))

    # 3. Refund
    response = svc.refund_ticket(request, live)
    record_saved = log_refund(
        request.pnr, request.ticket_numbers, live["amount"], live["penalty"], live["currency"],
        reason=request.reason, user_id=user_id,
    )
    formatted = format_refund_response(live, response)
    formatted["record_saved"] = record_saved
    # Credit the supplier's refund (capped at what the tickets were charged)
    if snapshot and snapshot.get("booking_id"):
        formatted["wallet"] = money_hooks.refunded(int(snapshot["booking_id"]), request.ticket_numbers,
                                                   live["amount"], live["currency"] or "BDT", Context.from_caller(caller))
    return formatted


# ── Pay later: cancel an unpaid ticket at its deadline ──────────────────────

BACKGROUND = Caller(user_id=None, ids=frozenset(), is_background=True)


def cancel_unpaid(row: Dict[str, Any]) -> Dict[str, Any]:
    """
    Called by the pay-later deadline job (finance.paylater.run_deadlines) when the agency didn't pay:
    void mode voids every live ticket (and releases the seats); refund mode refunds them at the live
    refund quote. The money postings (reversal / refund settling the receivable) follow as usual.
    """
    pnr = row["pnr_code"]
    snapshot = get_booking_snapshot(pnr)
    if not snapshot:
        raise ValueError(f"PNR {pnr} is not in our records")
    tickets = list(snapshot.get("issued_tickets") or [])
    if not tickets:
        raise ValueError(f"PNR {pnr} has no live tickets to cancel")

    if row["mode"] == "void":
        for i, number in enumerate(tickets):
            # Cancel the itinerary with the last void only, so the PNR stays until every ticket is voided
            last = i == len(tickets) - 1
            body = void_ticket(VoidTicketRequest(pnr=pnr, ticket_number=number, cancel_itinerary=last), None, BACKGROUND)
            if body.get("status") != "success":
                raise ValueError(f"Void of {number} failed: {body.get('errors') or body.get('message')}")
        return {"status": "voided", "tickets": tickets}

    quote_request = RefundQuoteRequest(pnr=pnr, ticket_numbers=tickets)
    svc = resolve_request_service(quote_request, None, snapshot)
    live = svc.quote_refund(quote_request)
    if not live.get("refundable"):
        raise ValueError(f"Tickets {tickets} cannot be refunded: {live.get('reason') or 'not refundable'}")
    body = refund_ticket(RefundTicketRequest(pnr=pnr, ticket_numbers=tickets, confirmed_refund_amount=float(live["amount"]),
                                             confirmed_currency=live.get("currency"),
                                             reason="Pay-later deadline passed without payment"), None, BACKGROUND)
    if body.get("status") != "success":
        raise ValueError(f"Refund of {tickets} failed: {body.get('errors') or body.get('message')}")
    return {"status": "refunded", "tickets": tickets}


# ── Ancillaries ──────────────────────────────────────────────────────────────
# Seat map, baggage and fare rules come back in one shape for every supplier
# (see app/utils/flight/seat_maps.py, baggage.py, fare_rules.py).

def _booking_service(request: Any, query_supplier: Optional[str], caller: Caller) -> Any:
    """
    The supplier that made the booking when the request names a PNR (caller checked), else the request /
    query supplier — pre-booking data, so the caller must act as an active agency.
    """
    pnr = getattr(request, "pnr", None)
    if not pnr:
        require_agency(caller)
    return resolve_request_service(request, query_supplier, _booking(pnr, caller) if pnr else None)


def seat_map(request: SeatMapRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc = _booking_service(request, query_supplier, caller)
    body = format_seat_map_response(svc.integration_provider, svc.get_seat_maps(request))
    return {**body, "supplier_code": svc.supplier_code}


def baggage_allowance(request: BaggageAllowanceRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc = _booking_service(request, query_supplier, caller)
    body = format_baggage_response(svc.integration_provider, svc.get_baggage_allowance(request))
    return {**body, "pnr": request.pnr, "supplier_code": svc.supplier_code}


def fare_rules(request: FareRulesRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc = _booking_service(request, query_supplier, caller)
    body = format_fare_rules_response(svc.integration_provider, svc.get_fare_rules(request))
    return {**body, "source": "booking" if request.pnr else "offer", "pnr": request.pnr, "supplier_code": svc.supplier_code}
