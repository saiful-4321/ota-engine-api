from typing import Any, Dict, List

from app.utils.flight import baggage, fare_rules, sabre, seat_maps, travelport, verteil
# from app.utils.flight import amadeus   # ← future

# Every formatter is dispatched on the supplier's `integration_provider` ('sabre', 'travelport', 'verteil'),
# never on the supplier code — codes are free text set by admins (e.g. 'SKY-DAC-01').


def _provider(supplier: str) -> str:
    return str(supplier or "").strip().lower()


# ---------------------------------------------------------------------------
# Shared: error envelope (supplier-independent)
# ---------------------------------------------------------------------------
def format_error_response(error: Exception) -> Dict[str, Any]:
    return sabre.format_error_response(error)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def format_search_response(supplier: str, response: Dict[str, Any]) -> Dict[str, Any]:
    key = _provider(supplier)
    if key == "sabre":
        return sabre.format_bfm_response(response)
    if key == "travelport":
        return travelport.format_catalog_search_response(response)
    if key == "verteil":
        return verteil.format_search_response(response)
    return response


def build_search_filters(flights: List[Dict[str, Any]]) -> Dict[str, Any]:
    return sabre.build_filters(flights)


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------
def format_pricing_response(supplier: str, response: Dict[str, Any]) -> Dict[str, Any]:
    key = _provider(supplier)
    if key == "sabre":
        return sabre.format_pricing_response(response)
    if key == "travelport":
        return travelport.format_pricing_response(response)
    if key == "verteil":
        return verteil.format_pricing_response(response)
    return response


# ---------------------------------------------------------------------------
# PNR / AtBooking
# ---------------------------------------------------------------------------
def format_pnr_response(supplier: str, response: Dict[str, Any]) -> Dict[str, Any]:
    key = _provider(supplier)
    if key == "sabre":
        return sabre.format_pnr_response(response)
    if key == "travelport":
        return travelport.format_pnr_response(response)
    if key == "verteil":
        return verteil.format_pnr_response(response)
    return response


def format_pnr_details_response(supplier: str, response: Dict[str, Any]) -> Dict[str, Any]:
    key = _provider(supplier)
    if key == "sabre":
        return sabre.format_pnr_details_response(response)
    if key == "travelport":
        return travelport.format_pnr_response(response)
    if key == "verteil":
        return verteil.format_pnr_response(response)
    return response


def format_cancel_response(supplier: str, response: Dict[str, Any]) -> Dict[str, Any]:
    key = _provider(supplier)
    if key == "sabre":
        return sabre.format_cancel_response(response)
    if key in ("travelport", "verteil"):
        return travelport.format_cancel_response(response)
    return response


# ---------------------------------------------------------------------------
# Ticketing
# ---------------------------------------------------------------------------
def format_ticketing_response(supplier: str, response: Dict[str, Any]) -> Dict[str, Any]:
    key = _provider(supplier)
    if key == "sabre":
        return sabre.format_ticketing_response(response)
    if key in ("travelport", "verteil"):
        return travelport.format_ticketing_response(response)
    return response


def format_refund_response(quote: Dict[str, Any], response: Dict[str, Any] = None) -> Dict[str, Any]:
    """Provider-independent: services already return normalized refund quotes."""
    body = {
        "refundable": quote.get("refundable"),
        "refund_amount": quote.get("amount"),
        "penalty": quote.get("penalty"),
        # Fare and taxes paid, kept and coming back; None when the supplier gives one total only
        "breakdown": quote.get("breakdown"),
        "currency": quote.get("currency"),
        "tickets": quote.get("tickets"),
        "reason": quote.get("reason"),
    }
    if response is None:
        return {"status": "success", "message": "Refund quote", "refund": body}
    return {"status": "success", "message": "Refund submitted", "refund": {**body, "supplier_status": response.get("refund_status")}}


def format_exchange_response(quote: Dict[str, Any], response: Dict[str, Any] = None, quote_id: str = None) -> Dict[str, Any]:
    amount = quote.get("amount")
    body = {
        # Never negative: value given back by a downgrade is reported as `residual`, not as a credit here
        "amount_due": max(float(amount), 0.0) if isinstance(amount, (int, float)) else amount,
        "currency": quote.get("currency"),
        # {amount, currency, refundable, refundable_source} when the exchange gives value back, else None
        "residual": quote.get("residual"),
        "breakdown": quote.get("breakdown"),
    }
    if response is None:
        return {"status": "success", "message": "Exchange quote", "exchange": {**body, "quote_id": quote_id}}
    tickets = [t.get("TicketNumber") for t in response.get("TicketDetails", []) if isinstance(t, dict)]
    return {"status": "success", "message": "Ticket exchanged", "exchange": {**body, "new_ticket_numbers": tickets}}


# ---------------------------------------------------------------------------
# Ancillaries: seat map, baggage, fare rules (one shape for every supplier)
# ---------------------------------------------------------------------------
def format_seat_map_response(supplier: str, response: Dict[str, Any]) -> Dict[str, Any]:
    key = _provider(supplier)
    if key == "sabre":
        return {"status": "success", **seat_maps.from_sabre(response)}
    if key == "travelport":
        return {"status": "success", **seat_maps.from_travelport(response)}
    return response


def format_baggage_response(supplier: str, response: Dict[str, Any]) -> Dict[str, Any]:
    key = _provider(supplier)
    if key == "sabre":
        return {"status": "success", **baggage.from_sabre(response)}
    if key == "travelport":
        return {"status": "success", **baggage.from_travelport(response)}
    if key == "verteil":
        return {"status": "success", **verteil.format_baggage_response(response)}
    return response


def format_fare_rules_response(supplier: str, response: Dict[str, Any]) -> Dict[str, Any]:
    """
    Sabre: `response` is the getBooking body.
    Travelport: `response` is {"structured": FareRuleListResponse, "text": FareRuleListResponse | None}.
    Verteil: `response` is the order.
    """
    key = _provider(supplier)
    if key == "sabre":
        return {"status": "success", **fare_rules.from_sabre_booking(response)}
    if key == "travelport":
        return {"status": "success", **fare_rules.from_travelport(response["structured"], response.get("text"))}
    if key == "verteil":
        return {"status": "success", **verteil.format_fare_rules_response(response)}
    return response
