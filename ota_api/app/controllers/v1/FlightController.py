from typing import Any, Dict

from fastapi import APIRouter, BackgroundTasks, Body, Query, Request

from app.models.flight_schemas import (
    FlightSearchRequest, FlightPricingRequest, FlightBookingRequest, TicketingRequest,
    PNRDetailsRequest, CancelItineraryRequest, VoidTicketRequest, ExchangeTicketRequest,
    ExchangeQuoteRequest, RefundQuoteRequest, RefundTicketRequest,
    SeatMapRequest, BaggageAllowanceRequest, QueueRequest, FareRulesRequest,
    RepricePNRRequest, PassengerUpdateRequest, SSRRequest, SegmentCancelRequest, SplitPNRRequest,
    TicketingDeadlineRequest, HoldExpireRequest,
)
from app.helpers.flight import ALL_SUPPLIERS, operations, changes, handle_errors, run_flight_search
from app.helpers.flight.access import get_caller

# Endpoints are plain `def`: FastAPI runs them in its threadpool, so blocking supplier HTTP calls
# never stall the event loop. Workflows live in app/helpers/flight (search, operations).
# Every endpoint resolves the caller (acting user + agency, see access.py) — 403 when it is not allowed.
router = APIRouter()

_S = Query(
    default=None,
    description=(
        "Supplier code (e.g. 'SABRE-BD-DAC') or provider key (e.g. 'sabre'). Optional: the supplier is "
        "taken from the request body, the booking record (PNR operations) or the flight segments."
    )
)
_SEARCH_S = Query(
    default=ALL_SUPPLIERS,
    description=(
        "'all' (default) searches every active supplier; a provider key ('sabre', 'travelport') searches "
        "that provider's active suppliers; a supplier code ('SABRE-BD-DAC') searches only that supplier."
    )
)


# ===========================================================================
# Search
# ===========================================================================

@router.post(
    "/search",
    summary="Search Flights",
    description=(
        "Supplier-agnostic search. By default (`?supplier=all`) every active supplier is searched in "
        "parallel and results are merged by price. `?supplier=sabre` / `?supplier=travelport` limits the "
        "fan-out to one provider; a supplier code like `?supplier=SABRE-BD-DAC` queries one supplier. "
        "Every search is logged asynchronously to `at_flight_search_requests_log`."
    )
)
@handle_errors
def search_flights(
    request: FlightSearchRequest,
    http_request: Request,
    background_tasks: BackgroundTasks,
    supplier: str = _SEARCH_S,
):
    return run_flight_search(request, http_request, background_tasks, supplier, get_caller(http_request))


# ===========================================================================
# Pricing
# ===========================================================================

@router.post("/price", summary="Price / Revalidate Itinerary",
             description="Verifies live pricing for a given flight itinerary.")
@handle_errors
def price_flight(request: FlightPricingRequest, http_request: Request, supplier: str = _S):
    return operations.price_flight(request, supplier, get_caller(http_request))


# ===========================================================================
# Booking (PNR)
# ===========================================================================

@router.post("/book", summary="Create Booking (PNR)",
             description=(
                 "Creates a passenger name record to lock in the reservation. The booking is recorded at "
                 "the price the supplier stored in the PNR; `price_check` reports any difference from the "
                 "price the client sent."
             ))
@handle_errors
def book_flight(request: FlightBookingRequest, http_request: Request, supplier: str = _S):
    return operations.book(request, supplier, get_caller(http_request))


@router.post("/pnr/details", summary="Get PNR Details",
             description="Retrieves full details of an existing booking / PNR.")
@handle_errors
def pnr_details(request: PNRDetailsRequest, http_request: Request, supplier: str = _S):
    return operations.pnr_details(request, supplier, get_caller(http_request))


@router.post("/ticket/status", summary="Live Ticket Check",
             description="Every ticket on the PNR as the supplier has it now (live or not, coupon statuses where the "
                         "supplier gives them), differences from our records, and the booked fare's change / refund "
                         "rules. Coupon statuses are copied onto our records. Call it before a reissue or refund screen.")
@handle_errors
def ticket_status(request: PNRDetailsRequest, http_request: Request, supplier: str = _S,
                  rules: bool = Query(True, description="Include the booked fare's change / refund rules."),
                  details: bool = Query(False, description="Include the PNR details (as /pnr/details gives them) "
                                                           "from the same supplier read where possible.")):
    return operations.ticket_status(request, supplier, get_caller(http_request), with_rules=rules, with_details=details)


@router.post("/pnr/cancel", summary="Cancel Itinerary",
             description=(
                 "Cancels an existing itinerary / PNR. Refused while the PNR has issued tickets — "
                 "void or refund them first, otherwise their value can be lost."
             ))
@handle_errors
def pnr_cancel(request: CancelItineraryRequest, http_request: Request, supplier: str = _S):
    return operations.cancel_pnr(request, supplier, get_caller(http_request))


@router.post(
    "/pnr/reprice",
    summary="Reprice PNR",
    description=(
        "Re-prices the itinerary on an existing PNR (Sabre: live reprice, stores a fresh price quote; "
        "Travelport: stored fare, re-validated at ticketing). Returns the fare for customer confirmation."
    )
)
@handle_errors
def pnr_reprice(request: RepricePNRRequest, http_request: Request, supplier: str = _S):
    return operations.reprice_pnr(request, supplier, get_caller(http_request))


# ===========================================================================
# Booking changes — the PNR is kept and tickets are not reissued.
# Passengers and segments are addressed by position (1 = first), as listed by /pnr/details.
# 422 = invalid request, 400 = does not fit this PNR, 501 = not available for this supplier.
# ===========================================================================

@router.post(
    "/pnr/passengers/update",
    summary="Update Passenger Details",
    description=(
        "Adds or replaces a passenger's passport (DOCS), frequent-flyer number, email and phone (also sent to "
        "the airline as CTCE / CTCM). Several passengers per call. `name` corrects a name — Sabre only, before "
        "ticketing, and the airline may still refuse it."
    ),
)
@handle_errors
def pnr_passengers_update(request: PassengerUpdateRequest, http_request: Request, supplier: str = _S):
    return changes.update_passengers(request, supplier, get_caller(http_request))


@router.post(
    "/pnr/ssr/add",
    summary="Add SSR",
    description=(
        "Adds special service requests: meals (VGML, MOML …), wheelchair (WCHR / WCHS / WCHC), UMNR, pets, "
        "bassinet (BSCT), medical (MEDA) … for all segments or the listed ones. SSRs already on the PNR are "
        "skipped. System SSRs (DOCS, FQTV, CTCE …) are rejected — use /pnr/passengers/update."
    ),
)
@handle_errors
def pnr_ssr_add(request: SSRRequest, http_request: Request, supplier: str = _S):
    return changes.add_ssrs(request, supplier, get_caller(http_request))


@router.post(
    "/pnr/ssr/remove",
    summary="Remove SSR",
    description=(
        "Removes SSRs by passenger and code. Nothing is removed unless every listed SSR exists. "
        "Travelport: special meals only (other SSRs return 501)."
    ),
)
@handle_errors
def pnr_ssr_remove(request: SSRRequest, http_request: Request, supplier: str = _S):
    return changes.remove_ssrs(request, supplier, get_caller(http_request))


@router.post(
    "/pnr/segments/cancel",
    summary="Cancel Segments",
    description=(
        "Cancels some flights of an unticketed PNR (e.g. the return of a round trip) and keeps the rest. "
        "Reprice (/pnr/reprice) before ticketing. Cancelling every segment → use /pnr/cancel; ticketed PNRs "
        "need /ticket/exchange or /ticket/refund."
    ),
)
@handle_errors
def pnr_segments_cancel(request: SegmentCancelRequest, http_request: Request, supplier: str = _S):
    return changes.cancel_segments(request, supplier, get_caller(http_request))


@router.post(
    "/pnr/split",
    summary="Split PNR",
    description=(
        "Moves the listed passengers to a new PNR (returned as `new_pnr`) so they can be changed, cancelled or "
        "refunded on their own. At least one passenger stays; lap infants stay with an adult. Travelport only "
        "(Sabre and Verteil return 501): split it with the supplier, then send the PNR it gave as `new_pnr`, and only "
        "our records are divided. Fares, pricing and the wallet hold follow each passenger; nothing is charged."
    ),
)
@handle_errors
def pnr_split(request: SplitPNRRequest, http_request: Request, supplier: str = _S):
    return changes.split_pnr(request, supplier, get_caller(http_request))


@router.post(
    "/pnr/ticketing-deadline",
    summary="Ticketing Deadline",
    description=(
        "Live ticketing deadline: the airline's (supplier field or airline message such as 'TKT BY 12NOV 2359') "
        "and our hold limit (supplier hold_time_limit), whichever is earlier, with minutes left. "
        "The airline deadline is saved on the booking."
    ),
)
@handle_errors
def pnr_ticketing_deadline(request: TicketingDeadlineRequest, http_request: Request, supplier: str = _S):
    return changes.ticketing_deadline(request, supplier, get_caller(http_request))


@router.post(
    "/holds/expire",
    summary="Expire Unticketed Holds",
    description=(
        "Staff / scheduler job: cancels unticketed bookings whose deadline has passed (or passes within "
        "`grace_minutes`), after re-checking each PNR live. `dry_run` lists them without cancelling."
    ),
)
@handle_errors
def holds_expire(request: HoldExpireRequest, http_request: Request):
    return changes.expire_holds(request, get_caller(http_request))


@router.post("/pnr/queue", summary="Place PNR on Queue",
             description="Places a PNR on a specific agency queue.")
@handle_errors
def queue_place(request: QueueRequest, http_request: Request, supplier: str = _S):
    return operations.queue_pnr(request, supplier, get_caller(http_request))


# ===========================================================================
# Ticketing
# ===========================================================================

@router.post("/ticket/issue", summary="Issue Flight Ticket",
             description=(
                 "Issues electronic tickets for a PNR. The fare is re-checked with the supplier first; if it "
                 "is higher than `confirmed_total` (or the booked fare when omitted), nothing is issued and "
                 "HTTP 409 returns the new price for the customer to accept."
             ))
@handle_errors
def ticket_issue(request: TicketingRequest, http_request: Request, supplier: str = _S):
    return operations.issue_ticket(request, supplier, get_caller(http_request))


@router.post("/ticket/void", summary="Void Flight Ticket",
             description="Voids a previously issued electronic ticket (typically same day as issue).")
@handle_errors
def ticket_void(request: VoidTicketRequest, http_request: Request, supplier: str = _S):
    return operations.void_ticket(request, supplier, get_caller(http_request))


@router.post("/ticket/exchange/quote", summary="Quote Ticket Exchange (Reissue)",
             description=(
                 "Prices an exchange of an issued ticket to new flights without changing anything. Returns the "
                 "amount to collect and a `quote_id` for /ticket/exchange."
             ))
@handle_errors
def ticket_exchange_quote(request: ExchangeQuoteRequest, http_request: Request, supplier: str = _S):
    return operations.quote_exchange(request, supplier, get_caller(http_request))


@router.post("/ticket/exchange", summary="Exchange Ticket (Reissue)",
             description=(
                 "Reissues the ticket priced by /ticket/exchange/quote. The exchange is re-priced live first; "
                 "if the amount to collect is higher than `confirmed_amount`, nothing is submitted and "
                 "HTTP 409 returns the new amount."
             ))
@handle_errors
def ticket_exchange(request: ExchangeTicketRequest, http_request: Request):
    return operations.exchange_ticket(request, get_caller(http_request))


@router.post("/jobs/resolve-unknown", summary="Settle unknown issue / reissue outcomes",
             description=(
                 "Background job (back office scheduler, `flight:job resolve-unknown`): for every ticket issue or "
                 "reissue whose supplier answer was unknown, asks the supplier and records + charges the tickets, "
                 "or releases the wallet hold. Only system jobs and engine staff may run it."
             ))
@handle_errors
def resolve_unknown_outcomes(http_request: Request, limit: int = Query(25, ge=1, le=200)):
    from app.helpers.flight import outcomes
    from app.helpers.flight.access import can_run_jobs
    if not can_run_jobs(get_caller(http_request)):
        raise PermissionError("Only a system job or engine staff can run flight jobs")
    return {"status": "success", **outcomes.resolve_pending(limit)}


@router.post("/jobs/time-limits", summary="Read the airline time limits",
             description=(
                 "Background job (back office scheduler, `flight:job time-limits`): reads unticketed PNRs from the "
                 "supplier and saves the airline's time limit. Only system jobs and engine staff may run it."
             ))
@handle_errors
def refresh_time_limits(http_request: Request, limit: int = Query(10, ge=1, le=50)):
    from app.helpers.flight import time_limits
    from app.helpers.flight.access import can_run_jobs
    if not can_run_jobs(get_caller(http_request)):
        raise PermissionError("Only a system job or engine staff can run flight jobs")
    return {"status": "success", **time_limits.refresh(limit)}


@router.post("/jobs/ticket-check", summary="Compare our tickets with the airline's",
             description=(
                 "Background job (back office scheduler, `flight:job ticket-check`): reads recently ticketed PNRs from "
                 "the supplier and returns every ticket that differs from our records. It changes nothing. Only system "
                 "jobs and engine staff may run it."
             ))
@handle_errors
def check_tickets(http_request: Request, limit: int = Query(20, ge=1, le=50)):
    from app.helpers.flight import ticket_check
    from app.helpers.flight.access import can_run_jobs
    if not can_run_jobs(get_caller(http_request)):
        raise PermissionError("Only a system job or engine staff can run flight jobs")
    return {"status": "success", **ticket_check.compare(limit)}


@router.post("/jobs/schedule-check", summary="Find flights the airline changed or cancelled",
             description=(
                 "Background job (back office scheduler, `flight:job schedule-check`): reads ticketed PNRs with a flight "
                 "ahead from the supplier and returns every flight that differs from our records. It changes nothing. "
                 "Only system jobs and engine staff may run it."
             ))
@handle_errors
def check_schedules(http_request: Request, limit: int = Query(10, ge=1, le=50)):
    from app.helpers.flight import schedule_check
    from app.helpers.flight.access import can_run_jobs
    if not can_run_jobs(get_caller(http_request)):
        raise PermissionError("Only a system job or engine staff can run flight jobs")
    return {"status": "success", **schedule_check.check(limit)}


def _outcome_desk(http_request: Request):
    """
    Pending-outcome follow-up (back office Flight → Pending outcomes): the back office system account (the
    staff member as acting user, recorded on the row), a background job or engine staff.
    """
    from app.helpers.flight.access import SYSTEM_ROLE, can_run_jobs
    caller = get_caller(http_request)
    token_user = getattr(http_request.state, "user", None)
    role = str(getattr(token_user, "users_roles", "") or "").strip().lower()
    channel = str(http_request.headers.get("X-Channel") or "").strip().lower()
    if can_run_jobs(caller) or (role == SYSTEM_ROLE and channel == "backoffice"):
        return caller
    raise PermissionError("Only the back office, a system job or engine staff can work pending outcomes")


@router.post("/outcomes/{outcome_id}/check", summary="Check one pending outcome again",
             description="Asks the supplier about one unknown / manual issue or reissue outcome now (same resolver as the job).")
@handle_errors
def check_pending_outcome(outcome_id: int, http_request: Request):
    from app.helpers.flight import outcomes
    _outcome_desk(http_request)
    return {"status": "success", **outcomes.check_one(outcome_id)}


@router.post("/outcomes/{outcome_id}/resolve", summary="Mark a pending outcome resolved",
             description="A person settled the case outside the system; closes it with their note. No money moves.")
@handle_errors
def resolve_pending_outcome(outcome_id: int, http_request: Request, body: Dict[str, Any] = Body(...)):
    from app.helpers.flight import outcomes
    caller = _outcome_desk(http_request)
    return {"status": "success", **outcomes.mark_resolved(outcome_id, str(body.get("note") or ""), caller.user_id)}


@router.post("/outcomes/{outcome_id}/booking", summary="Save the PNR of a lost booking",
             description="Staff found the PNR at the airline: it is read, compared with what was asked for, and saved.")
@handle_errors
def save_lost_booking(outcome_id: int, http_request: Request, found: PNRDetailsRequest):
    from app.helpers.flight import lost_bookings
    caller = _outcome_desk(http_request)
    return {"status": "success", **lost_bookings.save_found(found, outcome_id, caller.user_id)}


@router.post("/outcomes/{outcome_id}/no-booking", summary="Close a lost booking: the airline has none",
             description="Staff found no booking at the airline (or cancelled it there): the wallet hold is released.")
@handle_errors
def close_lost_booking(outcome_id: int, http_request: Request, body: Dict[str, Any] = Body(...)):
    from app.helpers.flight import lost_bookings
    caller = _outcome_desk(http_request)
    return {"status": "success", **lost_bookings.not_made(outcome_id, str(body.get("note") or ""), caller.user_id)}


@router.post("/ticket/refund/quote", summary="Quote Ticket Refund",
             description="Prices a refund (refundable amount and penalty) without changing anything.")
@handle_errors
def ticket_refund_quote(request: RefundQuoteRequest, http_request: Request, supplier: str = _S):
    return operations.quote_refund(request, supplier, get_caller(http_request))


@router.post("/ticket/refund", summary="Refund Ticket",
             description=(
                 "Refunds tickets. The refund is re-quoted live first; if the refundable amount is lower than "
                 "`confirmed_refund_amount`, nothing is submitted and HTTP 409 returns the new amount."
             ))
@handle_errors
def ticket_refund(request: RefundTicketRequest, http_request: Request, supplier: str = _S):
    return operations.refund_ticket(request, supplier, get_caller(http_request))


# ===========================================================================
# Ancillaries
# ===========================================================================

@router.post("/seats/map", summary="Get Seat Map",
             description=(
                 "Seat map of one flight segment with each seat's status, price and features "
                 "(window, exit row, extra legroom, bassinet …). Same response shape for every supplier. "
                 "Some airlines do not publish seat maps through the GDS; those return 502 with the airline's message."
             ))
@handle_errors
def seat_map(request: SeatMapRequest, http_request: Request, supplier: str = _S):
    return operations.seat_map(request, supplier, get_caller(http_request))


@router.post(
    "/baggage/allowance",
    summary="Get Baggage Allowance",
    description=(
        "Checked and cabin allowance of a booked PNR per passenger type and route, plus the airline's "
        "excess-baggage charges when the supplier returns them (Sabre)."
    )
)
@handle_errors
def baggage_allowance(request: BaggageAllowanceRequest, http_request: Request, supplier: str = _S):
    return operations.baggage_allowance(request, supplier, get_caller(http_request))


@router.post(
    "/fare/rules",
    summary="Get Fare Rules",
    description=(
        "Change and refund penalties. Send `pnr` for a booked fare (every supplier), or `offer_id` + "
        "`supplier` from /search for rules before booking (Travelport). `include_text` adds the airline's "
        "rule text per category."
    )
)
@handle_errors
def fare_rules(request: FareRulesRequest, http_request: Request, supplier: str = _S):
    return operations.fare_rules(request, supplier, get_caller(http_request))
