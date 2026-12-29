"""Verteil (NDC) reissue: what is asked for other flights, and what the airline's answers say."""

import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from app.utils.flight import exchange_segments
from app.utils.flight.verteil import _in_order, _tax, flight_of, money

LONGEST_CONNECTION = datetime.timedelta(hours=24)


def wanted_flight(chosen: Dict[str, Any], segment: Dict[str, Any]) -> Dict[str, Any]:
    """The flight the agent chose, in the fields used here. `segment` is `chosen` as our parser reads it."""
    named = next((chosen[key] for key in ("booking_class", "bookingClass", "booking_code", "bookingCode") if chosen.get(key)), None)
    return {
        "carrier": str(segment["marketing_airline"] or "").upper(), "number": str(segment["flight_number_int"] or ""),
        "origin": segment["origin"], "destination": segment["destination"],
        "booking_class": named.upper() if isinstance(named, str) and len(named) == 1 else None,
        "departure_date": segment["departure_date"], "departure_time": str(segment.get("departure_time") or "")[:5],
        "arrival_date": segment.get("arrival_date") or segment["departure_date"], "arrival_time": str(segment.get("arrival_time") or "")[:5],
    }


def kept_flights(booked: List[Dict[str, Any]], replaced: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """
    The booked flights that stay. The airline prices the whole new trip, so they are asked for again with the new ones.
    No `replaced` list means every flight is replaced.
    """
    if not replaced:
        return []
    known = [{"origin": f["origin"], "destination": f["destination"], "departure_date": f["departure_date"],
              "carrier": f["carrier"], "flight_number": f["number"]} for f in booked]
    missing = exchange_segments.unmatched(replaced, known)
    if missing:
        raise ValueError(f"The airline does not show {', '.join(exchange_segments.describe(m) for m in missing)} on this booking.")
    return [flight for flight, same in zip(booked, known) if not exchange_segments.any_match(replaced, **same)]


def reshop_request(flights: List[Dict[str, Any]], most_offers: int) -> Dict[str, Any]:
    journeys: List[List[Dict[str, Any]]] = []
    for flight in _in_order(flights):
        if journeys and _continues(journeys[-1], flight):
            journeys[-1].append(flight)
        else:
            journeys.append([flight])
    asked = [{"depDate": j[0]["departure_date"], "originStationCode": j[0]["origin"], "destStationCode": j[-1]["destination"]}
             for j in journeys]
    return {"reshopOrderChoice": {"serviceOrder": {"addOfferItem": {
        "flightRequest": {"originDestinationsCriteria": {"originDestCriteria": asked}},
        "offerCriteria": {"fareCriteria": [{"fareTypeCodes": ["PUBL", "PVT"]}]},
        "responseControls": {"resultsLimit": most_offers}}}}}


def _continues(journey: List[Dict[str, Any]], flight: Dict[str, Any]) -> bool:
    """A connection: from where the last flight landed, within a day, and not back to a place already passed."""
    last = journey[-1]
    if last["destination"] != flight["origin"] or flight["destination"] in {f["origin"] for f in journey}:
        return False
    try:
        landed, leaves = (datetime.datetime.fromisoformat(f"{f[kind + '_date']}T{f[kind + '_time'] or '00:00'}")
                          for f, kind in ((last, "arrival"), (flight, "departure")))
    except ValueError:
        return False
    return leaves - landed < LONGEST_CONNECTION


def matching_offer(answer: Dict[str, Any], flights: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The cheapest offer with exactly these flights, in the booking class chosen for each. None when there is none."""
    wanted = {_same(f): f.get("booking_class") for f in flights}
    fitting = []
    for offer in (answer.get("reshopOffers") or {}).values():
        classes = _classes(offer, answer.get("dataMap") or {})
        due = _due(offer)
        if due and classes.keys() == wanted.keys() and all(not c or c == classes[f] for f, c in wanted.items()):
            fitting.append((due[0], offer))
    return min(fitting, key=lambda found: found[0])[1] if fitting else None


def _same(flight: Dict[str, Any]) -> Tuple[str, str, str]:
    return flight["carrier"], str(flight["number"]).lstrip("0"), flight["departure_date"]


def _differences(offer: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [(item.get("reshopPrice") or {}).get("differential") or {} for item in offer.get("addOfferItems") or []]


def _classes(offer: Dict[str, Any], data: Dict[str, Any]) -> Dict[Tuple[str, str, str], Optional[str]]:
    """Every flight of the offer with its booking class."""
    found = {}
    for difference in _differences(offer):
        for details in (difference.get("diff") or {}).get("fareDetails") or []:
            for component in details.get("fareComponents") or []:
                for ref in component.get("paxSegmentRefIds") or []:
                    flight = flight_of(ref, data)
                    if flight:
                        found[_same(flight)] = component.get("rbd")
    return found


def _owed(amount: Optional[Dict[str, Any]]) -> Optional[Decimal]:
    """In a reissue Verteil writes zero as {"currencyCode": "INR"}, without any figure."""
    return (money(amount) or Decimal(0)) if (amount or {}).get("currencyCode") else None


def _due(offer: Dict[str, Any]) -> Optional[Tuple[Decimal, Decimal, str]]:
    """(to collect, given back, currency) over every item, or None when an item has no clear price."""
    collect, back, currencies = Decimal(0), Decimal(0), set()
    for difference in _differences(offer):
        price = (difference.get("diff") or {}).get("price") or {}
        due = price.get("dueToAirlineAmount")
        if _owed(due) is None or _owed(due) < 0:
            return None
        collect, back = collect + _owed(due), back + (_owed(price.get("dueByAirlineAmount")) or 0)
        currencies.add(due.get("currencyCode"))
    return (collect, back, currencies.pop()) if len(currencies) == 1 else None


def chosen_items(offer: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The offer's items as Verteil wants them back."""
    return [{"offerItemRefId": item.get("offerItemId"), "paxRefIds": list(dict.fromkeys(
        ref for details in (((item.get("reshopPrice") or {}).get("differential") or {}).get("diff") or {}).get("fareDetails") or []
        for ref in details.get("paxRefIds") or []))} for item in offer.get("addOfferItems") or []]


def requote_request(offer: Dict[str, Any], answer: Dict[str, Any], people: Dict[str, Any]) -> Dict[str, Any]:
    refs, known = offer.get("augRefIds") or [], answer.get("augmentations") or {}
    return {"selected_offers": [{"ownerCode": offer.get("ownerCode"), "offerRefId": offer.get("offerId"),
                                 "selectedOfferItems": chosen_items(offer), "augRefIds": refs}],
            "passengers": people, "augmentations": {ref: known[ref] for ref in refs if ref in known}}


def reissue_price(answer: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The airline's price for the reissue, or None when it is not clear."""
    offer = next(iter((answer.get("reshopOffers") or {}).values()), {})
    due = _due(offer)
    if not offer.get("offerId") or not due:
        return None
    collect, back, currency = due
    return {"offer": offer, "amount": float(collect), "currency": currency, "breakdown": _breakdown(offer, collect - back),
            "due": as_amount(collect, currency),
            # Verteil does not say whether the airline really pays it out: accounts confirm it first
            "residual": {"amount": float(back), "currency": currency, "refundable": True, "refundable_source": "assumed"} if back > 0 else None}


def _breakdown(offer: Dict[str, Any], due: Decimal) -> Dict[str, float]:
    """Fare, tax and change fee in the price. Empty when the old and new fare are not given, or do not fit the amount."""
    fare, tax = Decimal(0), Decimal(0)
    for difference in _differences(offer):
        for side, sign in (("new", 1), ("old", -1)):
            price = (difference.get(side) or {}).get("price") or {}
            total = _owed(price.get("totalAmount"))
            if total is None:
                return {}
            part = _tax(price, total)
            fare, tax = fare + sign * (total - part), tax + sign * part
    fee = due - fare - tax
    return {} if fee < 0 else {"fare_difference": float(fare), "tax_difference": float(tax), "change_fee": float(fee)}


def as_amount(amount: Decimal, currency: str) -> Dict[str, Any]:
    """Decimal('102423.5') → {"currencyCode": "INR", "units": "102423", "nanos": 500000000}"""
    whole = int(amount)
    nanos = int((amount - whole) * 1_000_000_000)
    return {"currencyCode": currency, "units": str(whole), **({"nanos": nanos} if nanos else {})}
