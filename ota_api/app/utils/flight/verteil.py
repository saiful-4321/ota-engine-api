"""
app/utils/flight/verteil.py

Reads Verteil (VDC v4) answers. Offers and orders point into one `dataMap`: a price names its flights
(paxSegments), and each flight names its marketing flight, operating flight, journey, fare brand and bags.

Checked with the answers of Verteil's staging system (December 2026); samples are in tests/flight/data.
"""

import datetime
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from app.utils.flight.airlines import airline_logo, airline_name
from app.utils.flight.fare_rules import penalty_record
from app.utils.flight.sabre import _build_filters

_STAGES = {"PRIOR_TO_DEP": "before_departure", "AFTER_DEP": "after_departure", "NO_SHOW": "no_show"}
_CLOSED_COUPONS = ("VOID", "REFUND", "EXCHANGE")
_CABINS = {"Y": "Economy", "W": "Premium Economy", "C": "Business", "F": "First"}
_NANOS = Decimal("1000000000")


# ── Money ────────────────────────────────────────────────────────────────────

def money(amount: Any) -> Optional[Decimal]:
    """{"units": "102423", "nanos": 500000000} → 102423.5. None when no amount was sent."""
    if not isinstance(amount, dict) or (amount.get("units") is None and amount.get("nanos") is None):
        return None
    try:
        return Decimal(str(amount.get("units") or 0)) + Decimal(str(amount.get("nanos") or 0)) / _NANOS
    except InvalidOperation:
        return None


def total_amount(priced: Dict[str, Any]) -> Dict[str, Any]:
    """The total of an offer or order as Verteil sent it: it must go back unchanged when we pay."""
    return (priced.get("totalPrice") or {}).get("totalAmount") or {}


def _taxes(price: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [tax for summary in price.get("taxSummaries") or [] for tax in summary.get("breakdown") or []]


def _tax_codes(price: Dict[str, Any]) -> Dict[str, float]:
    codes: Dict[str, Decimal] = {}
    for part in _taxes(price):
        code = part.get("taxCode") or "TAX"
        codes[code] = codes.get(code, Decimal(0)) + (money(part.get("amount")) or 0)
    return {code: float(amount) for code, amount in codes.items()}


def _items(priced: Dict[str, Any]) -> List[Dict[str, Any]]:
    return priced.get("offerItems") or priced.get("orderItems") or []


def _tax(price: Dict[str, Any], total: Decimal) -> Decimal:
    """
    The tax in a price. Verteil's baseAmount is before a discount (base + tax - discount = total), so the fare is
    always the total less the tax. 0 when the tax is missing or does not fit.
    """
    tax = sum((money(summary.get("totalTaxAmount")) or Decimal(0) for summary in price.get("taxSummaries") or []), Decimal(0))
    return tax if 0 <= tax <= total else Decimal(0)


def fare_totals(priced: Dict[str, Any]) -> Dict[str, Any]:
    """Total, base (after discount) and tax of an offer or order."""
    total, tax = money(total_amount(priced)), Decimal(0)
    if total is None:
        return {"total": 0.0, "base": 0.0, "tax": 0.0, "currency": None, "taxes": []}
    taxes: Dict[str, Decimal] = {}
    for item in _items(priced):
        price = item.get("price") or {}
        tax += _tax(price, total)
        for part in _taxes(price):
            code = part.get("taxCode") or "TAX"
            taxes[code] = taxes.get(code, Decimal(0)) + (money(part.get("amount")) or 0)
    tax = tax if tax <= total else Decimal(0)
    breakdown = [{"code": code, "amount": float(amount)} for code, amount in taxes.items()]
    return {"total": float(total), "base": float(total - tax), "tax": float(tax), "currency": total_amount(priced).get("currencyCode"),
            "taxes": breakdown if sum(taxes.values()) == tax else []}


def passenger_rows(priced: Dict[str, Any], people: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    One row per passenger type: count and one passenger's base, tax and tax codes. [] when the rows do not add up to the total:
    a refund of one passenger is shared out by these, so a fare that is not understood is not used.
    """
    rows: Dict[str, Dict[str, Any]] = {}
    for details in _fare_details(priced):
        price, refs = details.get("price") or {}, details.get("paxRefIds") or []
        total = money(price.get("totalAmount"))
        kind = (people.get(refs[0]) or {}).get("ptc") if refs else None
        if total is None or not kind or kind in rows:
            return []
        rows[kind] = {"type": kind, "count": len(refs), "base": float(total - _tax(price, total)), "tax": float(_tax(price, total)),
                      "taxes": _tax_codes(price), "total": float(total),
                      "currency": total_amount(priced).get("currencyCode")}
    total = money(total_amount(priced)) or Decimal(0)
    return list(rows.values()) if abs(sum(r["count"] * Decimal(str(r["total"])) for r in rows.values()) - total) <= 1 else []


# ── Flights ──────────────────────────────────────────────────────────────────

def _date_time(point: Dict[str, Any]) -> Tuple[str, str]:
    date, _, time = str(point.get("schedDateTime") or "").partition("T")
    return date, time[:5]


def minutes(duration: Optional[str]) -> Optional[int]:
    """'PT7H15M' → 435, 'P1DT2H' → 1560."""
    days, _, time = str(duration or "").upper().lstrip("P").partition("T")
    total, number = int(days.rstrip("D") or 0) * 1440 if days.rstrip("D").isdigit() else 0, ""
    for char in time:
        if char.isdigit():
            number += char
        elif number:
            total, number = total + int(number) * {"H": 60, "M": 1}.get(char, 0), ""
    return total or None


def _as_text(total: Optional[int]) -> str:
    if not total:
        return "N/A"
    hours, rest = divmod(total, 60)
    return f"{hours}h {rest:02d}m" if hours else f"{rest}m"


def flight_of(segment_id: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One flight in plain fields, or None when the answer does not describe it."""
    marketing_id = (data.get("paxSegments") or {}).get(segment_id, {}).get("datedMarketingSegmentRefId")
    marketing = (data.get("datedMarketingSegments") or {}).get(marketing_id)
    if not marketing:
        return None
    operating = (data.get("datedOperatingSegments") or {}).get(marketing.get("datedOperatingSegmentRefId")) or {}
    legs = [(data.get("datedOperatingLegs") or {}).get(ref) or {} for ref in operating.get("datedOperatingLegRefIds") or []]
    departure, arrival = marketing.get("dep") or {}, marketing.get("arrival") or {}
    (dep_date, dep_time), (arr_date, arr_time) = _date_time(departure), _date_time(arrival)
    return {
        "id": segment_id, "carrier": marketing.get("carrierCode"), "number": str(marketing.get("flightNumber") or ""),
        "operating_carrier": operating.get("carrierCode") or marketing.get("carrierCode"),
        "origin": departure.get("stationCode"), "destination": arrival.get("stationCode"),
        "departure_date": dep_date, "departure_time": dep_time, "arrival_date": arr_date, "arrival_time": arr_time,
        "departure_terminal": departure.get("terminalName") or "", "arrival_terminal": arrival.get("terminalName") or "",
        "minutes": minutes(operating.get("duration")), "aircraft": next((leg["aircraftType"] for leg in legs if leg.get("aircraftType")), ""),
    }


def _in_order(flights: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(flights, key=lambda f: (f["departure_date"], f["departure_time"]))


def _fare_details(priced: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [details for item in _items(priced) for details in item.get("fareDetails") or []]


def _components(priced: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [component for details in _fare_details(priced) for component in details.get("fareComponents") or []]


def _segment_ids(priced: Dict[str, Any]) -> List[str]:
    return list(dict.fromkeys(ref for component in _components(priced) for ref in component.get("paxSegmentRefIds") or []))


def _journeys(segment_ids: List[str], data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The offer's flights by journey, first one first. [] when the journeys do not add up to the offer's flights."""
    left, found = set(segment_ids), []
    known = (data.get("paxJourneys") or {}).values()
    for journey in sorted(known, key=lambda j: -len(j.get("paxSegmentRefIds") or [])):
        refs = journey.get("paxSegmentRefIds") or []
        flights = [flight_of(ref, data) for ref in refs]
        if refs and left.issuperset(refs) and all(flights):
            left.difference_update(refs)
            found.append({"minutes": minutes(journey.get("duration")), "flights": _in_order(flights)})
    if left:
        return []
    return sorted(found, key=lambda j: (j["flights"][0]["departure_date"], j["flights"][0]["departure_time"]))


# ── Bags ─────────────────────────────────────────────────────────────────────

def _allowance(node: Dict[str, Any]) -> Dict[str, Any]:
    pieces = (node.get("pieceAllowance") or {}).get("totalQty")
    weight = next((w for w in node.get("weightAllowances") or [] if w.get("maxWeight") is not None), {})
    kilos = weight.get("maxWeight") if str(weight.get("unit") or "KG").upper().startswith("K") else None
    text = " x ".join(part for part in (f"{pieces}PC" if pieces is not None else "", f"{kilos:g}KG" if kilos else "") if part)
    return {"pieces": pieces, "weight_kg": kilos, "text": "No bag" if pieces == 0 else text or None}


def _bags(priced: Dict[str, Any], data: Dict[str, Any]) -> Dict[Tuple[str, str], Dict[str, Dict[str, Any]]]:
    """(flight, passenger) → {"checked": allowance, "cabin": allowance}"""
    bags: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}
    for service in (s for item in _items(priced) for s in item.get("services") or []):
        ref = (service.get("serviceAssociation") or {}).get("serviceDefRef") or {}
        definition = (data.get("serviceDefs") or {}).get(ref.get("serviceDefRefId")) or {}
        bag_id = (definition.get("serviceDefAssociation") or {}).get("baggageAllowanceRefId")
        bag = (data.get("baggageAllowances") or {}).get(bag_id)
        segment = ((ref.get("orderFlightAssociations") or {}).get("paxSegmentRef") or {}).get("paxSegmentRefId")
        if bag and segment:
            kind = "checked" if "CHECKED" in str(bag.get("type") or "").upper() else "cabin"
            bags.setdefault((segment, service.get("paxRefId")), {})[kind] = _allowance(bag)
    for spec in priced.get("baggageAllowanceSpecs") or []:          # an offer names its bags by journey
        bag = (data.get("baggageAllowances") or {}).get(spec.get("baggageAllowanceRefId"))
        kind = "checked" if "CHECKED" in str((bag or {}).get("type") or "").upper() else "cabin"
        for journey in (spec.get("paxJourneyRefs") or {}).get("paxJourneyRefIds") or []:
            for segment in ((data.get("paxJourneys") or {}).get(journey) or {}).get("paxSegmentRefIds") or []:
                for passenger in spec.get("paxRefIds") or []:
                    if bag:
                        bags.setdefault((segment, passenger), {}).setdefault(kind, _allowance(bag))
    return bags


# ── Fare rules ───────────────────────────────────────────────────────────────

def _penalty(action: str, rule: Dict[str, Any]) -> Dict[str, Any]:
    fee = rule.get("fee") or {}
    filed = fee.get("amount") or fee.get("maxAmount") or {}        # a range: the most it can cost
    amount, stage = money(filed), _STAGES.get(rule.get("journeyStageCode"))
    return penalty_record(action, rule.get("allowedModificationInd"), [stage] if stage else [],
                          float(amount) if amount is not None else None, filed.get("currencyCode") if amount is not None else None)


def _penalties(component: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    One line per action and stage. Airlines file a stage twice, before and after the flight has left; where the two
    disagree the line says "conditions apply" (allowed None) with the most it can cost.
    """
    found: Dict[tuple, Dict[str, Any]] = {}
    for action, key in (("refund", "cancelRestrictions"), ("change", "changeRestrictions")):
        for rule in component.get(key) or []:
            new = _penalty(action, rule)
            line = found.setdefault((action, *new["applies"]), new)
            if line["allowed"] != new["allowed"]:
                fees = [p for p in (line, new) if p["allowed"] is not False]       # the fee of a closed stage is the whole fare
                line = found[(action, *new["applies"])] = {**fees[0], "allowed": None}
            if new["allowed"] is not False and (new["amount"] or 0) > (line["amount"] or 0):
                line.update(amount=new["amount"], currency=new["currency"])
    return list(found.values())


def _allowed(components: List[Dict[str, Any]], key: str) -> Optional[bool]:
    """Before departure, for the whole trip: one flight that does not allow it closes it. None when not stated."""
    flags = [rule.get("allowedModificationInd") for component in components for rule in component.get(key) or []
             if rule.get("journeyStageCode") == "PRIOR_TO_DEP"]
    return None if not flags or None in flags else all(flags)


# ── Search ───────────────────────────────────────────────────────────────────

def selected_items(offer: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The offer's items as Verteil wants them back when we choose it."""
    return [{"offerItemRefId": item.get("offerItemId"),
             "paxRefIds": list(dict.fromkeys(ref for d in item.get("fareDetails") or [] for ref in d.get("paxRefIds") or []))}
            for item in offer.get("offerItems") or []]


def offer_to_price(offer_id: str, offer: Dict[str, Any], response: Dict[str, Any]) -> Dict[str, Any]:
    """What the price request needs of a searched offer. Verteil keeps nothing for us, so we keep this."""
    refs = offer.get("augRefIds") or ["SHOPPING_RESPONSE_IDS"]
    known = response.get("augmentations") or {}
    passengers = (response.get("dataMap") or {}).get("passengers") or {}
    items = selected_items(offer)
    return {
        "offer_id": offer_id, "owner": offer.get("ownerCode"), "items": items, "aug_refs": refs,
        "augmentations": {ref: known[ref] for ref in {*refs, "SHOPPING_RESPONSE_IDS"} if ref in known},
        "passengers": {ref: passengers[ref] for item in items for ref in item["paxRefIds"] if ref in passengers},
        "flow_id": response.get("_flow_id"), "expires": offer.get("offerExpirationTimeLimit"),
    }


def _shown_segment(flight: Dict[str, Any], component: Dict[str, Any], brand: Optional[str], bags: Dict[str, Any]) -> Dict[str, Any]:
    def end(side: str, place: str) -> Dict[str, Any]:
        return {"date": flight[f"{side}_date"], "time": flight[f"{side}_time"], "code": flight[place], "city": "",
                "airport": flight[place], "terminal": flight[f"{side}_terminal"]}

    def airline(code: str) -> Dict[str, Any]:
        return {"code": code, "name": airline_name(code)}

    cabin = component.get("cabin") or {}
    return {
        "flightNumber": flight["number"],
        "airline": {**airline(flight["carrier"]), "logo": airline_logo(flight["carrier"])},
        "operatingAirline": {**airline(flight["operating_carrier"]), "flightNumber": flight["number"]},
        "departure": end("departure", "origin"), "arrival": end("arrival", "destination"),
        "duration": _as_text(flight["minutes"]), "durationMinutes": flight["minutes"] or 0,
        "cabinClass": _CABINS.get(cabin.get("cabinCode")) or cabin.get("cabinName"),
        "bookingCode": component.get("rbd"), "bookingClass": component.get("rbd"), "fareBasis": component.get("fareBasisCode"),
        "brand": brand, "facilities": [], "otherBaggage": {},
        "baggage": (bags.get("checked") or {}).get("text"), "cabinBaggage": (bags.get("cabin") or {}).get("text"),
        "baggageNote": None, "cabinBaggageNote": None, "seatsRemaining": None, "aircraft": flight["aircraft"], "layover": None,
    }


def _waiting_minutes(before: Dict[str, Any], after: Dict[str, Any]) -> Optional[int]:
    try:
        landed = datetime.datetime.fromisoformat(f"{before['arrival_date']}T{before['arrival_time']}")
        leaves = datetime.datetime.fromisoformat(f"{after['departure_date']}T{after['departure_time']}")
    except ValueError:
        return None
    waiting = int((leaves - landed).total_seconds() // 60)
    return waiting if waiting >= 0 else None


def _shown_leg(journey: Dict[str, Any], segments: List[Dict[str, Any]]) -> Dict[str, Any]:
    flights, layovers = journey["flights"], []
    for index, (before, after) in enumerate(zip(flights, flights[1:])):
        waiting = _waiting_minutes(before, after)
        segments[index]["layover"] = _as_text(waiting) if waiting is not None else None
        layovers.append({"airport": before["destination"], "terminal": before["arrival_terminal"],
                         "duration": segments[index]["layover"], "duration_minutes": waiting})
    total = journey["minutes"] or sum(f["minutes"] or 0 for f in flights) + sum(stop["duration_minutes"] or 0 for stop in layovers)
    first = segments[0]
    return {"flightNumber": first["flightNumber"], "airline": first["airline"], "departure": first["departure"],
            "arrival": segments[-1]["arrival"], "duration": _as_text(total), "durationMinutes": total,
            "stops": [f["destination"] for f in flights[:-1]], "segments": segments, "layovers": layovers,
            **{key: first[key] for key in ("baggage", "cabinBaggage", "baggageNote", "cabinBaggageNote")}}


def _adult(offer: Dict[str, Any], data: Dict[str, Any]) -> Optional[str]:
    refs = [ref for item in selected_items(offer) for ref in item["paxRefIds"]]
    people = data.get("passengers") or {}
    return next((ref for ref in refs if (people.get(ref) or {}).get("ptc") == "ADT"), refs[0] if refs else None)


def _shown_offer(offer_id: str, offer: Dict[str, Any], data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One flight of the search result. None when its flights or its price can't be read: it is never shown half."""
    fare, components = fare_totals(offer), _components(offer)
    journeys = _journeys(_segment_ids(offer), data)
    if not journeys or not fare["total"] or not fare["currency"]:
        return None

    by_flight = {ref: component for component in reversed(components) for ref in component.get("paxSegmentRefIds") or []}
    bags, adult, classes = _bags(offer, data), _adult(offer, data), data.get("priceClasses") or {}
    legs = []
    for journey in journeys:
        segments = []
        for flight in journey["flights"]:
            component = by_flight[flight["id"]]
            brand = (classes.get(component.get("priceClassRefId")) or {}).get("name")
            segments.append(_shown_segment(flight, component, brand, bags.get((flight["id"], adult)) or {}))
        legs.append(_shown_leg(journey, segments))

    first = legs[0]["segments"][0]
    penalties = []
    for ref, component in by_flight.items():
        flight = flight_of(ref, data)
        penalties += [{**penalty, "route": f"{flight['origin']}-{flight['destination']}"} for penalty in _penalties(component)]
    owner = offer.get("ownerCode") or first["airline"]["code"]
    return {
        "id": offer_id, "tripType": {1: "one-way", 2: "round-trip"}.get(len(legs), "multi-city"),
        "airline": first["airline"], "departure": legs[0]["departure"], "arrival": legs[0]["arrival"], "duration": legs[0]["duration"],
        "price": f"{fare['currency']} {fare['total']:,}", "numericPrice": fare["total"], "baseFare": fare["base"],
        "taxes": fare["tax"], "currency": fare["currency"],
        "fareBreakdown": passenger_rows(offer, data.get("passengers") or {}), "stops": legs[0]["stops"], "journeyDate": legs[0]["departure"]["date"],
        "isRefundable": _allowed(components, "cancelRestrictions"), "penalties": penalties,
        "baggageSummary": first["baggage"], "cabinBaggage": first["cabinBaggage"], "baggageNote": None, "cabinBaggageNote": None,
        "seatsRemaining": None, "brand": first["brand"], "fareBasis": first["fareBasis"], "ticketTimeLimit": None,
        "validatingCarrier": owner, "apiProvider": "Verteil", "api_provider": "verteil", "pcc": None,
        "isNdc": True, "is_ndc": True, "fareType": "NDC", "fare_type": "NDC", "contentSource": "NDC", "tags": ["NDC"], "legs": legs,
    }


def format_search_response(response: Dict[str, Any]) -> Dict[str, Any]:
    data, search = response.get("dataMap") or {}, response.get("_search_ref")
    offers = response.get("offers") or {}
    flights = [_shown_offer(f"{search}@@{key}", offer, data) for key, offer in offers.items()]
    shown = [flight for flight in flights if flight]
    return {"status": "success", "metadata": {"total_results": len(shown), "unreadable_offers": len(flights) - len(shown)},
            "filters": _build_filters(shown), "flights": shown}


# ── Price ────────────────────────────────────────────────────────────────────

def priced_offer(response: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any]]:
    offer = response.get("pricedOffer") or next(iter((response.get("offers") or {}).values()), {})
    return response.get("pricedOfferId") or offer.get("offerId"), offer


def format_pricing_response(response: Dict[str, Any]) -> Dict[str, Any]:
    _, offer = priced_offer(response)
    fare = fare_totals(offer)
    if not fare["total"]:
        return {"status": "error", "message": "The airline gave no price for this flight", "details": {}}
    data = response.get("dataMap") or {}
    amounts = {"total": fare["total"], "total_fare": fare["total"], "base": fare["base"], "base_fare": fare["base"],
               "taxes": fare["tax"], "tax_amount": fare["tax"], "currency": fare["currency"]}
    flights = _in_order(f for f in (flight_of(ref, data) for ref in _segment_ids(offer)) if f)
    return {
        "status": "success", "message": "Flight price revalidated successfully",
        "pricing": {**amounts, "taxBreakdown": fare["taxes"], "baggage": [],
                    "fareBreakdown": passenger_rows(offer, data.get("passengers") or {}),
                    "penalties": [p for component in _components(offer) for p in _penalties(component)],
                    "itinerary": [{"flightNumber": f["number"], "carrier": f["carrier"], "origin": f["origin"], "destination": f["destination"],
                                   "departure": f"{f['departure_date']} {f['departure_time']}",
                                   "arrival": f"{f['arrival_date']} {f['arrival_time']}"} for f in flights]},
        "data": {"pricing": amounts},
    }


# ── Orders ───────────────────────────────────────────────────────────────────

def order_of(response: Dict[str, Any]) -> Dict[str, Any]:
    return next(iter(response.get("airOrders") or []), {})


def order_pnr(response: Dict[str, Any]) -> Optional[str]:
    """The airline's PNR. The order id ('QR1579WDANR00') is longer than a PNR and is kept apart (order_reference)."""
    refs = order_of(response).get("bookingRefs") or []
    return next((str(ref["bookingId"]).strip().upper() for ref in refs
                 if ref.get("bookingRefType") == "PNR_NUMBER" and ref.get("bookingId")), None)


def order_reference(response: Dict[str, Any]) -> Optional[str]:
    """'QR/QR1579WDANR00': the airline and order id, which every later call needs. Saved as the booking's supplier number."""
    order = order_of(response)
    return f"{order['ownerCode']}/{order['orderId']}" if order.get("ownerCode") and order.get("orderId") else None


def order_flights(response: Dict[str, Any]) -> List[Dict[str, Any]]:
    data = response.get("dataMap") or {}
    return _in_order(f for f in (flight_of(ref, data) for ref in data.get("paxSegments") or {}) if f)


def _person(passenger: Dict[str, Any]) -> Dict[str, Any]:
    individual = passenger.get("individual") or {}
    return {"first_name": " ".join(individual.get("givenNames") or []), "last_name": individual.get("surname") or "",
            "dob": individual.get("birthdate"), "gender": individual.get("genderCode"), "type": passenger.get("ptc") or "ADT"}


def order_people(response: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {ref: _person(p) for ref, p in ((response.get("dataMap") or {}).get("passengers") or {}).items()}


def order_tickets(response: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every e-ticket on the order with its coupons. A ticket is no longer live when all its coupons are closed for good."""
    people, data = order_people(response), response.get("dataMap") or {}
    tickets = []
    for info in response.get("ticketDocInfos") or []:
        person = people.get(info.get("paxRefId")) or {}
        for ticket in info.get("tickets") or []:
            if not ticket.get("ticketNumber") or ticket.get("ticketDocType") not in (None, "E_TICKET"):
                continue                    # an EMD (a paid bag or seat) is not a flight ticket
            coupons = [_coupon(coupon, data) for coupon in ticket.get("coupons") or []]
            closed = coupons and all(str(c["status"]).startswith(_CLOSED_COUPONS) for c in coupons)
            tickets.append({"ticket_number": str(ticket["ticketNumber"]), "live": not closed,
                            "status": coupons[0]["status"] if closed else None, "coupons": coupons,
                            "passenger": info.get("paxRefId"),
                            "holder": f"{person.get('last_name', '')} {person.get('first_name', '')}".strip()})
    return tickets


def _coupon(coupon: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
    flight = flight_of(next(iter(coupon.get("soldAirlineInfo") or []), ""), data) or {}
    status = str(coupon.get("couponStatus") or "").upper() or None
    return {"origin": flight.get("origin"), "destination": flight.get("destination"), "departure_date": flight.get("departure_date"),
            "carrier": flight.get("carrier"), "flight_number": flight.get("number"), "status": status, "open": status == "OPEN"}


# ── Giving tickets back ──────────────────────────────────────────────────────

def items_of(response: Dict[str, Any], passengers: Set[str]) -> List[str]:
    """The order items these passengers are in. Passengers of one type often share an item: it is given back for all of them."""
    found = []
    for item in order_of(response).get("orderItems") or []:
        owners = {ref for details in item.get("fareDetails") or [] for ref in details.get("paxRefIds") or []}
        if owners & passengers:
            found.append(item["orderItemId"])
    return found


# A charge paid for an earlier reissue is listed among the taxes under this code. It is never given back.
REISSUE_CHARGE = "XP"


def _taxes_paid(old: Dict[str, Any]) -> List[Tuple[str, Decimal]]:
    summaries = [t for fare in old.get("fareDetails") or [] for t in (fare.get("price") or {}).get("taxSummaries") or []]
    return [(tax.get("taxCode") or "", money(tax.get("amount")) or Decimal(0))
            for summary in summaries for tax in summary.get("breakdown") or []]


def _refund_breakdown(paid: Decimal, back: Decimal, taxes: Dict[str, Decimal]) -> Optional[Dict[str, float]]:
    """
    Where the refund comes from. The airline states one total and its charges are taken from the fare first, so the
    taxes count as returned until the charges are more than the fare. None when it lists no taxes.
    """
    if not taxes:
        return None
    kept = paid - back
    reissue_charge = min(kept, taxes.get(REISSUE_CHARGE, Decimal(0)))
    tax_paid = sum(taxes.values(), Decimal(0)) - taxes.get(REISSUE_CHARGE, Decimal(0))
    tax_back = min(back, tax_paid)
    parts = {"fare_paid": paid - sum(taxes.values(), Decimal(0)), "tax_paid": tax_paid, "reissue_charge": reissue_charge,
             "cancel_fee": kept - reissue_charge, "tax_back": tax_back, "fare_back": back - tax_back}
    return {name: float(amount) for name, amount in parts.items()}


def return_offer(response: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    What the airline gives back, or None when it says no clear amount: {"offer_id", "items", "void", "amount", "penalty",
    "currency", "breakdown"}. `penalty` is all the airline keeps. `items` must be checked: asked for one passenger, Singapore Airlines answers for the whole order.
    """
    offer = next(iter((response.get("reshopOffers") or {}).values()), {})
    parts = offer.get("deleteOrderItems") or []
    covered = [old.get("orderItemRefId") for part in parts for old in part.get("existingOrderItems") or []]
    back, paid, taxes, currencies = Decimal(0), Decimal(0), defaultdict(Decimal), set()
    for part in parts:
        difference = part.get("priceDifferential") or {}
        due = ((difference.get("diff") or {}).get("price") or {}).get("dueByAirlineAmount")
        old = ((difference.get("old") or {}).get("price") or {}).get("totalAmount")
        if money(due) is None or money(old) is None:
            return None
        back, paid = back + money(due), paid + money(old)
        for code, tax in _taxes_paid(difference.get("old") or {}):
            taxes[code] += tax
        currencies |= {due.get("currencyCode"), old.get("currencyCode")}
    if not offer.get("offerId") or not covered or len(currencies) != 1 or not 0 <= back <= paid:
        return None
    return {"offer_id": offer["offerId"], "items": covered, "amount": float(back), "penalty": float(paid - back), "currency": currencies.pop(),
            "breakdown": _refund_breakdown(paid, back, taxes),
            "void": all((part.get("priceDifferential") or {}).get("differentialType") == "VOID" for part in parts)}


def order_view(pnr: str, response: Dict[str, Any]) -> Dict[str, Any]:
    """The order in the shape the change and schedule checks use (see utils/flight/pnr_changes)."""
    people = order_people(response)
    return {
        "pnr": pnr, "ssrs": [], "signature": None, "raw": response,
        "issued_tickets": [t["ticket_number"] for t in order_tickets(response) if t["live"]],
        "passengers": [{**person, "number": i + 1, "index": ref, "ref": ref, "type": {"CHD": "CNN"}.get(person["type"], person["type"])}
                       for i, (ref, person) in enumerate(people.items())],
        "segments": [{"number": i + 1, "ref": f["id"], "origin": f["origin"], "destination": f["destination"],
                      "date": f["departure_date"], "time": f["departure_time"], "arrival_date": f["arrival_date"],
                      "arrival_time": f["arrival_time"], "carrier": f["carrier"], "flight_number": f["number"],
                      "duration_minutes": f["minutes"], "status": None} for i, f in enumerate(order_flights(response))],
    }


def format_pnr_response(response: Dict[str, Any]) -> Dict[str, Any]:
    pnr = order_pnr(response)
    if not pnr:
        return {"status": "error", "message": "Verteil did not return an order with a PNR", "details": {}}
    summary = {"pnr": pnr, "status": "Confirmed", "reservation_id": order_of(response).get("orderId")}
    return {
        "status": "success", "pnr": pnr, "data": summary,
        "booking": {
            **summary, "raw": response,
            "travelers": [{"id": ref, "name": f"{p['first_name']} {p['last_name']}".strip(), "passengerType": p["type"],
                           "gender": p["gender"], "birthDate": p["dob"]} for ref, p in order_people(response).items()],
            "itinerary": [{"flightNumber": f["number"], "carrier": f["carrier"], "origin": f["origin"], "destination": f["destination"],
                           "departureDate": f["departure_date"], "departureTime": f["departure_time"], "arrivalDate": f["arrival_date"],
                           "arrivalTime": f["arrival_time"], "equipment": f["aircraft"]} for f in order_flights(response)],
        },
    }


def _order_components(response: Dict[str, Any]):
    """(passenger types, fare component, its flights) for every fare on the order"""
    data = response.get("dataMap") or {}
    people = order_people(response)
    for details in _fare_details(order_of(response)):
        types = sorted({people[ref]["type"] for ref in details.get("paxRefIds") or [] if ref in people})
        for component in details.get("fareComponents") or []:
            flights = _in_order(f for f in (flight_of(ref, data) for ref in component.get("paxSegmentRefIds") or []) if f)
            if flights:
                yield types, component, flights


def format_fare_rules_response(response: Dict[str, Any]) -> Dict[str, Any]:
    rules = [{
        "route": f"{flights[0]['origin']}-{flights[-1]['destination']}", "airline": flights[0]["carrier"],
        "flight_number": flights[0]["number"] if len(flights) == 1 else None, "passenger_types": types,
        "fare_basis": component.get("fareBasisCode"), "refundable": _allowed([component], "cancelRestrictions"),
        "changeable": _allowed([component], "changeRestrictions"), "penalties": _penalties(component),
    } for types, component, flights in _order_components(response)]
    return {"fare_rules": rules, "rule_text": []}


def format_baggage_response(response: Dict[str, Any]) -> Dict[str, Any]:
    data, people = response.get("dataMap") or {}, order_people(response)
    allowances = []
    for (segment, passenger), bags in _bags(order_of(response), data).items():
        flight = flight_of(segment, data)
        if flight:
            allowances.append({"passenger_types": [people[passenger]["type"]] if passenger in people else [],
                               "segments": [f"{flight['origin']}-{flight['destination']}"],
                               "checked": bags.get("checked"), "cabin": bags.get("cabin")})
    return {"allowances": allowances, "excess_baggage": []}
