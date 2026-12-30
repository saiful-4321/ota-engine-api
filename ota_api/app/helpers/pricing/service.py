"""
The one place the engine prices a fare. Search, booking and issue call this; none of them do
commission or markup maths themselves, so a pricing change is made here (and in the evaluator) only.

PRICING_MODE (config.py):
  live    (default) search results show the agency's net fare; bookings hold and charge the net fare,
          and the issue posts commission, markup and AIT to the books (finance/booking.py)
  off     emergency switch: nothing is priced, agencies see and pay the supplier fare (gross)

A booking records how it was charged ("gross" or "net"), so switching the mode never changes how an
existing booking is issued.
"""
import logging
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import config

from app.helpers.pricing.config_store import pricing_config
from app.helpers.pricing.evaluator import PricingEvaluator
from app.helpers.pricing.flight_fare import (
    booking_flight, booking_pax, fare_from_flight, pax_counts, search_from_flight, trip_type_of,
)

logger = logging.getLogger("pricing")

MODE_OFF, MODE_LIVE = "off", "live"
CHARGED_GROSS, CHARGED_NET = "gross", "net"

# The parts of a priced fare kept on a booking (in the fare currency and in BDT)
AMOUNT_KEYS = ("total_gross", "supplier_commission", "supplier_net", "agent_commission", "agent_markup",
               "total_ait", "vendor_charge", "net_fare", "ota_profit")


NOT_PRICED = {"success": False, "message": "This fare could not be priced."}


class PricingRefused(ValueError):
    """The fare can't be sold as priced (no pricing config, a missing FX rate, or the margin guard)."""


def pricing_mode() -> str:
    """Live unless pricing is switched off."""
    return MODE_OFF if config.PRICING_MODE == MODE_OFF else MODE_LIVE


def _live_packet(fresh: bool = False) -> Tuple[PricingEvaluator, Dict[str, Any]]:
    """
    An evaluator over the live config packet, and the packet itself (raises if there is none).
    `fresh`: ask for the newest packet now (booking and issue), not the copy a search may reuse for a moment.
    """
    packet = pricing_config().get(fresh=fresh)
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

COMMISSION_PARTS = {"base": "base_commission", "additional": "additional_commission",
                    "tax": "tax_commission", "segment": "segment_commission"}


def agent_view(result: Dict[str, Any], version: Any, full: bool = False) -> Dict[str, Any]:
    """
    A priced fare as shown to its viewer. Everyone gets the same net fare and the agency's breakdown:
    the fare per passenger type, the commission by part, markup, AIT (and how it was worked out) and
    vendor charge. Only a `full` view (staff with the full-breakdown permission) adds `earnings`:
    what the supplier pays us, the rules that matched and our profit.
    """
    if not result.get("success"):
        return {"bookable": False, "message": result.get("message"), "config_version": version}
    data = result["data"]
    refusal = why_not_sellable(data)
    passengers = _passenger_lines(data)
    view = {
        "base": round(sum(p["base"] * p["count"] for p in passengers), 2),
        "taxes": round(sum(p["tax"] * p["count"] for p in passengers), 2),
        "gross": data["total_gross"],
        "agent_commission": data["agent_commission"],
        "commission_parts": {part: round(sum(p["commission"][part] * p["count"] for p in passengers), 2)
                             for part in COMMISSION_PARTS},
        "markup": data["agent_markup"],
        "ait": data["total_ait"],
        "vendor_charge": data["vendor_charge"],
        "net_fare": data["net_fare"],
        "passengers": passengers,
        "ait_detail": data.get("ait_detail"),
        "currency": data["currency"],
        "bookable": refusal is None,
        "config_version": version,
    }
    if refusal:
        view["message"] = refusal
    if full:
        view["earnings"] = _earnings(data)
    return view


def _earnings(data: Dict[str, Any]) -> Dict[str, Any]:
    """Staff only: what the supplier pays us (by part and per passenger), the matched rules and our profit."""
    supplier = _commission_by_pax(data, "supplier")
    counts = {pax_type: fare["count"] for pax_type, fare in data["pax_totals"].items() if fare["count"] > 0}
    return {
        "supplier_commission": data["supplier_commission"],
        "supplier_commission_parts": {part: round(sum(supplier.get(t, {}).get(part, 0) * n for t, n in counts.items()), 2)
                                      for part in COMMISSION_PARTS},
        "supplier_commission_per_pax": {t: supplier.get(t, {part: 0 for part in COMMISSION_PARTS}) for t in counts},
        "supplier_net": data["supplier_net"],
        "ota_profit": data["ota_profit"],
        "margin_alert": data["margin_alert"],
        "margin_guard": data["margin_guard"],
        "rules": [{"name": r.get("name"), "rule_type": r.get("rule_type")} for r in data["matched_rules"]],
    }


def _commission_by_pax(data: Dict[str, Any], layer_name: str) -> Dict[str, Dict[str, Any]]:
    """One passenger's commission by part, per passenger type, from a matched rule's trace layer."""
    layer = next((layer for layer in data["trace"]
                  if layer.get("layer") == layer_name and layer.get("status") == "matched"), {})
    return {line["pax_type"]: {**{part: line.get(key, 0) for part, key in COMMISSION_PARTS.items()},
                               "markup": line.get("markup", 0)}
            for line in layer.get("pax_details") or []}


def ticket_commission_rates(record: Optional[Dict[str, Any]]) -> Dict[str, float]:
    """
    The commission percent to claim on the airline ticket, per passenger type: the base commission the
    booking recorded from the supplier. The ticket then claims what the books take, and no more.
    Additional, tax and segment commission are not a percent of the base fare, so they are not claimed here.
    Empty (claim nothing) for a booking charged the airline fare or priced without a supplier rule.
    """
    if not charged_net(record):
        return {}
    fares = (record.get("inputs") or {}).get("fare") or {}
    rates = {}
    for pax_type, parts in _commission_by_pax({"trace": record.get("trace") or []}, "supplier").items():
        fare = fares.get(pax_type) or {}
        if not fare.get("count"):
            continue
        base_fare = Decimal(str(fare.get("base_fare") or 0))
        rates[pax_type] = float(_q2(Decimal(str(parts["base"] or 0)) / base_fare * 100)) if base_fare > 0 else 0.0
    return rates


def _passenger_lines(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Per passenger type, one passenger's fare and the agency's commission (by part) and markup."""
    earned = _commission_by_pax(data, "agent_commission")

    lines = []
    for pax_type, fare in data["pax_totals"].items():
        if fare["count"] <= 0:
            continue
        mine = earned.get(pax_type, {})
        lines.append({
            "type": pax_type,
            "count": fare["count"],
            "base": fare["base_fare"],
            "tax": fare["tax_fare"],
            "gross": fare["gross_fare"],
            "commission": {part: mine.get(part, 0) for part in COMMISSION_PARTS},
            "markup": mine.get("markup", 0),
        })
    return lines


def attach_search_prices(flights: List[Dict[str, Any]], request: Any, agency_id: Any, full: bool = False) -> None:
    """
    Each flight gets an `agent_pricing` block (`full`: with our earnings, for permitted staff).
    Without a config the flights are left as they are.
    """
    try:
        evaluator, packet = _live_packet()
    except Exception as exc:
        logger.error("pricing: search not priced, no pricing config (%s)", exc)
        return

    pax = _search_pax(request)
    for flight in flights:
        result = _try_price(flight, pax, request, agency_id, evaluator) or NOT_PRICED
        flight["agent_pricing"] = agent_view(result, packet.get("version"), full)


# ── Booking and re-price ─────────────────────────────────────────────────────

def why_not_sellable(data: Dict[str, Any]) -> Optional[str]:
    """Why a priced fare can't be sold, or None when it can."""
    if any(p["base_fare"] < 0 or p["gross_fare"] < 0 for p in data["pax_totals"].values()):
        return "This fare can't be booked: the supplier sent a fare below zero."
    if not data["bookable"]:
        return "This fare can't be booked: the agent commission is higher than what the supplier pays us."
    if data["ota_profit"] < 0 and data["margin_guard"] == "block":
        return "This fare can't be booked: it would be sold below cost (a markup below zero)."
    return None


class PricedFare(NamedTuple):
    result: Dict[str, Any]     # the evaluator's result
    packet: Dict[str, Any]     # the config packet it was priced with
    inputs: Dict[str, Any]     # {"fare": ..., "search": ...} as given to the evaluator


def _price_fare(segments: List[Dict[str, Any]], booked: Dict[str, Any], pax: Dict[str, int], hints: Dict[str, Any],
                supplier_id: Any, agency_id: Any) -> PricedFare:
    """
    Prices a supplier's fare for the agency. `booked`: total, base, tax, tax_breakdown, currency.
    `hints`: what the client knows of the fare from the search (trip_type, fareBreakdown, adultTaxes, validatingCarrier,
    fareType).
    Raises PricingRefused when there is no pricing config.
    """
    try:
        evaluator, packet = _live_packet(fresh=True)
    except Exception as exc:
        raise PricingRefused("Fares can't be priced right now (no pricing configuration). Please try again shortly.") from exc

    flight = booking_flight(segments, booked, hints, supplier_id)
    trip_type = trip_type_of(segments, hints.get("trip_type") or hints.get("tripType"))
    fare = fare_from_flight(flight, pax)
    search = search_from_flight(flight, trip_type, agency_id)
    return PricedFare(evaluator.evaluate(fare, search), packet, {"fare": fare, "search": search})


def price_booking(request: Any, booked: Dict[str, Any], supplier_id: Any, agency_id: Any) -> Dict[str, Any]:
    """The pricing to keep on a booking; raises PricingRefused when the fare can't be sold."""
    hints = dict(request.price_info or {})
    if "validatingCarrier" not in hints:       # when sent, it is as the search had it: empty when the supplier didn't say
        hints["validatingCarrier"] = request.validating_carrier
    priced = _price_fare(request.flight_segments, booked, booking_pax(request.passengers), hints, supplier_id, agency_id)
    if not priced.result.get("success"):
        raise PricingRefused(priced.result.get("message") or NOT_PRICED["message"])

    data = priced.result["data"]
    refusal = why_not_sellable(data)
    if refusal:
        raise PricingRefused(refusal)

    return {
        "config_version": priced.packet.get("version"),
        "policies": (priced.packet.get("data") or {}).get("policies") or {},
        "currency": data["currency"],
        "amounts": {key: data[key] for key in AMOUNT_KEYS},
        "matched_rules": data["matched_rules"],
        "reissue_commission_rate": str(reissue_commission_rate(data)),
        "breakdown": agent_view(priced.result, priced.packet.get("version"), full=True),   # earnings: staff only
        "margin_alert": data["margin_alert"],
        "trace": data["trace"],
        "inputs": priced.inputs,
    }


def reissue_commission_rate(data: Dict[str, Any]) -> Decimal:
    """
    The agent commission per unit of base fare, kept on the booking so a reissue's extra fare earns the
    same rate. Zero unless the agent rule that gave the commission says it applies on reissue.
    """
    agent_rule = next((r for r in data["matched_rules"] if r.get("rule_type") != "supplier"), None)
    if not agent_rule or not agent_rule.get("commission_on_reissue"):
        return Decimal("0")
    base = sum(Decimal(str(p["base_fare"])) * p["count"] for p in data["pax_totals"].values())
    if base <= 0:
        return Decimal("0")
    return (Decimal(str(data["agent_commission"])) / base).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def price_quote(segments: List[Dict[str, Any]], quoted: Dict[str, Any], pax: Dict[str, int], supplier_id: Any,
                agency_id: Any, full: bool = False, hints: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Re-price: the priced view of the supplier's fresh fare (`full` for permitted staff). Never raises. `hints`: as in
    _price_fare; without them a rule on the trip type, plating airline or fare type can't match as it did in the search.
    """
    try:
        priced = _price_fare(segments, quoted, pax, hints or {}, supplier_id, agency_id)
        return agent_view(priced.result, priced.packet.get("version"), full)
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
