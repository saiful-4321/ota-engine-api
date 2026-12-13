"""
The one place the engine prices a fare. Search, booking and issue call this; none of them do
commission or markup maths themselves, so a pricing change is made here (and in the evaluator) only.

PRICING_MODE (config.py):
  off     nothing is priced
  shadow  search results are priced in the background and only logged; bookings record the pricing
          but the agency is charged the supplier fare (gross), as before
  live    search results show the agency's net fare; bookings hold and charge the net fare, and the
          issue posts commission, markup and AIT to the books (finance/booking.py)

A booking records how it was charged ("gross" or "net"), so switching the mode never changes how an
existing booking is issued.
"""
import logging
import time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import config

from app.helpers.pricing.config_store import pricing_config
from app.helpers.pricing.evaluator import PricingEvaluator
from app.helpers.pricing.flight_fare import (
    booking_flight, booking_pax, fare_from_flight, infer_trip_type, pax_counts, search_from_flight,
)

logger = logging.getLogger("pricing")

MODE_OFF, MODE_SHADOW, MODE_LIVE = "off", "shadow", "live"
CHARGED_GROSS, CHARGED_NET = "gross", "net"

# The parts of a priced fare kept on a booking (in the fare currency and in BDT)
AMOUNT_KEYS = ("total_gross", "supplier_commission", "supplier_net", "agent_commission", "agent_markup",
               "total_ait", "vendor_charge", "net_fare", "ota_profit")


NOT_PRICED = {"success": False, "message": "This fare could not be priced."}


class PricingRefused(ValueError):
    """The fare can't be sold as priced (no pricing config, a missing FX rate, or the margin guard)."""


def pricing_mode() -> str:
    mode = config.PRICING_MODE
    return mode if mode in (MODE_OFF, MODE_SHADOW, MODE_LIVE) else MODE_SHADOW


def _live_packet() -> Tuple[PricingEvaluator, Dict[str, Any]]:
    """An evaluator over the live config packet, and the packet itself (raises if there is none)."""
    packet = pricing_config().get()
    return PricingEvaluator(packet["data"]), packet


def price_flight(flight: Dict[str, Any], pax: Dict[str, int], trip_type: Optional[str], agency_id: Any,
                 evaluator: PricingEvaluator) -> Dict[str, Any]:
    """Prices one flight for an agency. Returns the evaluator's result."""
    return evaluator.evaluate(fare_from_flight(flight, pax), search_from_flight(flight, trip_type, agency_id))


def _try_price(flight: Dict[str, Any], pax: Dict[str, int], request: Any, agency_id: Any,
               evaluator: PricingEvaluator) -> Optional[Dict[str, Any]]:
    """price_flight() for a search result; None (logged) when the flight dict can't be read."""
    try:
        return price_flight(flight, pax, request.trip_type, agency_id, evaluator)
    except Exception as exc:
        logger.warning("pricing: %s %s not priced: %s", flight.get("supplier_code"), flight.get("validatingCarrier"), exc)
        return None


def _search_pax(request: Any) -> Dict[str, int]:
    return pax_counts(request.adults, request.children, request.infants)


# ── Search ───────────────────────────────────────────────────────────────────

def agent_view(result: Dict[str, Any], version: Any) -> Dict[str, Any]:
    """What an agency may see of a priced fare: never our supplier commission or profit."""
    if not result.get("success"):
        return {"bookable": False, "message": result.get("message"), "config_version": version}
    data = result["data"]
    return {
        "gross": data["total_gross"],
        "agent_commission": data["agent_commission"],
        "markup": data["agent_markup"],
        "ait": data["total_ait"],
        "vendor_charge": data["vendor_charge"],
        "net_fare": data["net_fare"],
        "currency": data["currency"],
        "bookable": data["bookable"],
        "config_version": version,
    }


def attach_search_prices(flights: List[Dict[str, Any]], request: Any, agency_id: Any) -> None:
    """Live mode: each flight gets an `agent_pricing` block. Without a config the flights are left as they are."""
    try:
        evaluator, packet = _live_packet()
    except Exception as exc:
        logger.error("pricing: search not priced, no pricing config (%s)", exc)
        return

    pax = _search_pax(request)
    for flight in flights:
        result = _try_price(flight, pax, request, agency_id, evaluator) or NOT_PRICED
        flight["agent_pricing"] = agent_view(result, packet.get("version"))


# Shadow log: label → key in the evaluator's result
_SHADOW_FIELDS = {"gross": "total_gross", "supplier_comm": "supplier_commission", "agent_comm": "agent_commission",
                  "markup": "agent_markup", "ait": "total_ait", "vendor": "vendor_charge", "net": "net_fare",
                  "profit": "ota_profit", "rules": "matched_rule_ids", "bookable": "bookable"}


def _shadow_line(flight: Dict[str, Any], result: Dict[str, Any]) -> str:
    """One flight's outcome on one log line, e.g. 'SABRE-BD EK shown=120000 gross=120000 ...'."""
    head = f"{flight.get('supplier_code')} {flight.get('validatingCarrier')}"
    if not result.get("success"):
        return f"{head} refused: {result.get('message')}"
    data = result["data"]
    amounts = " ".join(f"{label}={data.get(key)}" for label, key in _SHADOW_FIELDS.items())
    return f"{head} shown={flight.get('numericPrice')} {amounts}"


def shadow_price_search(flights: List[Dict[str, Any]], request: Any, agency_id: Any, search_id: str) -> Dict[str, int]:
    """Shadow mode: prices every search result and logs the outcome. Never raises."""
    counts = {"priced": 0, "refused": 0, "blocked": 0, "errors": 0}
    started = time.monotonic()
    try:
        evaluator, packet = _live_packet()
    except Exception as exc:
        logger.warning("pricing shadow %s: no pricing config (%s)", search_id, exc)
        return counts

    pax = _search_pax(request)
    for flight in flights:
        result = _try_price(flight, pax, request, agency_id, evaluator)
        if result is None:
            counts["errors"] += 1
            continue
        if not result.get("success"):
            counts["refused"] += 1
        elif not result["data"]["bookable"]:
            counts["blocked"] += 1
        else:
            counts["priced"] += 1
        logger.debug("pricing shadow %s: %s", search_id, _shadow_line(flight, result))

    logger.info("pricing shadow %s: config v%s, %d flights, %s, %d ms", search_id, packet.get("version"), len(flights),
                ", ".join(f"{k}={v}" for k, v in counts.items()), int((time.monotonic() - started) * 1000))
    return counts


# ── Booking and re-price ─────────────────────────────────────────────────────

class PricedFare(NamedTuple):
    result: Dict[str, Any]     # the evaluator's result
    packet: Dict[str, Any]     # the config packet it was priced with
    inputs: Dict[str, Any]     # {"fare": ..., "search": ...} as given to the evaluator


def _price_fare(segments: List[Dict[str, Any]], booked: Dict[str, Any], pax: Dict[str, int], hints: Dict[str, Any],
                supplier_id: Any, agency_id: Any) -> PricedFare:
    """
    Prices a supplier's fare for the agency. `booked`: total, base, tax, tax_breakdown, currency.
    `hints`: what the client knows of the fare (trip_type, fareBreakdown, validatingCarrier, fareType).
    Raises PricingRefused when there is no pricing config.
    """
    try:
        evaluator, packet = _live_packet()
    except Exception as exc:
        raise PricingRefused("Fares can't be priced right now (no pricing configuration). Please try again shortly.") from exc

    flight = booking_flight(segments, booked, hints, supplier_id)
    trip_type = hints.get("trip_type") or hints.get("tripType") or infer_trip_type(segments)
    fare = fare_from_flight(flight, pax)
    search = search_from_flight(flight, trip_type, agency_id)
    return PricedFare(evaluator.evaluate(fare, search), packet, {"fare": fare, "search": search})


def price_booking(request: Any, booked: Dict[str, Any], supplier_id: Any, agency_id: Any) -> Dict[str, Any]:
    """The pricing to keep on a booking; raises PricingRefused when the fare can't be sold."""
    hints = dict(request.price_info or {})
    hints["validatingCarrier"] = request.validating_carrier or hints.get("validatingCarrier")
    priced = _price_fare(request.flight_segments, booked, booking_pax(request.passengers), hints, supplier_id, agency_id)
    if not priced.result.get("success"):
        raise PricingRefused(priced.result.get("message") or NOT_PRICED["message"])

    data = priced.result["data"]
    if not data["bookable"]:
        raise PricingRefused("This fare can't be booked: the agent commission is higher than what the supplier pays us.")

    return {
        "config_version": priced.packet.get("version"),
        "policies": (priced.packet.get("data") or {}).get("policies") or {},
        "currency": data["currency"],
        "amounts": {key: data[key] for key in AMOUNT_KEYS},
        "matched_rules": data["matched_rules"],
        "margin_alert": data["margin_alert"],
        "trace": data["trace"],
        "inputs": priced.inputs,
    }


def price_quote(segments: List[Dict[str, Any]], quoted: Dict[str, Any], pax: Dict[str, int], supplier_id: Any,
                agency_id: Any) -> Dict[str, Any]:
    """Re-price (live mode): the agency's view of the supplier's fresh fare. Never raises."""
    try:
        priced = _price_fare(segments, quoted, pax, {}, supplier_id, agency_id)
        return agent_view(priced.result, priced.packet.get("version"))
    except Exception as exc:
        logger.warning("pricing: re-price not priced: %s", exc)
        return agent_view(NOT_PRICED, None)


def _q2(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def booking_record(priced: Dict[str, Any], charged: str, rate_to_bdt: Decimal) -> Dict[str, Any]:
    """The pricing kept on the booking snapshot (metadata.pricing): amounts also in BDT, and how it is charged."""
    return {
        **priced,
        "charged": charged,
        "rate_to_bdt": str(rate_to_bdt),
        "amounts_bdt": {key: str(_q2(Decimal(str(value)) * rate_to_bdt)) for key, value in priced["amounts"].items()},
    }


# ── Issue ────────────────────────────────────────────────────────────────────

def charged_net(record: Optional[Dict[str, Any]]) -> bool:
    return bool(record) and record.get("charged") == CHARGED_NET


def agent_charge_bdt(record: Dict[str, Any], live_gross_bdt: Decimal) -> Decimal:
    """
    What the agency pays at issue for a net-charged booking. Commission, markup and AIT are locked at
    booking; a fare change at the airline since then is passed through as it is.
    """
    booked = record["amounts_bdt"]
    fare_change = Decimal(str(live_gross_bdt)) - Decimal(booked["total_gross"])
    return _q2(Decimal(booked["net_fare"]) + fare_change)
