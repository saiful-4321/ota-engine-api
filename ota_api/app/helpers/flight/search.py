"""
app/helpers/flight/search.py

Supplier fan-out search: runs every selected supplier in parallel, tags each flight (and its
segments) with the supplier that returned it, merges the results by price and logs the search.
"""

import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import copy_context
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, Request

from app.helpers.common import write_log
from app.utils.request_utils import get_client_ip
from app.utils.flight.errors import SupplierError
from app.helpers.flight.access import Caller, require_agency
from app.helpers.flight.bdt import add_to_flights, bdt_rates
from app.helpers.flight.logger import log_search_request
from app.helpers.flight.registry import (
    ALL_SUPPLIERS, get_active_flight_suppliers, is_provider_key, resolve_supplier,
)
from app.helpers.flight.responses import error_response
from app.helpers.flight_policy.service import sellable_flights
from app.helpers.pricing.service import MODE_LIVE, attach_search_prices, pricing_mode
from app.models.flight_schemas import FlightSearchRequest
from app.utils.flight import build_search_filters, format_search_response

SEARCH_TIMEOUT_SECONDS = 75
_search_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="flight-search")


# ── Supplier tagging ─────────────────────────────────────────────────────────

def _get_provider_title(integration_provider: str) -> str:
    prov = str(integration_provider or "").lower()
    if "travelport" in prov or "galileo" in prov:
        return "Travelport"
    elif "sabre" in prov:
        return "Sabre"
    elif "amadeus" in prov:
        return "Amadeus"
    return integration_provider.title() if integration_provider else "Sabre"


def _tag_segments(flight: Dict[str, Any], supplier_code: str) -> None:
    """
    Segments carry the supplier code, so /price and /book route to the PCC that returned the fare, and
    their leg, so /book reads the trip as the search did.
    """
    for index, leg in enumerate(flight.get("legs") or []):
        if not isinstance(leg, dict):
            continue
        for seg in leg.get("segments") or []:
            if isinstance(seg, dict):
                seg["supplier_code"] = supplier_code
                seg["leg"] = index


def tag_flight_with_supplier(flight: Dict[str, Any], sup_cfg: Any) -> None:
    """Enriches each flight (and its segments) with supplier metadata and NDC tags."""
    prov_title = _get_provider_title(sup_cfg.integration_provider)
    flight["supplier_code"] = sup_cfg.supplier_code
    flight["supplier_id"]   = getattr(sup_cfg, "supplier_id", None)
    flight["supplier"]      = sup_cfg.supplier_code
    flight["supplier_name"] = sup_cfg.supplier_name
    flight["apiProvider"]   = prov_title
    flight["api_provider"]  = sup_cfg.integration_provider
    flight["pcc"]           = sup_cfg.pcc

    _tag_segments(flight, sup_cfg.supplier_code)

    # Determine NDC fare: from provider payload OR supplier configuration
    sup_type = str(getattr(sup_cfg, "supplier_type", "") or "").upper()
    sup_code = str(getattr(sup_cfg, "supplier_code", "") or "").lower()
    sup_name = str(getattr(sup_cfg, "supplier_name", "") or "").lower()
    is_ndc_supplier = (sup_type == "NDC" or "ndc" in sup_code or "ndc" in sup_name)

    is_ndc = bool(flight.get("isNdc") or flight.get("is_ndc") or is_ndc_supplier)
    flight["isNdc"]          = is_ndc
    flight["is_ndc"]         = is_ndc
    flight["fareType"]       = "NDC" if is_ndc else flight.get("fareType", "GDS")
    flight["fare_type"]      = flight["fareType"]
    flight["contentSource"]  = "NDC" if is_ndc else flight.get("contentSource", "GDS")

    tags = list(flight.get("tags") or [])
    if is_ndc and "NDC" not in tags:
        tags.append("NDC")
    flight["tags"] = tags


# ── Fan-out ──────────────────────────────────────────────────────────────────

def _price_key(flight: Dict[str, Any]) -> float:
    price = flight.get("price")
    for val in (flight.get("numericPrice"), price.get("total") if isinstance(price, dict) else None):
        try:
            if val is not None:
                return float(val)
        except (TypeError, ValueError):
            continue
    return float("inf")


def _bdt_price(flight: Dict[str, Any], rates: Dict[str, float]) -> float:
    """For sorting. A fare without a BDT price can't be booked, so it comes last."""
    rate = rates.get(str(flight.get("currency") or "BDT").upper())
    return _price_key(flight) * rate if rate else float("inf")


def _search_one(svc: Any, request: FlightSearchRequest) -> Dict[str, Any]:
    raw = svc.search_flights(request)
    formatted = format_search_response(svc.integration_provider, raw)
    if not isinstance(formatted, dict):
        raise SupplierError(f"Unexpected search response from {svc.supplier_code}")
    is_sabre = str(svc.integration_provider or "").lower() == "sabre"
    for flight in formatted.get("flights") or []:
        tag_flight_with_supplier(flight, svc.config)
        if is_sabre:
            # Sabre numbers itineraries 1, 2, 3… per response, so ids repeat across suppliers and cabins.
            # Sabre never reads this id back (pricing and booking use the segments), so make it unique.
            flight["id"] = f"{svc.supplier_code}-{request.cabin_class}-{flight.get('id', '')}"
    return formatted


# "Any class" on Sabre: BFM prices one cabin per request, so each cabin is searched in parallel and merged.
# Travelport takes several cabins in one request (travelport_service), so it stays a single call.
ANY_CABIN_SEARCH = ("Y", "S", "C", "F")


def _search_tasks(suppliers: Dict[str, Any], request: FlightSearchRequest) -> Dict[str, tuple]:
    tasks: Dict[str, tuple] = {}
    for code, svc in suppliers.items():
        if request.cabin_class == "ALL" and str(svc.integration_provider or "").lower() == "sabre":
            for cabin in ANY_CABIN_SEARCH:
                tasks[f"{code}:{cabin}"] = (svc, request.copy(update={"cabin_class": cabin}))
        else:
            tasks[code] = (svc, request)
    return tasks


def _collect_search_results(futures: Dict[str, Any], not_done: set):
    merged_flights: List[Dict[str, Any]] = []
    supplier_metadata: Dict[str, Any] = {}
    errors_by_supplier: Dict[str, str] = {}
    first_error: Optional[Exception] = None

    for code, fut in futures.items():
        if fut in not_done:
            fut.cancel()
            errors_by_supplier[code] = f"timed out after {SEARCH_TIMEOUT_SECONDS}s"
            continue
        try:
            fmt = fut.result()
        except Exception as exc:
            first_error = first_error or exc
            errors_by_supplier[code] = str(exc)
            write_log(f"[Search] Supplier '{code}' failed: {exc}", source="flight.search", type="warning")
            continue
        merged_flights.extend(fmt.get("flights") or [])
        supplier_metadata[code] = fmt.get("metadata", {})
    return merged_flights, supplier_metadata, errors_by_supplier, first_error


def _suppliers_for_search(supplier: str) -> Dict[str, Any]:
    ident = str(supplier or ALL_SUPPLIERS).strip()
    if ident.lower() == ALL_SUPPLIERS:
        suppliers = get_active_flight_suppliers(service="flight")
    elif is_provider_key(ident):
        suppliers = get_active_flight_suppliers(service="flight", provider=ident)
    else:
        svc = resolve_supplier(ident)
        return {svc.supplier_code: svc}
    # No active supplier (for this provider): call nobody. Never fall back to a guessed or
    # blank-credential supplier - _fan_out answers "no active supplier" instead.
    return suppliers or {}


def _fan_out(request: FlightSearchRequest, supplier: str) -> Dict[str, Any]:
    suppliers = _suppliers_for_search(supplier)
    if not suppliers:
        return {
            "status":  "no_results",
            "message": f"No active supplier is available for '{supplier or ALL_SUPPLIERS}'.",
            "metadata": {
                "total_results": 0, "suppliers_queried": [], "suppliers_succeeded": [],
                "suppliers_failed": {}, "per_supplier": {}, "supplier_response_time_ms": 0,
            },
            "filters": build_search_filters([]),
            "flights": [],
        }
    t_start = time.monotonic()
    tasks = _search_tasks(suppliers, request)
    # copy_context: the monitoring panel then knows which search and user a supplier call belongs to
    futures = {key: _search_pool.submit(copy_context().run, _search_one, svc, req) for key, (svc, req) in tasks.items()}
    _, not_done = wait(futures.values(), timeout=SEARCH_TIMEOUT_SECONDS)
    supplier_ms = int((time.monotonic() - t_start) * 1000)

    merged_flights, supplier_metadata, errors_by_supplier, first_error = _collect_search_results(futures, not_done)

    if errors_by_supplier and len(errors_by_supplier) == len(futures):
        # Every supplier failed — this is an outage, not "no flights"
        if len(futures) == 1 and first_error is not None:
            raise first_error
        raise SupplierError(f"All suppliers failed: {errors_by_supplier}")

    rates = {code: float(rate) for code, rate in bdt_rates(flight.get("currency") for flight in merged_flights).items()}
    merged_flights.sort(key=lambda flight: _bdt_price(flight, rates))

    return {
        "status":  "success" if merged_flights else "no_results",
        "message": "Flights found" if merged_flights else "No flights found across any supplier.",
        "metadata": {
            "total_results":             len(merged_flights),
            "suppliers_queried":         list(suppliers.keys()),
            # A supplier succeeded when at least one of its searches (one per cabin for "Any class") did.
            "suppliers_succeeded":       [c for c in suppliers
                                          if any(k == c or k.startswith(f"{c}:") for k in futures if k not in errors_by_supplier)],
            "suppliers_failed":          errors_by_supplier,
            "per_supplier":              supplier_metadata,
            "supplier_response_time_ms": supplier_ms,
            # 1 unit = X BDT (the wallet's rate), to show every fare in BDT. The fares themselves stay in the
            # supplier's currency. A currency without a rate is left out.
            "bdt_rates":                 rates,
        },
        "filters": build_search_filters(merged_flights),
        "flights": merged_flights,
    }


def _keep_asked_flights(formatted: Dict[str, Any], request: FlightSearchRequest) -> None:
    """Suppliers do not always follow the asked journeys, stops and airlines, so they are checked again here."""
    journeys = _asked_journeys(request)
    most_stops = 0 if request.direct_flights_only else request.max_stops
    airlines = request.included_airlines
    _keep(formatted, [flight for flight in formatted["flights"]
                      if len(flight.get("legs") or []) == journeys
                      and (most_stops is None or _stops(flight) <= most_stops)
                      and (not airlines or flight["airline"]["code"] in airlines)])


def _asked_journeys(request: FlightSearchRequest) -> int:
    if request.trip_type == "multi_city":
        return len(request.segments)
    return 2 if request.trip_type == "round_trip" else 1


def _stops(flight: Dict[str, Any]) -> int:
    """The stops of the journey with the most stops."""
    return max((max(len(leg.get("segments") or []) - 1, len(leg.get("stops") or [])) for leg in flight.get("legs") or []), default=0)


def _hide_closed_flights(formatted: Dict[str, Any], agency_id: Optional[int]) -> None:
    """Takes out the flights our sales policies close for this agency."""
    hidden = _keep(formatted, sellable_flights(formatted["flights"], agency_id))
    if hidden:
        formatted["metadata"]["hidden_by_policy"] = hidden


def _keep(formatted: Dict[str, Any], flights: List[Dict[str, Any]]) -> int:
    """Leaves only these flights in the answer. Returns how many were taken out."""
    hidden = len(formatted["flights"]) - len(flights)
    if hidden:
        formatted["flights"] = flights
        formatted["filters"] = build_search_filters(flights)
        formatted["metadata"]["total_results"] = len(flights)
        if not flights:
            formatted.update({"status": "no_results", "message": "No flights found across any supplier."})
    return hidden


def _price_results(flights: List[Dict[str, Any]], request: FlightSearchRequest, caller: Caller) -> None:
    """Each flight gets the agency's net fare and its breakdown (unless pricing is switched off), and its price in BDT."""
    if flights and pricing_mode() == MODE_LIVE:
        attach_search_prices(flights, request, caller.agency_id, full=caller.sees_full_pricing)
    add_to_flights(flights, caller.agency_id, request.adults + request.children + request.infants)


def run_flight_search(
    request: FlightSearchRequest,
    http_request: Request,
    background_tasks: BackgroundTasks,
    supplier: str,
    caller: Caller,
):
    """
    Runs the search and schedules the search log. Returns the response body or a JSON error response.
    The caller must act as an active agency.
    """
    require_agency(caller)
    search_id  = str(uuid.uuid4())
    t_start    = time.monotonic()
    client_meta = {
        "ip_address": get_client_ip(http_request),
        "user_agent": http_request.headers.get("user-agent", "")[:500],
    }
    log_kwargs = {
        "request": request,
        "user_id": caller.user_id,
        "session_id": http_request.headers.get("x-session-id"),
        "search_id": search_id,
    }

    try:
        formatted = _fan_out(request, supplier)
        _keep_asked_flights(formatted, request)
        _hide_closed_flights(formatted, caller.agency_id)
        meta = formatted["metadata"]
        meta["search_id"] = search_id
        meta["api_response_time_ms"] = int((time.monotonic() - t_start) * 1000)
        meta.update(client_meta)

        background_tasks.add_task(
            log_search_request,
            supplier=",".join(meta["suppliers_succeeded"]) or supplier,
            result_count=meta["total_results"],
            metadata={k: meta[k] for k in ("supplier_response_time_ms", "api_response_time_ms", *client_meta)},
            status="success",
            **log_kwargs,
        )
        _price_results(formatted["flights"], request, caller)
        return formatted
    except Exception as exc:
        background_tasks.add_task(
            log_search_request,
            supplier=supplier,
            metadata={"api_response_time_ms": int((time.monotonic() - t_start) * 1000), **client_meta},
            status="error",
            **log_kwargs,
        )
        return error_response(exc, "search")
