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
import inspect
import json
from decimal import ROUND_DOWN, Decimal
from typing import Any, Dict, List, Optional, Tuple

from app.helpers.agency import selling_price
from app.helpers.common import write_log
from app.helpers.finance import booking as money
from app.helpers.finance import hooks as money_hooks
from app.helpers.finance import paylater as money_paylater
from app.helpers.finance.journal import Context
from app.helpers.finance.money import q2
from app.helpers.finance.store import local_now
from app.helpers.finance.wallets import InsufficientFundsError, WalletError
from app.helpers.flight import lost_bookings, outcomes
from app.helpers.flight.bdt import assert_agreed, assert_has_rate, bdt_rates, price_of
from app.helpers.flight.booking_lock import one_at_a_time, only_one, refuse_while_checking
from app.helpers.flight.access import Caller, authorize, authorize_job, may_read_outside_pnr, require_agency
from app.helpers.flight.logger import (
    extract_price_info, get_booking_snapshot, log_booking, log_refund, log_reissue, log_ticket, log_ticket_status_change,
    sync_coupon_statuses, ticket_fares,
    to_bdt,
)
from app.helpers.flight.price_guard import (
    assert_charge_confirmed, assert_refund_confirmed, consume_quote, hold_unknown, load_quote, save_quote,
    load_quote_result, lock_quote, save_quote_result, supplier_tolerance, unlock_quote, update_quote,
)

# Residual value of a downgrade exchange is frozen by the finance module (Round 2A). Guarded so the
# flight flow keeps working while that module is not deployed yet; tests patch `money_residuals`.
try:
    from app.helpers.finance import residuals as money_residuals
except ImportError:          # pragma: no cover - depends on deployment order
    money_residuals = None
from app.helpers.flight.passenger_fares import passenger_fares
from app.helpers.flight.passenger_rules import check_passengers
from app.helpers.flight.registry import resolve_request_service, resolve_supplier, resolve_booking_supplier
from app.helpers.flight.ticket_rules import assert_live_ticket, assert_voidable, recorded_number, ticket_digits
from app.helpers.flight_policy.service import refuse_closed_exchange, refuse_closed_issue, refuse_closed_trip
from app.helpers.pricing.service import (
    CHARGED_GROSS, CHARGED_NET, MODE_LIVE, MODE_OFF, agent_charge_bdt, charged_net, price_booking, price_quote,
    pricing_mode, ticket_commission_rates,
)
from app.helpers.pricing.flight_fare import booking_pax
from app.utils.flight import exchange_segments
from app.utils.flight.errors import (
    BookingBusyError, ExchangeInProgressError, OperationNotSupportedError, PartialExchangeError, PolicyBlockedError,
    PriceChangedError,
)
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


def _booking(pnr: str, caller: Caller, job: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Our record of the PNR (None when unknown), after checking the caller may act on it (and do `job` to it)."""
    snapshot = get_booking_snapshot(pnr)
    authorize(caller, snapshot, pnr)
    if job:
        authorize_job(caller, snapshot, job)
    return snapshot


def _readable_booking(pnr: str, caller: Caller) -> Optional[Dict[str, Any]]:
    """Like _booking, for read-only calls: our staff may also read a PNR booked outside this system."""
    snapshot = get_booking_snapshot(pnr)
    if not may_read_outside_pnr(caller, snapshot):
        authorize(caller, snapshot, pnr)
    return snapshot


def _live_tickets(svc: Any, pnr: str, snapshot: Optional[Dict[str, Any]]) -> List[str]:
    """
    Issued tickets on the PNR: what the supplier reports now, plus what our records hold as issued
    (covers a supplier listing that came back empty), minus tickets we recorded as voided/refunded/exchanged.
    """
    inactive = (snapshot or {}).get("inactive_tickets") or []
    live = [*svc.issued_tickets(pnr), *((snapshot or {}).get("issued_tickets") or [])]
    return sorted({ticket_digits(t) for t in live} - {ticket_digits(t) for t in inactive})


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

def _supplier_id(svc: Any) -> Optional[int]:
    return getattr(getattr(svc, "config", None), "supplier_id", None)


def _fare_totals(price_info: Dict[str, Any]) -> Dict[str, Any]:
    """total, base, tax, tax_breakdown and currency of a price (client's or the supplier's booked one)."""
    return {**extract_price_info(price_info), "currency": str(price_info.get("currency") or "BDT").upper()}


def price_flight(request: FlightPricingRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    agency_id = require_agency(caller)
    svc = resolve_request_service(request, query_supplier)
    formatted = format_pricing_response(svc.integration_provider, svc.price_flight(request))
    if isinstance(formatted, dict):
        formatted["supplier_code"] = svc.supplier_code
        quoted = formatted.get("pricing")
        if pricing_mode() == MODE_LIVE and isinstance(quoted, dict):
            # Live pricing: the agency's net fare at the fresh supplier price
            formatted["agent_pricing"] = price_quote(request.flight_segments, _fare_totals(quoted),
                                                     booking_pax(request.passengers), _supplier_id(svc), agency_id,
                                                     full=caller.sees_full_pricing, hints=_price_check_hints(request, quoted))
        if isinstance(quoted, dict):
            fare = _fare_totals(quoted)
            formatted["bdt"] = price_of(fare["currency"], fare["total"], formatted.get("agent_pricing"), agency_id,
                                        sum(booking_pax(request.passengers).values()))
    return formatted


def _price_check_hints(request: FlightPricingRequest, quoted: Dict[str, Any]) -> Dict[str, Any]:
    """What the booking will also tell about this fare, so the price check and the wallet hold match the same rules."""
    return {
        "fareBreakdown": quoted.get("fareBreakdown") or request.fare_breakdown,
        "adultTaxes": request.adult_taxes,
        "validatingCarrier": request.validating_carrier,
        "fareType": request.fare_type,
        "trip_type": request.trip_type,
    }


# ── Booking ──────────────────────────────────────────────────────────────────

_PRICING_HINTS = ("fareBreakdown", "adultTaxes", "fareType", "fare_type", "refundable")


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
        # Descriptive only: the breakdown is used only if it adds up to the supplier's total
        **{k: request.price_info[k] for k in _PRICING_HINTS if request.price_info.get(k) is not None},
        **({"validatingCarrier": request.price_info["validatingCarrier"]} if "validatingCarrier" in request.price_info else {}),
        **({"fareBreakdown": booked["fareBreakdown"]} if booked.get("fareBreakdown") else {}),      # the supplier's own comes first
    }})
    return price_check, log_request


def _pnr_of(formatted: Any) -> Optional[str]:
    if not isinstance(formatted, dict):
        return None
    return formatted.get("pnr") or (formatted.get("data") or {}).get("pnr")


def _is_ndc_marked(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    tags = item.get("tags") if isinstance(item.get("tags"), list) else []
    return bool(item.get("isNdc") or item.get("is_ndc") or "NDC" in tags
                or "NDC" in {str(item.get(k) or "").upper() for k in ("fareType", "fare_type", "contentSource")})


def _refuse_unbookable_ndc(svc: Any, request: FlightBookingRequest) -> None:
    """Sabre NDC offers are booked as orders, not PNRs: refuse before any money is held."""
    if str(svc.integration_provider).lower() != "sabre":
        return
    if request.is_ndc or _is_ndc_marked(request.price_info) or any(_is_ndc_marked(s) for s in request.flight_segments):
        raise OperationNotSupportedError("Sabre NDC fares can be searched but not booked yet. Choose a GDS fare.")


def _price_booked_fare(svc: Any, request: FlightBookingRequest, agency_id: int) -> Optional[Dict[str, Any]]:
    """
    The booking's pricing at the supplier's booked fare, to record on the booking. The PNR exists by now,
    so a pricing failure is logged and the booking is recorded without it (and charged the supplier fare).
    """
    if pricing_mode() == MODE_OFF:
        return None
    try:
        return price_booking(request, _fare_totals(request.price_info), _supplier_id(svc), agency_id)
    except Exception as exc:
        write_log(f"[Book] Booking not priced, recorded at the supplier fare: {exc}",
                  source="flight.operations.book", type="error")
        return None


def _booking_hold(svc: Any, request: FlightBookingRequest, agency_id: int, live: bool) -> Tuple[Any, str]:
    """
    The amount to hold on the agency's wallet before the PNR is made: the client's fare, or with
    live pricing the agency's net fare. A fare the margin guard blocks raises PricingRefused here.
    """
    fare = _client_total(request.price_info)
    currency = str(request.price_info.get("currency") or "BDT")
    assert_has_rate(currency)
    priced = None
    if live and fare and fare > 0:
        priced = price_booking(request, _fare_totals(request.price_info), _supplier_id(svc), agency_id)
    if request.agreed_price_bdt is not None:
        assert_agreed(request.agreed_price_bdt,
                      price_of(currency, fare, priced and priced["breakdown"], agency_id, len(request.passengers)))
    if priced is None:
        return fare, currency
    return priced["amounts"]["net_fare"], priced["currency"]


def _issue_charge(snapshot: Optional[Dict[str, Any]], amount: Any, currency: str) -> Tuple[Any, str]:
    """
    What the agency pays at issue. A booking charged net pays its net fare in BDT (commission,
    markup and AIT locked at booking); any other booking pays the supplier's fare as quoted.
    """
    booked_pricing = (snapshot or {}).get("pricing")
    if not charged_net(booked_pricing):
        return amount, currency
    return agent_charge_bdt(booked_pricing, to_bdt(amount, currency)), "BDT"


def _agent_price(snapshot: Optional[Dict[str, Any]], amount: Any, currency: str) -> Optional[Dict[str, Any]]:
    """
    For a net-charged booking: the agency's net fare at the live airline fare, next to the net fare it
    booked at (both BDT). Commission, markup and AIT stay as booked, so the difference is only the
    airline's fare change. None for a booking charged the airline fare (the fares compare directly).
    """
    booked = (snapshot or {}).get("pricing")
    if not charged_net(booked) or amount in (None, ""):
        return None
    net_fare, _ = _issue_charge(snapshot, amount, currency)
    booked_net = Decimal(str(booked["amounts_bdt"]["net_fare"]))
    return {
        "currency": "BDT",
        "booked_net_fare": float(booked_net),
        "net_fare": float(net_fare),
        "difference": float(Decimal(str(net_fare)) - booked_net),
    }


def _booked_flight(seg: Dict[str, Any]) -> Dict[str, Any]:
    """Airline, flight number and airports of one flight the supplier booked (Sabre and Travelport shapes)."""
    airline = seg.get("airline")
    carrier = (airline.get("marketing") if isinstance(airline, dict) else airline) or seg.get("carrier")
    flight = {"airline": carrier, "marketing_carrier": carrier, "carrier_code": carrier,
              "flightNumber": seg.get("flightNumber"), "origin": seg.get("origin"), "destination": seg.get("destination")}
    return {key: value for key, value in flight.items() if value}


def _as_booked(requested: List[Dict[str, Any]], formatted: Any) -> Optional[List[Dict[str, Any]]]:
    """
    The requested flights with what the supplier says it booked laid over them. The client's fields
    can't be trusted: it can name one airline where the policies read and another where the supplier books.
    None when the supplier's answer can't be matched flight by flight.
    """
    itinerary = ((formatted.get("booking") or {}).get("itinerary") if isinstance(formatted, dict) else None) or []
    if len(itinerary) != len(requested):
        return None
    return [{**asked, **_booked_flight(got)} for asked, got in zip(requested, itinerary) if isinstance(got, dict)]


def _undo_booking(svc: Any, pnr: str, reservation: Any, ctx: Any) -> None:
    """Cancels a PNR we must not keep and gives the agency its hold back."""
    try:
        svc.cancel_itinerary(CancelItineraryRequest(pnr=pnr))
    except Exception as exc:
        write_log(f"[Book] PNR {pnr} is on a closed flight and was NOT cancelled at the supplier: {exc}",
                  source="flight.operations.book", type="error")
    if reservation:
        money_hooks.safely("Release booking hold", money.cancel_reservation, reservation, "Flight closed by policy", ctx)


def _refuse_closed_booked_trip(svc: Any, request: FlightBookingRequest, formatted: Any, reservation: Any,
                               agency_id: int, ctx: Any) -> None:
    """The policies again, on the flights the supplier actually booked: a closed one is cancelled at once."""
    pnr = _pnr_of(formatted)
    if not pnr or pnr == "N/A":
        return
    booked = _as_booked(request.flight_segments, formatted)
    if booked is None:
        write_log(f"[Book] PNR {pnr}: the supplier's flights could not be matched to the request; policy not re-checked",
                  source="flight.operations.book", type="warning")
        return
    try:
        refuse_closed_trip("Booked PNR", booked, request.validating_carrier, _supplier_id(svc), agency_id)
    except PolicyBlockedError:
        _undo_booking(svc, pnr, reservation, ctx)
        raise


def record_booking(svc: Any, request: FlightBookingRequest, response: Dict[str, Any], agency_id: int,
                   user_id: Any) -> Tuple[Dict[str, Any], bool]:
    """Saves a PNR of the supplier as our booking, at the supplier's fare. Returns (price_check, saved)."""
    price_check, log_request = _verified_booking_price(svc, request, response)
    # Priced on the flights the airline says it booked: rules pay by airline and route, and the client's word can be wrong
    booked = _as_booked(request.flight_segments, format_pnr_response(svc.integration_provider, response))
    priced = _price_booked_fare(svc, log_request.copy(update={"flight_segments": booked or request.flight_segments}), agency_id)
    charged = CHARGED_NET if (pricing_mode() == MODE_LIVE and priced) else CHARGED_GROSS
    return price_check, log_booking(request=log_request, response=response, supplier_code=svc.supplier_code,
                                    user_id=user_id, agency_id=agency_id, priced=priced, charged=charged)


def booked_price(snapshot: Dict[str, Any]) -> Tuple[Any, str]:
    """What the agency pays for a booking as recorded: the net fare, or the supplier's fare when it was not priced."""
    pricing = snapshot.get("pricing")
    if charged_net(pricing):
        return pricing["amounts"]["net_fare"], pricing["currency"]
    return snapshot["booked_fare_bdt"], "BDT"


def book(request: FlightBookingRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    """One booking at a time for the same people on the same flights: a page that gave up may still be booking them."""
    with only_one(f"flight_book_lock:{lost_bookings.trip_key(request, require_agency(caller))}",
                  "This booking is already being made. Look in your bookings in a few minutes before you try again."):
        return _book(request, query_supplier, caller)


def _book(request: FlightBookingRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    """
    Creates the PNR and records it as a booking of the caller's agency, made by the acting user.
    The fare is held on the agency's wallet(s) first: an agency never gets a PNR it can't pay for.
    Live pricing: the agency's net fare is held, and a fare the margin guard blocks is refused here.
    """
    agency_id = require_agency(caller)
    svc = resolve_request_service(request, query_supplier)
    ctx = Context.from_caller(caller)
    _refuse_unbookable_ndc(svc, request)
    check_passengers(request.passengers, request.flight_segments)
    refuse_closed_trip("Booking", request.flight_segments, request.validating_carrier, _supplier_id(svc), agency_id)
    lost_bookings.refuse_second_booking(request, agency_id)

    live = pricing_mode() == MODE_LIVE
    hold_amount, hold_currency = _booking_hold(svc, request, agency_id, live)

    reservation = None
    if hold_amount and hold_amount > 0:
        reservation = _hold_fare(caller, agency_id, hold_amount, hold_currency, len(request.passengers), ctx)

    def keep_for_staff(error: Any, pnr: Optional[str] = None) -> None:
        lost_bookings.keep(request, supplier_code=svc.supplier_code, supplier_id=_supplier_id(svc), agency_id=agency_id,
                           reservation=reservation, ctx=ctx, error=error, pnr=pnr)

    try:
        response = svc.create_pnr(request)
    except Exception as exc:
        if money_hooks.is_unknown_outcome(exc):
            keep_for_staff(exc)
        elif reservation:
            money_hooks.safely("Release booking hold", money.cancel_reservation, reservation, "Supplier did not create the booking", ctx)
        raise
    formatted = format_pnr_response(svc.integration_provider, response)
    _refuse_closed_booked_trip(svc, request, formatted, reservation, agency_id, ctx)

    price_check, record_saved = record_booking(svc, request, response, agency_id, caller.user_id)
    if not record_saved:
        write_log(f"[Book] BOOKING NOT RECORDED in DB for supplier {svc.supplier_code}: {formatted}",
                  source="flight.operations.book", type="error")

    pnr = _pnr_of(formatted)
    snapshot = get_booking_snapshot(pnr) if (record_saved and pnr) else None
    if not snapshot and pnr and pnr != "N/A":
        keep_for_staff("The airline made this PNR, but it could not be saved in our records", pnr)
    elif reservation:
        if snapshot:
            money_hooks.safely("Attach booking hold", money.attach, reservation, snapshot["booking_id"], pnr, None,
                               booked=booked_price(snapshot), ctx=ctx)
        else:
            money_hooks.safely("Release booking hold", money.cancel_reservation, reservation, "No PNR was made", ctx)

    if isinstance(formatted, dict):
        formatted["supplier_code"] = svc.supplier_code
        formatted["price_check"] = price_check
        formatted["record_saved"] = record_saved
        formatted["booking_id"] = snapshot["booking_id"] if snapshot else None
        formatted["ticketable"] = price_check["verified"]
        if snapshot and request.customer_price_bdt:
            money_hooks.safely("Save the customer's price", selling_price.save_booked, int(snapshot["booking_id"]),
                               request.customer_price_bdt)
        # What the agency's wallet really holds, to tell the agent when the airline booked at another price
        formatted["held_bdt"] = _held_bdt(snapshot, agency_id)
        if not price_check["verified"]:
            formatted["warning"] = (
                "The supplier did not store a price for this booking, so it cannot be ticketed. "
                "Reprice the PNR (/pnr/reprice) once all segments are confirmed, or cancel and rebook."
            )
    return formatted


def _hold_fare(caller: Caller, agency_id: int, amount: Any, currency: str, passengers: int, ctx: Context) -> str:
    """Holds the fare before the airline is asked. An agency user reads in plain words what is missing."""
    try:
        return money.reserve(agency_id, amount, currency, passengers, local_now() + datetime.timedelta(hours=1), ctx)
    except InsufficientFundsError as exc:
        if caller.is_our_staff or caller.is_staff or caller.agency_id is None:
            raise
        raise exc.for_agency(caller.agency_id, "book the flight again") from exc


def _held_bdt(snapshot: Optional[Dict[str, Any]], agency_id: int) -> Optional[float]:
    """None when it can't be read: the booking is made, so the answer must not fail on this."""
    if not snapshot:
        return None
    try:
        return float(money.held_for(int(snapshot["booking_id"]), agency_id))
    except Exception as exc:
        write_log(f"[Book] Could not read the hold of booking {snapshot['booking_id']}: {exc}",
                  source="flight.operations.book", type="error")
        return None


def pnr_details(request: PNRDetailsRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc = resolve_request_service(request, query_supplier, _readable_booking(request.pnr, caller), post_booking=True)
    return format_pnr_details_response(svc.integration_provider, svc.get_pnr_details(request))


def ticket_status(request: PNRDetailsRequest, query_supplier: Optional[str], caller: Caller,
                  with_rules: bool = True, with_details: bool = False) -> Dict[str, Any]:
    """
    Live check before a reissue / refund screen is shown: every ticket on the PNR as the supplier has it
    now (live or not, coupon statuses where the supplier gives them), where that differs from our records,
    and the booked fare's change / refund rules. Coupon statuses are copied onto our records; ticket
    statuses are only reported (a ticket changed outside this system is money — a person looks at it).
    """
    snapshot = _readable_booking(request.pnr, caller)
    svc = resolve_request_service(request, query_supplier, snapshot, post_booking=True)
    live = svc.ticket_status(request.pnr)
    tickets = live["tickets"]
    recorded = {str(k): str(v or "").upper() for k, v in ((snapshot or {}).get("ticket_statuses") or {}).items()}
    lags = getattr(svc, "TICKET_LIST_LAGS", False) is True
    warnings = []
    for t in tickets:
        t["recorded_status"] = recorded.get(t["ticket_number"]) or None
        if t["recorded_status"] == "ISSUED" and not t["live"]:
            warnings.append(f"Ticket {t['ticket_number']} is issued in our records, but the airline shows it as "
                            f"{str(t.get('status') or 'no longer live').lower()}.")
    listed = {t["ticket_number"] for t in tickets}
    if not lags:
        warnings += [f"Ticket {n} is issued in our records, but the airline does not list it on PNR {request.pnr}."
                     for n, s in sorted(recorded.items()) if s == "ISSUED" and n not in listed]
    body: Dict[str, Any] = {
        "status": "success", "pnr": request.pnr, "supplier_code": svc.supplier_code,
        "tickets": tickets, "coupons_known": bool(live.get("coupons_known")), "warnings": warnings,
        "coupons_synced": sync_coupon_statuses(request.pnr, tickets) if snapshot else 0,
        "fare_rules": None, "rule_text": [],
    }
    if with_details:
        # One read answers both where the supplier's ticket read already carries the PNR (Sabre getBooking)
        try:
            body["details"] = format_pnr_details_response(
                svc.integration_provider, live.get("booking") or svc.get_pnr_details(request))
        except Exception as exc:
            body["details_error"] = str(exc)[:300]
    if not with_rules:
        return body
    try:
        source = live.get("booking") or svc.get_fare_rules(FareRulesRequest(pnr=request.pnr))
        rules = format_fare_rules_response(svc.integration_provider, source)
        body["fare_rules"], body["rule_text"] = rules.get("fare_rules"), rules.get("rule_text") or []
    except Exception as exc:      # the ticket check stands on its own; rules are shown when the supplier gives them
        body["fare_rules_error"] = str(exc)[:300]
    return body


def _verify_reissue(svc: Any, pnr: str, old: List[str], new: List[str]) -> Dict[str, Any]:
    """
    After a reissue: read the tickets back from the supplier — the new ones are live with open coupons, the
    old ones are not — and copy the coupon statuses onto our records. Never fails the request (the airline
    already acted); a mismatch is returned and logged for a person to look at.
    """
    try:
        live = svc.ticket_status(pnr)
        by_number = {str(t["ticket_number"]): t for t in live["tickets"]}
        coupons_known = bool(live.get("coupons_known"))
        lags = getattr(svc, "TICKET_LIST_LAGS", False) is True     # Travelport's list can trail a commit
        problems = []
        for n in new:
            t = by_number.get(str(n))
            if not t:
                if not lags:
                    problems.append(f"New ticket {n} is not listed on the PNR by the airline.")
            elif not t["live"]:
                problems.append(f"New ticket {n} shows as {str(t.get('status') or 'not live').lower()} at the airline.")
            elif coupons_known and not any(c.get("open") for c in t["coupons"]):
                problems.append(f"New ticket {n} has no open coupon at the airline.")
        if not lags:
            problems += [f"Old ticket {n} still shows as issued at the airline." for n in old
                         if (by_number.get(str(n)) or {}).get("live")]
        synced = sync_coupon_statuses(pnr, live["tickets"])
        if problems:
            write_log(f"[Exchange] REISSUE VERIFICATION MISMATCH for PNR {pnr}: {problems}",
                      source="flight.operations.exchange_ticket", type="error")
        return {"verified": not problems, "problems": [str(p) for p in problems], "coupons_known": coupons_known,
                "coupons_synced": int(synced or 0)}
    except Exception as exc:
        return {"verified": False, "problems": [], "reason": f"The tickets could not be read back: {exc}"[:300]}


@one_at_a_time
def cancel_pnr(request: CancelItineraryRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    snapshot = _booking(request.pnr, caller)
    refuse_while_checking(snapshot)
    svc = resolve_request_service(request, query_supplier, snapshot, post_booking=True)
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
        refunded = str((snapshot or {}).get("status") or "").upper() == "REFUNDED"      # only its seats were left
        log_ticket_status_change(request.pnr, [], "CANCELLED", "CANCEL", user_id=caller.user_id,
                                 booking_status=None if refunded else "CANCELLED")
        if snapshot:
            money_hooks.safely("Release booking hold", money.release_holds, snapshot["booking_id"], "cancel",
                               "Booking cancelled", Context.from_caller(caller))
    return formatted


def reprice_pnr(request: RepricePNRRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    snapshot = _booking(request.pnr, caller)
    svc = resolve_request_service(request, query_supplier, snapshot, post_booking=True)
    result = svc.reprice_pnr(
        pnr=request.pnr,
        passenger_types=request.passenger_types or (snapshot or {}).get("passenger_types"),
        validating_carrier=request.validating_carrier,
    )
    pricing = result.get("pricing", {})
    live_total = pricing.get("total_fare", pricing.get("total"))
    return {
        "status": "success",
        "message": result.get("message", "PNR repriced successfully"),
        "pricing": pricing,
        "agent_price": _agent_price(snapshot, live_total, pricing.get("currency") or "BDT"),
    }


def queue_pnr(request: QueueRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    svc = resolve_request_service(request, query_supplier, _booking(request.pnr, caller), post_booking=True)
    return svc.place_in_queue(request)


# ── Ticketing ────────────────────────────────────────────────────────────────

def _guard_issue_price(svc: Any, request: TicketingRequest, snapshot: Optional[Dict[str, Any]],
                       quote: Dict[str, Any], caller: Caller) -> None:
    """
    Live fare vs the BDT price the agency agreed to, else vs confirmed_total, else vs the booked fare on record
    (in BDT), else confirmation required.
    """
    tolerance = supplier_tolerance(svc)
    if request.agreed_price_bdt is not None:
        price = _agency_issue_price(snapshot, quote, caller)
        assert_charge_confirmed(price, "BDT", request.agreed_price_bdt, tolerance, quote_extra={"agency_price": str(q2(price))})
        return
    public_quote = {**_public_quote(quote), "agent_price": _agent_price(snapshot, quote.get("amount"), quote.get("currency"))}
    if request.confirmed_total is not None:
        assert_charge_confirmed(quote["amount"], quote["currency"], request.confirmed_total, tolerance,
                                request.confirmed_currency, public_quote)
    elif snapshot and snapshot["booked_fare_bdt"] > 0:
        assert_charge_confirmed(to_bdt(quote["amount"], quote["currency"]), "BDT",
                                snapshot["booked_fare_bdt"], tolerance, quote_extra=public_quote)
    else:
        assert_charge_confirmed(quote["amount"], quote["currency"], None, quote_extra=public_quote)


def _agency_issue_price(snapshot: Optional[Dict[str, Any]], quote: Dict[str, Any], caller: Caller) -> Decimal:
    """What the caller's agency would pay now for this ticket, with our fee."""
    booking_id, agency_id = _payer(snapshot, caller)
    costs = money.issue_cost(booking_id, agency_id, *_issue_charge(snapshot, quote["amount"], quote["currency"] or "BDT"))
    mine = money.cost_of(costs, caller.agency_id)
    return mine["amount"] + mine["fee"]


def booked_issue_charge(snapshot: Dict[str, Any]) -> Tuple[Any, str]:
    """What the agency pays at issue when the airline's fare is still the booked one."""
    return _issue_charge(snapshot, snapshot["booked_fare_bdt"], "BDT")


def _passengers_without_ticket(booking_id: int) -> int:
    """0 when it can't be counted: the tickets are issued, so the answer to the agent must not fail on this."""
    try:
        return money.passengers_without_ticket(booking_id)
    except Exception as exc:
        write_log(f"[Ticket] Could not count the tickets of booking {booking_id}: {exc}",
                  source="flight.operations.issue_ticket", type="critical")
        return 0


@one_at_a_time
def issue_ticket(request: TicketingRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    user_id = caller.user_id
    snapshot = _booking(request.pnr, caller, "issue")
    refuse_while_checking(snapshot)
    svc = resolve_request_service(request, query_supplier, snapshot, post_booking=True,
                                  for_sale=True)   # issuing is a new sale: owner must be shoppable (PM-R3-2)

    # 0. Never ticket twice: a retried or double-clicked request would issue (and charge) duplicate tickets
    already = _live_tickets(svc, request.pnr, snapshot)
    if already:
        raise ValueError(
            f"PNR {request.pnr} already has issued tickets {already} — nothing was issued. "
            f"Retrieve the PNR (/pnr/details) to check them; void them first if they must be re-issued."
        )

    # Booked before a policy closed the flight: no ticket either
    refuse_closed_issue(snapshot, request.validating_carrier)

    # 1. Live re-check of the fare, 2. price guard
    quote = svc.quote_issue(
        request.pnr,
        passenger_types=(snapshot or {}).get("passenger_types"),
        validating_carrier=request.validating_carrier,
    )
    try:
        assert_has_rate(quote["currency"])
        _guard_issue_price(svc, request, snapshot, quote, caller)
    except Exception:
        svc.release_quote(quote)
        raise

    # 3. Payment: hold the price on the booking agency's wallet(s) — refused (402) before anything is issued
    ctx = Context.from_caller(caller)
    booking_id, agency_id = _payer(snapshot, caller)
    # The charge comes from the airline's live fare and the pricing locked at booking. confirmed_total is only
    # the client's agreement to that fare (checked above): charging it would bill whatever a client sends.
    charge_amount, charge_currency = _issue_charge(
        snapshot, quote["amount"], quote["currency"] or request.confirmed_currency or "BDT")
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

    # 4. Issue (the ticket claims the commission the booking recorded)
    quote["commission_rates"] = ticket_commission_rates((snapshot or {}).get("pricing"))
    fares = passenger_fares(quote, snapshot)

    def let_resolver_check(reason: Any) -> None:
        """Keep the holds and record the case: the resolver job asks the supplier what was really issued."""
        money_hooks.safely("Keep issue holds", money.mark_issue_unknown, booking_id)
        outcomes.record_unknown(
            "issue", pnr=request.pnr, booking_id=booking_id, agency_id=agency_id,
            supplier_code=svc.supplier_code, supplier_id=(snapshot or {}).get("supplier_id"), error=reason,
            payload={"amount": str(charge_amount), "currency": charge_currency, "ctx": ctx.to_dict(),
                     "request": request.dict(), "tickets_before": already, "passenger_fares": fares,
                     "pay_later": {k: str(v) if v is not None else None for k, v in pay_later.items()}
                     if pay_later else None})

    try:
        response = svc.issue_ticket(request, quote)
    except Exception as exc:
        if money_hooks.is_unknown_outcome(exc):
            let_resolver_check(exc)
            write_log(f"[Ticket] Issue outcome UNKNOWN for PNR {request.pnr}; wallet holds kept: {exc}",
                      source="flight.operations.issue_ticket", type="error")
        else:
            money_hooks.safely("Release issue hold", money.release_issue_holds, booking_id, ctx)
        raise
    formatted = format_ticketing_response(svc.integration_provider, response)

    record_saved = log_ticket(request=request, response=response,
                              supplier_code=svc.supplier_code, user_id=user_id, fares=fares)
    if not record_saved and formatted.get("status") == "success":
        write_log(f"[Ticket] TICKETS NOT RECORDED in DB for PNR {request.pnr}: {formatted}",
                  source="flight.operations.issue_ticket", type="error")

    # 5. Charge (or queue it — the tickets exist either way)
    if formatted.get("status") == "success":
        formatted["wallet"] = money_hooks.issued(booking_id, agency_id, charge_amount, charge_currency, ctx,
                                                 pay_later=pay_later)
        missing = _passengers_without_ticket(booking_id)
        if missing:
            # Only the issued tickets were charged: the rest of the price stays on hold for the others
            money_hooks.safely("Hold the price of the missing tickets", money.hold_missing_tickets, booking_id, agency_id,
                               charge_amount, charge_currency, ctx, pay_later["upfront"] if pay_later else None)
            let_resolver_check(f"{missing} passenger(s) have no ticket recorded after the issue.")
            formatted["passengers_without_ticket"] = missing
            formatted["warning"] = (f"{missing} passenger(s) on this booking have no ticket yet. Do not issue again: we "
                                    f"are checking with the airline, and their part of the price stays on hold.")
    else:
        money_hooks.safely("Release issue hold", money.release_issue_holds, booking_id, ctx)

    formatted["price_check"] = _public_quote(quote)
    formatted["record_saved"] = record_saved
    return formatted


@one_at_a_time
def void_ticket(request: VoidTicketRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    user_id = caller.user_id
    snapshot = _booking(request.pnr, caller, "void")
    chosen = list(dict.fromkeys(assert_voidable(snapshot, n) for n in [request.ticket_number, *request.also_voiding]))
    number, booking_id = chosen[0], int(snapshot["booking_id"])
    _refuse_while_returning(booking_id, chosen)
    svc = resolve_request_service(request, query_supplier, snapshot, post_booking=True,
                                  system_job=caller is BACKGROUND)   # pay-later auto-void always runs (PM-R3-4)
    ctx = Context.from_caller(caller)
    try:
        response = svc.void_ticket(request)
    except Exception as exc:
        for asked in getattr(exc, "tickets", [number]) if money_hooks.is_unknown_outcome(exc) else []:
            outcomes.record_unknown(                 # the resolver job asks the supplier; no money moves until then
                "void", pnr=request.pnr, booking_id=booking_id, agency_id=snapshot.get("agency_id"),
                supplier_code=svc.supplier_code, supplier_id=snapshot.get("supplier_id"), error=exc,
                payload={"ticket_number": asked, "tickets_before": [asked], "ctx": ctx.to_dict(),
                         "cancel_itinerary": request.cancel_itinerary})
        raise

    errors = response.get("errors") if isinstance(response, dict) else None
    if errors:
        return {"status": "error", "message": "Void failed", "errors": errors}

    together = response.get("voided_tickets") if isinstance(response, dict) else None
    numbers = [n for n in chosen if n in together] if together else [number]
    return {"supplier_response": response, **finish_void(svc, snapshot, request.pnr, numbers, request.cancel_itinerary, ctx, user_id)}


def finish_void(svc: Any, snapshot: Dict[str, Any], pnr: str, numbers: List[str], cancel_itinerary: bool, ctx: Context,
                user_id: Optional[str]) -> Dict[str, Any]:
    """The airline voided the tickets: record it, give the money back, and release the seats after the last ticket."""
    done = {ticket_digits(n) for n in numbers}
    body: Dict[str, Any] = {"status": "success", "message": f"Ticket {', '.join(numbers)} voided", "voided_tickets": numbers,
                            "itinerary_cancelled": False}
    try:
        remaining: Optional[List[str]] = [t for t in _live_tickets(svc, pnr, snapshot) if t not in done]
    except Exception as exc:
        # The void itself succeeded — only the follow-up check failed; never cancel without knowing
        remaining = None
        write_log(f"[Void] Could not list tickets on {pnr} after voiding: {exc}",
                  source="flight.operations.void_ticket", type="warning")

    body["record_saved"] = log_ticket_status_change(
        pnr, numbers, "VOIDED", "VOID",
        user_id=user_id, booking_status="VOIDED" if remaining == [] else None,
    )
    body["remaining_tickets"] = remaining

    # Credit back exactly what these tickets were charged (the other tickets on the PNR stay charged)
    body["wallet"] = money_hooks.voided(int(snapshot["booking_id"]), numbers, remaining == [], ctx)

    # A voided PNR still holds its seats: release them, or the airline charges a no-show (ADM)
    if remaining == [] and cancel_itinerary:
        _release_seats(svc, pnr, body, "voided", user_id, booking_status="CANCELLED")
    elif remaining is None:
        body["warning"] = "Ticket voided. The flights were left booked because the remaining tickets could not be checked."
    return body


def _release_seats(svc: Any, pnr: str, body: Dict[str, Any], done: str, user_id: Optional[str],
                   booking_status: Optional[str]) -> None:
    """Cancels the flights after the last ticket was voided or refunded. A failure becomes a warning: the ticket is done."""
    try:
        cancelled = format_cancel_response(svc.integration_provider, svc.cancel_itinerary(CancelItineraryRequest(pnr=pnr)))
        problem = None if isinstance(cancelled, dict) and cancelled.get("status") == "success" else cancelled
    except Exception as exc:
        problem = exc
    if problem is not None:
        body["warning"] = (f"Ticket {done} but the flights could not be cancelled: {problem}. The seats are still booked: "
                           f"cancel the booking, or the airline may charge a no-show.")
        return
    body["itinerary_cancelled"] = True
    body["message"] += "; flights cancelled"
    log_ticket_status_change(pnr, [], "CANCELLED", "CANCEL", user_id=user_id, booking_status=booking_status,
                             details={"after": done})


# ── Exchange (reissue) ───────────────────────────────────────────────────────

_CLOSED_BOOKING = {"CANCELLED", "VOIDED", "REFUNDED", "EXPIRED", "FAILED"}


def assert_reissuable(snapshot: Optional[Dict[str, Any]], ticket_number: str, allow_pending: bool = False) -> str:
    """
    Eligibility for an exchange, checked before the supplier is asked (quote and confirm):
    the booking is live, the ticket is a live ticket of it (REISSUE_PENDING only for the retry of the same quote),
    something is left to fly, and a pay-later ticket is paid. Our records only — the supplier checks
    its own coupons as well. Returns the ticket's number as recorded.
    """
    status = str((snapshot or {}).get("status") or "").upper()
    if status in _CLOSED_BOOKING:
        raise ValueError(f"The booking is {status.lower()}, so its tickets can't be reissued.")
    number = assert_live_ticket(snapshot, ticket_number, "reissued", allow_pending)
    if snapshot.get("unflown_segments") == 0:
        raise ValueError("Every flight on this booking has already departed, so there is nothing left to reissue.")
    if snapshot.get("pay_later_unpaid"):
        raise ValueError("This ticket was issued on pay later and is not paid yet. Unpaid tickets can't be "
                         "reissued — collect the payment first.")
    return number


def refuse_shared_flights(svc: Any, snapshot: Optional[Dict[str, Any]], number: str,
                          replaced: Optional[List[Dict[str, Any]]]) -> None:
    """
    Sabre reissues one ticket and cancels its old flights for the whole PNR. Another live ticket on those flights
    would be left without them, so the PNR must be split first. Same rule as the back office's reissue screen.
    """
    if getattr(svc, "EXCHANGES_ALL_TRAVELLERS", False):
        return
    others = [t for t in snapshot.get("issued_tickets") or [] if t != number]
    covered = snapshot.get("open_flights") or {}
    leaving = covered.get(number)
    if leaving is not None and replaced:
        leaving = [f for f in leaving if exchange_segments.any_match(replaced, **{k: v for k, v in f.items() if k != "id"})]
    ids = None if leaving is None else {f["id"] for f in leaving}
    sharing = [t for t in others if ids is None or t not in covered or ids & {f["id"] for f in covered[t]}]
    if sharing and ids != set():
        raise ValueError(f"Ticket(s) {', '.join(sharing)} of this PNR use the same flights. Sabre would cancel those flights "
                         f"for them too: split the PNR first (one passenger per PNR), then reissue.")


def _quoted_tickets(svc: Any, snapshot: Optional[Dict[str, Any]]) -> int:
    """Tickets one quote exchanges: Travelport every traveller on the reservation, Sabre the one ticket."""
    if getattr(svc, "EXCHANGES_ALL_TRAVELLERS", False):
        return max(len((snapshot or {}).get("issued_tickets") or []), 1)
    return 1


def _extra_hold_kwargs(tickets: int) -> Dict[str, Any]:
    """
    The reissue hold must be sized like the charge (fee per ticket actually exchanged). booking.prepare_extra
    takes `tickets` once the finance module adds it; until then it sizes by passengers (never less).
    """
    try:
        return {"tickets": tickets} if "tickets" in inspect.signature(money.prepare_extra).parameters else {}
    except (TypeError, ValueError):
        return {}


def _split_residual(total: Decimal, tickets: List[Optional[str]], residual: Dict[str, Any],
                    booking_id: int) -> List[Decimal]:
    """
    One reservation-wide residual (Travelport) shared out per ticket: by the supplier's own per-ticket figure
    when the quote carries one (`per_ticket` {ticket: amount} summing to the total), else in proportion to each
    old ticket's recorded fare (an infant's ticket gets an infant's share), else equally. Exact decimals: each
    share rounded down to the cent, the remainder on the last ticket, so the parts always add up to the total.
    """
    count = len(tickets)
    if count == 1:
        return [total]
    cent = Decimal("0.01")
    given = residual.get("per_ticket") if isinstance(residual.get("per_ticket"), dict) else None
    if given:
        try:
            parts = [Decimal(str(given[t])) for t in tickets]
            if sum(parts) == total and all(p >= 0 for p in parts):
                return parts
        except (KeyError, ArithmeticError, ValueError, TypeError):
            pass
    fares = ticket_fares(booking_id, [t for t in tickets if t])
    weights = [fares.get(str(t)) for t in tickets]
    if any(w is None or w <= 0 for w in weights):
        weights = [Decimal("1")] * count            # a fare is missing: equal shares
    weight_total = sum(weights)
    shares = [(total * w / weight_total).quantize(cent, rounding=ROUND_DOWN) for w in weights[:-1]]
    return shares + [total - sum(shares, Decimal("0"))]


def _residual_source_kwargs(residual: Dict[str, Any]) -> Dict[str, Any]:
    """`refundable_source` ("supplier" | "assumed") for finance.residuals.record_residual, when it takes it."""
    try:
        params = inspect.signature(money_residuals.record_residual).parameters
    except (TypeError, ValueError):
        params = {}
    if "refundable_source" not in params and not any(p.kind == p.VAR_KEYWORD for p in params.values()):
        return {}
    source = str(residual.get("refundable_source") or "supplier")
    return {"refundable_source": source if source in ("supplier", "assumed") else "supplier"}


def record_residuals(*, booking_id: int, agency_id: Optional[int], quote_id: Optional[str],
                     residual: Optional[Dict[str, Any]], pairs: List[Dict[str, Any]], exchanged: List[str],
                     actor: Any = None) -> List[Dict[str, Any]]:
    """
    After the supplier exchanged: freeze the residual value of a downgrade, one record per ticket
    (finance.residuals.record_residual is idempotent, so a replay or the resolver job can call it again).
    Never fails the request — the airline already acted; a failure is logged for finance.
    """
    if not residual:
        return []
    try:
        total = Decimal(str(residual.get("amount") or 0))
    except Exception:
        total = Decimal("0")
    if total <= 0:
        return []
    items = [(p.get("original_ticket_number"), p.get("new_ticket_number")) for p in pairs if p.get("original_ticket_number")] \
        or [(t, None) for t in exchanged]
    if money_residuals is None:
        write_log(f"RESIDUAL NOT RECORDED (finance.residuals unavailable) — booking {booking_id}, quote {quote_id}, "
                  f"{residual.get('currency')} {total} for {[o for o, _ in items]}", source="flight.operations.exchange",
                  type="error")
        return [{"status": "not_recorded", "reason": "residual module unavailable"}]
    amounts = _split_residual(total, [o for o, _ in items], residual, booking_id)
    # "assumed": the supplier didn't say → finance records it awaiting confirmation (no money) until accounts confirm
    extra = _residual_source_kwargs(residual)
    out = []
    for (old, new), amount in zip(items, amounts):
        try:
            recorded = money_residuals.record_residual(
                None, booking_id=booking_id, agency_id=agency_id, quote_id=quote_id, old_ticket_number=old,
                new_ticket_number=new, amount=amount, currency=residual.get("currency") or "BDT",
                refundable=bool(residual.get("refundable", True)), actor=actor, **extra)
            # JSON-safe (Decimal / datetime): the result is stored for replays of the same quote
            out.append(json.loads(json.dumps(recorded, default=str)))
        except Exception as exc:
            write_log(f"RESIDUAL NOT RECORDED — booking {booking_id}, ticket {old}: {exc}",
                      source="flight.operations.exchange", type="error")
            out.append({"status": "failed", "ticket": old, "error": str(exc)})
    return out


def quote_exchange(request: ExchangeQuoteRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    snapshot = _booking(request.pnr, caller, "reissue")
    number = assert_reissuable(snapshot, request.original_ticket_number)
    svc = resolve_request_service(request, query_supplier, snapshot, post_booking=True)
    refuse_shared_flights(svc, snapshot, number, request.replaced_segments)
    refuse_closed_exchange(snapshot, request.replaced_segments, request.new_flight_segments)
    passenger_types = request.passenger_types or (snapshot or {}).get("passenger_types")
    quote = svc.quote_exchange(request, passenger_types)
    quote_id = save_quote("exchange", {
        "pnr": request.pnr,
        "original_ticket_number": request.original_ticket_number,
        "supplier_code": svc.supplier_code,
        "new_flight_segments": request.new_flight_segments,
        "replaced_segments": request.replaced_segments,
        "passenger_types": passenger_types,
        "amount": quote["amount"],
        "currency": quote["currency"],
        "residual": quote.get("residual"),
    })
    body = format_exchange_response(quote, quote_id=quote_id)
    # Travelport reissues every traveller on the reservation; the fee is charged per new ticket
    all_travellers = bool(getattr(svc, "EXCHANGES_ALL_TRAVELLERS", False))
    tickets = _quoted_tickets(svc, snapshot)
    if isinstance(body, dict):
        body["exchange"]["exchanges_all_travellers"] = all_travellers
        rate = bdt_rates([quote["currency"]]).get(quote["currency"])
        body["exchange"]["bdt_rate"] = float(rate) if rate is not None else None      # 1 unit = X BDT, to show the price in BDT
        if snapshot:
            body["our_fee"] = money_hooks.fee_preview("reissue", snapshot.get("booking_id"), snapshot.get("agency_id"),
                                                      quote.get("amount"), quote.get("currency") or "BDT",
                                                      tickets=max(tickets, 1))
    return body


@one_at_a_time
def exchange_ticket(request: ExchangeTicketRequest, caller: Caller) -> Dict[str, Any]:
    """
    One confirm per quote: a second request with the same quote_id while the first runs gets 409
    (ExchangeInProgressError); a repeat after it succeeded gets the first result back (`replayed`).
    When the supplier's answer is unknown (timeout) the lock is kept until it expires, so nobody
    re-runs the exchange before the booking has been checked.
    """
    snapshot = _booking(request.pnr, caller, "reissue")
    if not lock_quote(request.quote_id):
        raise ExchangeInProgressError(
            f"An exchange with quote {request.quote_id} is already in progress for PNR {request.pnr}. "
            f"Wait for it to finish and check the booking before retrying."
        )
    keep_lock = False
    try:
        done = load_quote_result(request.quote_id, request.pnr)
        if done:
            return {**done, "replayed": True,
                    "message": "Ticket already exchanged with this quote — this is the earlier result."}
        result = _exchange_ticket_locked(request, caller, snapshot)
        save_quote_result(request.quote_id, request.pnr, result)
        return result
    except Exception as exc:
        # Known partial state (PQR stored, reissue refused): unlocked, the retry with the same quote
        # reissues only. Unknown outcome (incl. a reissue that timed out): locked until resolved.
        keep_lock = money_hooks.is_unknown_outcome(exc)
        if keep_lock:
            hold_unknown(request.quote_id)
        raise
    finally:
        if not keep_lock:
            unlock_quote(request.quote_id)


def _exchange_ticket_locked(request: ExchangeTicketRequest, caller: Caller,
                            snapshot: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    user_id = caller.user_id
    try:
        saved = load_quote(request.quote_id, "exchange", request.pnr)
    except ValueError as exc:
        original = recorded_number(snapshot, request.original_ticket_number)
        if "expired" in str(exc).lower() and original and snapshot["ticket_statuses"][original] == "REISSUE_PENDING":
            raise ValueError(
                f"The stored reissue for ticket {request.original_ticket_number} has expired, so it can't be retried "
                f"here. The itinerary was already changed: contact support to complete the reissue in the GDS — do "
                f"not request a new quote.") from exc
        raise
    if saved["original_ticket_number"] != request.original_ticket_number:
        raise ValueError("Quote was issued for a different ticket")
    if saved.get("outcome_unknown"):
        raise ExchangeInProgressError(
            f"The last attempt with quote {request.quote_id} has an unknown result. It is being checked with the "
            f"airline; check the booking before retrying.")
    refuse_while_checking(snapshot)
    original = assert_reissuable(snapshot, request.original_ticket_number, allow_pending=bool(saved.get("pqr_number")))
    # Our booking: its owner (post-booking). A PNR we have no record of gets shopping rules (no owner rights).
    svc = (resolve_booking_supplier(saved["supplier_code"], snapshot.get("supplier_id")) if snapshot
           else resolve_supplier(saved["supplier_code"]))
    tolerance = supplier_tolerance(svc)

    if saved.get("pqr_number"):
        # A previous confirm already changed the itinerary and stored the reissue record at the
        # confirmed price — retry only the reissue, never the exchange itself.
        live = {"amount": saved.get("amount"), "currency": saved.get("currency"), "breakdown": saved.get("breakdown"),
                "residual": saved.get("residual"), "context": {"pqr_number": saved["pqr_number"]}}
    else:
        if snapshot:
            refuse_shared_flights(svc, snapshot, original, saved.get("replaced_segments"))
        # 1. Live re-check of the exchange price (Travelport keeps its workbench open for the commit)
        live = svc.quote_exchange(
            ExchangeQuoteRequest(
                pnr=request.pnr,
                original_ticket_number=request.original_ticket_number,
                new_flight_segments=saved["new_flight_segments"],
                replaced_segments=saved.get("replaced_segments"),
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

    # A downgrade collects nothing; the value given back is the residual (frozen after success)
    live["amount"] = max(float(live.get("amount") or 0), 0.0)
    residual = live.get("residual") or saved.get("residual")

    # 3. Payment: hold the collection on the booking agency's wallet(s) — refused (402) before the airline is asked.
    # Sized like the charge: the fee is per ticket this quote exchanges (N6/M14).
    ctx = Context.from_caller(caller)
    booking_id, agency_id = _payer(snapshot, caller)
    collection = live.get("amount") or 0
    if not saved.get("hold_placed"):
        try:
            money.prepare_extra(booking_id, collection, live["currency"], ctx,
                                **_extra_hold_kwargs(_quoted_tickets(svc, snapshot)))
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
                                        "residual": residual, "hold_placed": True},
                     ttl_minutes=24 * 60)
        money_hooks.safely("Keep reissue hold", money.mark_issue_unknown, booking_id)
        log_ticket_status_change(
            request.pnr, [original], "REISSUE_PENDING", "REISSUE_PENDING",
            details={"pqr_number": exc.pqr_number, "quote_id": request.quote_id, "amount": live["amount"],
                     "currency": live["currency"], "error": str(exc)[:500]}, user_id=user_id,
        )
        if money_hooks.is_unknown_outcome(exc):
            # The reissue call itself timed out: the new ticket may exist — the resolver checks before any retry
            _record_unknown_exchange(request, saved, snapshot, svc, booking_id, agency_id, live, residual, ctx, exc,
                                     pqr_number=exc.pqr_number)
        raise
    except Exception as exc:
        if money_hooks.is_unknown_outcome(exc):
            money_hooks.safely("Keep reissue hold", money.mark_issue_unknown, booking_id)
            _record_unknown_exchange(request, saved, snapshot, svc, booking_id, agency_id, live, residual, ctx, exc)
        else:
            money_hooks.safely("Release reissue hold", money.release_extra_holds, booking_id, ctx)
        raise
    consume_quote(request.quote_id)

    # The supplier says which tickets the exchange replaced (Travelport: every traveller on the reservation)
    exchanged = [recorded_number(snapshot, t) or t for t in response.get("exchanged_tickets") or [original]]
    known = (snapshot or {}).get("issued_tickets")
    if known:
        exchanged = [t for t in exchanged if t in known] or [original]
    recorded: Dict[str, Any] = {}
    record_saved = log_reissue(
        request.pnr, exchanged,
        [t for t in response.get("TicketDetails", []) if isinstance(t, dict)],
        saved["new_flight_segments"], live["amount"], live["currency"],
        supplier_reference=response.get("pqr_number"), user_id=user_id,
        replaced_segments=saved.get("replaced_segments"), out=recorded, breakdown=live.get("breakdown"),
    )
    if not record_saved:
        write_log(f"[Exchange] REISSUE NOT RECORDED in DB for PNR {request.pnr}: {response.get('TicketDetails')}",
                  source="flight.operations.exchange_ticket", type="error")
    formatted = format_exchange_response(live, response)
    formatted["exchange"]["exchanged_tickets"] = exchanged
    # old → new ticket per passenger, as recorded (the caller shows these; it must not write tickets itself)
    formatted["exchange"]["tickets"] = recorded.get("tickets") or []
    formatted["pnr"] = request.pnr
    formatted["record_saved"] = record_saved
    formatted["wallet"] = money_hooks.reissued(booking_id, collection, live["currency"], exchanged,
                                               request.quote_id, ctx, _fare_difference(live.get("breakdown")))
    # Only after the supplier succeeded (and after the reissue posting): freeze any residual, per ticket
    if residual:
        formatted["exchange"]["residual"] = residual
        formatted["residuals"] = record_residuals(
            booking_id=booking_id, agency_id=agency_id, quote_id=request.quote_id, residual=residual,
            pairs=formatted["exchange"]["tickets"], exchanged=exchanged, actor=ctx)
    formatted["verification"] = _verify_reissue(svc, request.pnr, exchanged,
                                                [t for t in formatted["exchange"].get("new_ticket_numbers") or [] if t])
    return formatted


def _fare_difference(breakdown: Any) -> float:
    """The extra fare in a reissue's collection (not its taxes or penalty): what reissue commission is paid on."""
    return float(_numeric_parts(breakdown).get("fare_difference") or 0)


def _numeric_parts(breakdown: Any) -> Dict[str, Any]:
    """The quote breakdown's plain figures only (JSON-safe for the stored outcome payload)."""
    return {k: v for k, v in (breakdown or {}).items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)} if isinstance(breakdown, dict) else {}


def _record_unknown_exchange(request: ExchangeTicketRequest, saved: Dict[str, Any], snapshot: Optional[Dict[str, Any]],
                             svc: Any, booking_id: int, agency_id: Optional[int], live: Dict[str, Any],
                             residual: Optional[Dict[str, Any]], ctx: Context, exc: Exception,
                             pqr_number: Any = None) -> None:
    outcomes.record_unknown(
        "reissue", pnr=request.pnr, booking_id=booking_id, agency_id=agency_id, supplier_code=svc.supplier_code,
        supplier_id=(snapshot or {}).get("supplier_id"), quote_id=request.quote_id, error=exc,
        payload={"original_ticket_number": request.original_ticket_number, "amount": live.get("amount"),
                 "currency": live.get("currency"), "residual": residual, "ctx": ctx.to_dict(),
                 "breakdown": _numeric_parts(live.get("breakdown")),
                 "new_flight_segments": saved.get("new_flight_segments"),
                 "replaced_segments": saved.get("replaced_segments"), "pqr_number": pqr_number,
                 # Every live ticket before the attempt: new = live − before, exchanged = before − live
                 "tickets_before": sorted(set((snapshot or {}).get("issued_tickets") or [])
                                          | {request.original_ticket_number})})


# ── Refund ───────────────────────────────────────────────────────────────────

def _refuse_waiver(request: RefundQuoteRequest) -> None:
    """The suppliers price a refund without the waiver, so the wallet would get another amount than the airline pays."""
    if request.waiver_code:
        raise ValueError("A refund with an airline waiver code can't be made here. Refund it at the ticketing desk and "
                         "enter it under Offline Tickets.")


def _only_staff_say_airline_cancelled(request: RefundQuoteRequest, caller: Caller) -> None:
    """It gives our markup back and drops our fee, so an agency can't decide it."""
    if request.airline_cancelled and not caller.is_our_staff:
        raise PermissionError("Only our staff can mark a refund as cancelled by the airline. Send a request to our team")


def _refuse_while_returning(booking_id: int, numbers: List[str]) -> None:
    for number in numbers:
        if outcomes.return_is_open(booking_id, number):
            raise BookingBusyError(f"The last void or refund of ticket {number} is still being checked with the airline. "
                                   f"Wait until the result is confirmed. Our staff can see it in Pending Outcomes.")


def _tax_back(quote: Dict[str, Any]) -> Optional[float]:
    """The taxes in a refund, None when the airline gives one total only."""
    return (quote.get("breakdown") or {}).get("tax_back")


def quote_refund(request: RefundQuoteRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    snapshot = _booking(request.pnr, caller)
    numbers = [assert_live_ticket(snapshot, t, "refunded") for t in request.ticket_numbers]
    _refuse_waiver(request)
    _only_staff_say_airline_cancelled(request, caller)
    booking_id = int(snapshot["booking_id"])
    _refuse_while_returning(booking_id, numbers)
    svc = resolve_request_service(request, query_supplier, snapshot, post_booking=True)
    live = svc.quote_refund(request)
    body = format_refund_response(live)
    # What reaches the wallet, so the agent sees it before confirming
    body["our_fee"] = None if request.airline_cancelled else money_hooks.fee_preview(
        "refund", booking_id, snapshot.get("agency_id"), live.get("amount"), live.get("currency") or "BDT", len(numbers))
    body["wallet_preview"] = money_hooks.refund_preview(booking_id, snapshot.get("agency_id"), numbers, live.get("amount"),
                                                        live.get("currency") or "BDT", Context.from_caller(caller),
                                                        tax=_tax_back(live), airline_cancelled=request.airline_cancelled)
    return body


@one_at_a_time
def refund_ticket(request: RefundTicketRequest, query_supplier: Optional[str], caller: Caller) -> Dict[str, Any]:
    snapshot = _booking(request.pnr, caller, "refund")
    # Sabre refunds by ticket number alone, so a number of another booking must never reach it
    numbers = [assert_live_ticket(snapshot, t, "refunded") for t in request.ticket_numbers]
    _refuse_waiver(request)
    _only_staff_say_airline_cancelled(request, caller)
    booking_id = int(snapshot["booking_id"])
    _refuse_while_returning(booking_id, numbers)
    svc = resolve_request_service(request, query_supplier, snapshot, post_booking=True,
                                  system_job=caller is BACKGROUND)   # pay-later auto-refund always runs (PM-R3-4)

    # 1. Live re-quote
    live = svc.quote_refund(request)
    if not live["refundable"]:
        reason = live.get("reason") or "not refundable through the API"
        raise ValueError(f"Tickets {request.ticket_numbers} cannot be refunded: {reason}")

    # 2. Price guard
    assert_refund_confirmed(live["amount"], live["currency"], request.confirmed_refund_amount,
                            supplier_tolerance(svc), request.confirmed_currency, _public_quote(live))

    # 3. Refund
    ctx = Context.from_caller(caller)
    terms = {"amount": live["amount"], "penalty": live["penalty"], "currency": live["currency"] or "BDT",
             "breakdown": live.get("breakdown"), "reason": request.reason, "cancel_itinerary": request.cancel_itinerary,
             "airline_cancelled": request.airline_cancelled}
    try:
        response = svc.refund_ticket(request, live)
    except Exception as exc:
        if money_hooks.is_unknown_outcome(exc):      # the resolver job asks the supplier; no money moves until then
            outcomes.record_unknown(
                "refund", pnr=request.pnr, booking_id=booking_id, agency_id=snapshot.get("agency_id"),
                supplier_code=svc.supplier_code, supplier_id=snapshot.get("supplier_id"), error=exc,
                payload={"ticket_numbers": numbers, "tickets_before": numbers, "ctx": ctx.to_dict(), **terms})
        raise
    body = {**format_refund_response(live, response), "itinerary_cancelled": False}
    return finish_refund(svc, snapshot, request.pnr, numbers, terms, ctx, caller.user_id, body)


def finish_refund(svc: Any, snapshot: Dict[str, Any], pnr: str, numbers: List[str], terms: Dict[str, Any], ctx: Context,
                  user_id: Optional[str], body: Dict[str, Any]) -> Dict[str, Any]:
    """
    The airline refunded the tickets: pay the wallet, record it, and release the seats after the last ticket.
    The wallet goes first: it posts once however often this runs, so a REFUNDED ticket is always a paid one.
    """
    airline_cancelled = bool(terms.get("airline_cancelled"))
    body["wallet"] = money_hooks.refunded(int(snapshot["booking_id"]), numbers, terms["amount"], terms["currency"], ctx,
                                          tax=_tax_back(terms), airline_cancelled=airline_cancelled)
    left = [t for t in snapshot.get("issued_tickets") or [] if t not in numbers]
    body["record_saved"] = log_refund(pnr, numbers, terms["amount"], terms["penalty"], terms["currency"],
                                      tax=_tax_back(terms), reason=terms.get("reason"),
                                      user_id=user_id, airline_cancelled=airline_cancelled)
    if left or not terms.get("cancel_itinerary") or snapshot.get("unflown_segments") == 0:
        return body

    refunded = {ticket_digits(t) for t in numbers}
    try:
        others = [t for t in _live_tickets(svc, pnr, snapshot) if t not in refunded]
    except Exception as exc:
        write_log(f"[Refund] Could not list tickets on {pnr} after the refund: {exc}",
                  source="flight.operations.refund_ticket", type="warning")
        body["warning"] = "Ticket refunded. The flights were left booked because the remaining tickets could not be checked."
        return body
    if not others:
        _release_seats(svc, pnr, body, "refunded", user_id, booking_status=None)     # the booking stays Refunded
    return body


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

    # All or nothing: a ticket that may not be voided or refunded here leaves the whole booking to our staff
    if row["mode"] == "void":
        for number in tickets:
            assert_voidable(snapshot, number)
        left = list(tickets)
        while left:
            # Cancel the itinerary with the last void only, so the PNR stays until every ticket is voided
            number, others = left[0], left[1:]
            body = void_ticket(VoidTicketRequest(pnr=pnr, ticket_number=number, also_voiding=others,
                                                 cancel_itinerary=not others), None, BACKGROUND)
            if body.get("status") != "success":
                raise ValueError(f"Void of {number} failed: {body.get('errors') or body.get('message')}")
            left = [n for n in others if n not in (body.get("voided_tickets") or [])]
        return {"status": "voided", "tickets": tickets}

    for number in tickets:
        assert_live_ticket(snapshot, number, "refunded")
    quote_request = RefundQuoteRequest(pnr=pnr, ticket_numbers=tickets)
    svc = resolve_request_service(quote_request, None, snapshot, post_booking=True, system_job=True)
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
    # With a PNR: post-booking data of an existing booking (owner supplier); without: shopping.
    return resolve_request_service(request, query_supplier, _booking(pnr, caller) if pnr else None,
                                   post_booking=bool(pnr))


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
