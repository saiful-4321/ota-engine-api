import datetime
import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from app.helpers.common import get_ota_db_session, write_log
from app.helpers.pricing.flight_fare import passenger_type
from app.models.flight_schemas import (
    AtBookingPassenger, BaggageAllowanceRequest, CancelItineraryRequest, ExchangeQuoteRequest, ExchangeTicketRequest,
    FareRulesRequest, FlightBookingRequest,
    FlightPricingRequest, FlightSearchRequest, PNRDetailsRequest, RefundQuoteRequest, RefundTicketRequest, TicketingRequest,
    VoidTicketRequest,
)
from app.models.otadb.AtBooking import AtBooking
from app.services.sabre_service import _parse_sabre_segment as parse_any_segment
from app.services.travelport_service import _telephone
from app.services.verteil_auth_service import VerteilBaseService
from app.services.verteil_endpoints import VerteilEndpoints
from app.utils.flight import exchange_segments, verteil, verteil_reissue
from app.utils.flight.errors import OperationNotSupportedError, SupplierError, no_ticket_yet
from app.utils.redis_utils import redis_helper

SEARCH_KEPT_MINUTES = 60
ORDER_KEPT_MINUTES = 30 * 24 * 60
SEARCH_TIMEOUT_SECONDS = 30         # twice (see _shop) still fits in the search's own 75 seconds
MOST_OFFERS = 200                   # without a limit one search brought 1,500 offers (26 MB)
OFFER_GONE = "This fare is no longer available. Search again and choose the flight once more."
ORDER_CLOSED = "cancelled order cannot be retrieved"        # Verteil's words once every ticket was given back
CHANGES_ARE_OFF = ("Verteil has not switched on changes for this account yet (orders:updateOrderItems), so nothing was changed. "
                   "Ask Verteil to switch it on.")
CABINS = {"Y": "Y", "S": "W", "W": "W", "C": "C", "J": "C", "F": "F", "P": "F"}


class VerteilFlightService(VerteilBaseService):
    """
    Airlines' own (NDC) fares through Verteil: search, price, hold, read, cancel an unpaid order, and issue.
    One call quotes both a void and a refund: on the day of issue the airline answers "VOID" with the full price.
    A reissue is priced and confirmed for every passenger of the order together. Paid bags, seats and a split are refused for now.
    """
    EXCHANGES_ALL_TRAVELLERS = True
    TICKET_LIST_LAGS = True             # "no ticket yet" right after paying is not proof that none was issued

    def __init__(self, config=None):
        super().__init__(config=config)
        self._made_here: Dict[str, str] = {}        # PNR → order reference, before the booking is saved

    # ── Search and price ─────────────────────────────────────────────────────

    def search_flights(self, search: FlightSearchRequest) -> dict:
        answer = self._shop(_shop_request(search))
        closed = set(search.excluded_airlines or [])
        answer["offers"] = {key: o for key, o in (answer.get("offers") or {}).items() if o.get("ownerCode") not in closed}
        answer["_search_ref"] = uuid.uuid4().hex
        kept = {key: verteil.offer_to_price(key, offer, answer) for key, offer in answer["offers"].items()}
        redis_helper.set_data_ttl(self._search_key(answer["_search_ref"]), kept, ttl_minutes=SEARCH_KEPT_MINUTES)
        return answer

    def _shop(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Asked once more when Verteil's gateway drops the line (HTTP 503): a search changes nothing."""
        try:
            return self.request("POST", VerteilEndpoints.SHOP, json=request, timeout=SEARCH_TIMEOUT_SECONDS)
        except SupplierError as exc:
            if "HTTP 503" not in str(exc):
                raise
            return self.request("POST", VerteilEndpoints.SHOP, json=request, timeout=SEARCH_TIMEOUT_SECONDS)

    def _search_key(self, search_ref: str) -> str:
        return f"verteil_search:{self.supplier_id}:{search_ref}"

    def _searched_offer(self, offer_id: Optional[str]) -> Dict[str, Any]:
        search_ref, _, key = str(offer_id or "").partition("@@")
        offer = (redis_helper.get_data(self._search_key(search_ref)) or {}).get(key) if key else None
        if not offer:
            raise ValueError(OFFER_GONE)
        if offer["expires"] and _is_past(offer["expires"]):
            raise ValueError(OFFER_GONE)
        return offer

    def price_flight(self, pricing: FlightPricingRequest) -> dict:
        offer_id = pricing.offer_id or pricing.flight_segments[0].get("offer_id")
        return self._price(self._searched_offer(offer_id))

    def _price(self, offer: Dict[str, Any]) -> Dict[str, Any]:
        chosen = {"ownerCode": offer["owner"], "channel": "NDC", "offerRefId": offer["offer_id"],
                  "selectedOfferItems": offer["items"], "augRefIds": offer["aug_refs"]}
        return self.request("POST", VerteilEndpoints.PRICE, flow_id=offer["flow_id"], json={
            "pricedOffer": {"selectedOffers": [chosen]}, "augmentations": offer["augmentations"],
            "dataMap": {"passengers": offer["passengers"]}})

    # ── Booking (held, never paid here) ──────────────────────────────────────

    def create_pnr(self, booking: FlightBookingRequest) -> dict:
        with no_ticket_yet():
            offer = self._searched_offer(booking.offer_id or booking.flight_segments[0].get("offer_id"))
            answer = self._price(offer)
            offer_id, priced = verteil.priced_offer(answer)
            items = verteil.selected_items(priced)
            if not offer_id or not items:
                raise SupplierError("The airline gave no price for this flight, so it can't be booked.")
            types = {**offer["passengers"], **((answer.get("dataMap") or {}).get("passengers") or {})}
            people, contacts = self._travellers(items, types, booking.passengers)

        chosen = {"offerRefId": offer_id, "ownerCode": priced.get("ownerCode") or offer["owner"], "channel": "NDC",
                  "selectedOfferItems": items}
        order = self.request("POST", VerteilEndpoints.ORDER_CREATE, flow_id=answer["_flow_id"], unknown_unless_clear=True, json={
            "acceptSelectedQuotedOfferList": {"selectedPricedOffer": [chosen]},
            "dataMap": {"passengers": people, "contactInfos": contacts}})
        self._remember(order)
        return order

    def _remember(self, order: Dict[str, Any]) -> None:
        pnr, reference = verteil.order_pnr(order), verteil.order_reference(order)
        if not pnr or not reference:
            raise SupplierError(f"Verteil made an order without a PNR ({reference or 'no order id'}), so the outcome is "
                                f"UNKNOWN. Check it at Verteil.", outcome_unknown=True)
        self._made_here[pnr] = reference
        try:
            redis_helper.set_data_ttl(self._order_key(pnr), reference, ttl_minutes=ORDER_KEPT_MINUTES)
        except Exception as exc:        # the booking keeps it too; the order exists, so this must not fail it
            write_log(f"Verteil order {reference} of PNR {pnr} not kept in Redis: {exc}", source="verteil_service", type="warning")

    def _travellers(self, items: List[dict], types: Dict[str, dict], passengers: List[AtBookingPassenger]) -> Tuple[dict, dict]:
        """Our passengers in the places of the priced offer (first adult to the first adult place, and so on)."""
        waiting = list(passengers)
        people: Dict[str, Any] = {}
        contacts: Dict[str, Any] = {}
        for ref in dict.fromkeys(ref for item in items for ref in item["paxRefIds"]):
            kind = (types.get(ref) or {}).get("ptc") or "ADT"
            passenger = next((p for p in waiting if _kind(p) == kind), None)
            if passenger is None:
                raise ValueError("The passengers are not the ones this fare was searched for. Search again.")
            waiting.remove(passenger)
            people[ref] = self._traveller(passenger, kind)
        if waiting:
            raise ValueError("The passengers are not the ones this fare was searched for. Search again.")
        contact = self._contact(passengers[0])
        if contact:
            contacts["CT1"] = contact
            for person in people.values():
                person["contactInfoRefId"] = "CT1"
        return people, contacts

    def _traveller(self, passenger: AtBookingPassenger, kind: str) -> Dict[str, Any]:
        person: Dict[str, Any] = {"ptc": kind, "individual": {
            "birthdate": passenger.date_of_birth, "genderCode": passenger.gender, "titleName": _title(passenger, kind),
            "givenNames": [_name(passenger.first_name)], "surname": _name(passenger.last_name)}}
        nationality = (passenger.nationality or passenger.document_issue_country or "").upper()
        if nationality:
            person["citizenshipCountryCode"] = nationality
        if passenger.document_number:
            country = (passenger.document_issue_country or passenger.nationality or self.config.country_code).upper()
            person["identityDocs"] = [{
                "identityDocId": passenger.document_number, "identityDocTypeCode": "PT", "issuingCountryCode": country,
                "residenceCountryCode": nationality or country, "expiryDate": str(passenger.document_expiry)[:10]}]
        return person

    def _contact(self, lead: AtBookingPassenger) -> Dict[str, Any]:
        """The lead passenger's contact, else the agency's from the supplier settings. Never an invented one."""
        contact: Dict[str, Any] = {}
        phone = lead.phone or str(self.config.settings.get("agency_phone") or "")
        email = lead.email or self.config.settings.get("agency_email")
        if phone:
            number = _telephone(phone, 1, None)
            contact["phone"] = [{"countryDialingCode": number["countryAccessCode"], "phoneNumber": number["phoneNumber"]}]
        if email:
            contact["emailAddresses"] = [{"contactType": "OTHER", "emailAddressText": email}]
        return contact

    def extract_booked_price(self, response: dict) -> dict:
        order = verteil.order_of(response)
        fare = verteil.fare_totals(order)
        people = (response.get("dataMap") or {}).get("passengers") or {}
        return {"total_fare": fare["total"], "base_fare": fare["base"], "tax_amount": fare["tax"], "currency": fare["currency"],
                "fareBreakdown": verteil.passenger_rows(order, people)}     # the search has no tax codes, the order does

    # ── Reading an order ─────────────────────────────────────────────────────

    @staticmethod
    def _order_key(pnr: str) -> str:
        return f"verteil_order:{pnr}"

    def _reference(self, pnr: str) -> Dict[str, str]:
        """The airline and order id behind our PNR."""
        reference = self._made_here.get(pnr) or self._saved_reference(pnr) or redis_helper.get_data(self._order_key(pnr))
        owner, _, order_id = str(reference or "").partition("/")
        if not order_id:
            raise ValueError(f"PNR {pnr} was not booked here, so its Verteil order number is not known.")
        return {"ownerCode": owner, "orderId": order_id}

    def _saved_reference(self, pnr: str) -> Optional[str]:
        db = next(get_ota_db_session())
        try:
            row = (db.query(AtBooking.supplier_booking_id)
                   .filter(AtBooking.pnr_code == pnr, AtBooking.supplier_id == self.supplier_id)
                   .order_by(AtBooking.id.desc()).first())
            return row[0] if row and "/" in str(row[0] or "") else None
        finally:
            db.close()

    def _params(self, pnr: str) -> Dict[str, str]:
        return {**self._reference(pnr), "channel": "NDC"}

    def _order(self, pnr: str) -> Dict[str, Any]:
        order = self._reference(pnr)
        answer = self.request("POST", VerteilEndpoints.ORDER_RETRIEVE, json={
            "supplierOrderIdentifier": {"ownerCode": order["ownerCode"], "pnrNumber": order["orderId"]}})
        if not verteil.order_of(answer):
            raise SupplierError(f"Verteil returned no order for PNR {pnr}")
        return answer

    def get_pnr_details(self, details: PNRDetailsRequest) -> dict:
        return self._order(details.pnr)

    def pnr_view(self, pnr: str) -> dict:
        return verteil.order_view(pnr, self._order(pnr))

    @no_ticket_yet()
    def ticket_status(self, pnr: str) -> dict:
        try:
            order = self._order(pnr)
        except SupplierError as exc:
            if _is_closed(exc):
                return {"tickets": [], "coupons_known": False}
            raise
        return {"tickets": verteil.order_tickets(order), "coupons_known": True, "booking": order}

    @no_ticket_yet()
    def issued_tickets(self, pnr: str) -> List[str]:
        try:
            return [t["ticket_number"] for t in verteil.order_tickets(self._order(pnr)) if t["live"]]
        except SupplierError as exc:
            if _is_closed(exc):
                return []
            raise

    @no_ticket_yet()
    def ticket_holders(self, pnr: str) -> Dict[str, str]:
        return {t["ticket_number"]: t["holder"] for t in verteil.order_tickets(self._order(pnr))}

    def get_fare_rules(self, rules: FareRulesRequest) -> dict:
        if not rules.pnr:
            raise OperationNotSupportedError("Verteil shows the fare rules with the search result, or for a booked PNR.")
        return self._order(rules.pnr)

    def get_baggage_allowance(self, baggage: BaggageAllowanceRequest) -> dict:
        return self._order(baggage.pnr)

    def cancel_itinerary(self, cancel: CancelItineraryRequest) -> dict:
        """
        Cancels a held order. One with tickets needs a void or refund first (operations.cancel_pnr checks it), and the
        airline closes the order itself with the last ticket.
        """
        order = self._reference(cancel.pnr)
        try:
            self._order(cancel.pnr)
        except SupplierError as exc:
            if _is_closed(exc):
                return {"status": "success", "pnr": cancel.pnr}
            raise
        self.request("PUT", VerteilEndpoints.ORDER_CANCEL, params=self._params(cancel.pnr), json={
            "cancelUnpaidOrder": {"orderRefId": order["orderId"], "ownerCode": order["ownerCode"]}})
        return {"status": "success", "pnr": cancel.pnr}

    # ── Ticketing ────────────────────────────────────────────────────────────

    @no_ticket_yet()
    def quote_issue(self, pnr: str, passenger_types: list = None, validating_carrier: str = None) -> dict:
        """The airline's price now. The flow id and the exact total go back with the payment."""
        answer = self.request("POST", VerteilEndpoints.REPRICE_ORDER, params=self._params(pnr), json={})
        result = answer.get("repriceResult") or {}
        priced = result if verteil.total_amount(result) else result.get("repricedOffer") or {}
        fare = verteil.fare_totals(priced)
        if not fare["total"] or not fare["currency"]:
            raise SupplierError(f"Verteil gave no price for PNR {pnr}, so it can't be ticketed")
        held = self._order(pnr)
        parts = verteil.fare_totals(verteil.order_of(held))
        if (parts["total"], parts["currency"]) == (fare["total"], fare["currency"]):
            fare = parts                # the quote may give only a total; the order says what is fare and what is tax
        rows = verteil.passenger_rows(verteil.order_of(held), held["dataMap"].get("passengers") or {})
        return {"amount": fare["total"], "base": fare["base"], "tax": fare["tax"], "currency": fare["currency"],
                "context": {"flow_id": answer["_flow_id"], "total": verteil.total_amount(priced),
                            "passenger_fares": {passenger_type(r["type"]): {k: r[k] for k in ("count", "base", "tax")} for r in rows}}}

    def reprice_pnr(self, pnr: str, passenger_types: list = None, validating_carrier: str = None) -> dict:
        quote = self.quote_issue(pnr)
        return {"success": True, "message": "PNR repriced successfully", "pricing": {
            "total_fare": quote["amount"], "base_fare": quote["base"], "tax_amount": quote["tax"],
            "currency": quote["currency"], "quote_number": None}}

    def release_quote(self, quote: Optional[dict]) -> None:
        """Nothing to undo: a quote changes nothing at Verteil."""

    def issue_ticket(self, ticketing: TicketingRequest, quote: dict) -> dict:
        """Pays the order at the price just quoted: the airline issues the tickets."""
        pnr, context = ticketing.pnr, quote["context"]
        with no_ticket_yet():
            params = self._params(pnr)
        refusal = None
        try:
            self.request("PUT", VerteilEndpoints.ORDER_ACCEPT_REPRICED, params=params, flow_id=context["flow_id"],
                         unknown_unless_clear=True, json={"paymentFunctions": [
                             {"paymentProcessingDetails": {"typeCode": "CA", "amount": context["total"]}}]})
        except SupplierError as exc:
            if exc.outcome_unknown is not None:
                raise
            refusal = exc
        tickets = self._tickets_after_paying(pnr, refusal)
        if not tickets and refusal:
            raise refusal
        if not tickets:
            raise SupplierError(f"Verteil took the payment of PNR {pnr} but lists no ticket yet, so the outcome is UNKNOWN.",
                                outcome_unknown=True)
        return {"status": "Success", "pnr": pnr,
                "TicketDetails": [{"TicketNumber": t["ticket_number"], "PassengerName": t["holder"]} for t in tickets]}

    def _tickets_after_paying(self, pnr: str, refusal: Optional[Exception]) -> List[Dict[str, Any]]:
        """Read even after a refusal: only the order itself tells whether tickets exist."""
        try:
            return [t for t in verteil.order_tickets(self._order(pnr)) if t["live"]]
        except Exception as exc:
            raise SupplierError(f"The payment of PNR {pnr} was sent but its tickets could not be read, so the outcome is "
                                f"UNKNOWN. ({refusal or exc})", outcome_unknown=True) from exc

    # ── Void and refund ──────────────────────────────────────────────────────

    @no_ticket_yet()
    def _quote_return(self, pnr: str, numbers: List[str]) -> Optional[Dict[str, Any]]:
        """
        What the airline gives back for these tickets. `tickets` are the ones it covers: they can be more than asked,
        because some airlines only take back all tickets of an order together.
        """
        order = self._order(pnr)
        live = {t["ticket_number"]: t["passenger"] for t in verteil.order_tickets(order) if t["live"]}
        missing = [n for n in numbers if n not in live]
        if missing:
            raise ValueError(f"The airline does not show ticket {', '.join(missing)} as a live ticket of PNR {pnr}.")
        items = verteil.items_of(order, {live[n] for n in numbers})
        answer = self.request("POST", VerteilEndpoints.REFUND_QUOTE, params=self._params(pnr),
                              json=None if items == verteil.items_of(order, set(live.values())) else {"orderItemRefIds": items})
        quote = verteil.return_offer(answer)
        if not quote or not set(items) <= set(quote["items"]):
            return None
        tickets = [n for n, passenger in live.items() if set(verteil.items_of(order, {passenger})) <= set(quote["items"])]
        return {**quote, "tickets": tickets, "everyone": set(tickets) == set(live), "flow_id": answer["_flow_id"]}

    @staticmethod
    def _refuse_more_than(chosen: List[str], quote: Dict[str, Any]) -> None:
        if not set(quote["tickets"]) <= set(chosen):
            raise ValueError(f"This airline only takes back all tickets of the booking together. Choose all of them: "
                             f"{', '.join(quote['tickets'])}.")

    def _give_back(self, pnr: str, quote: Dict[str, Any]) -> None:
        params = self._params(pnr)
        try:
            body = {"acceptCancelledOffer": {"offerId": quote["offer_id"], "ownerCode": params["ownerCode"]}}
            if quote["everyone"]:
                self.request("PUT", VerteilEndpoints.ORDER_CANCEL, params=params, flow_id=quote["flow_id"],
                             unknown_unless_clear=True, json=body)
            else:
                self._change_order(params, quote["flow_id"], body)
        except SupplierError as exc:
            exc.tickets = quote["tickets"]
            raise

    def void_ticket(self, void: VoidTicketRequest) -> dict:
        quote = self._quote_return(void.pnr, [void.ticket_number])
        if not quote or not quote["void"] or quote["penalty"]:
            raise SupplierError(f"The airline no longer allows a void of ticket {void.ticket_number}. Refund it instead.",
                                outcome_unknown=False)
        self._refuse_more_than([void.ticket_number, *void.also_voiding], quote)
        self._give_back(void.pnr, quote)
        return {"status": "success", "pnr": void.pnr, "voided_tickets": quote["tickets"]}

    def quote_refund(self, refund: RefundQuoteRequest) -> dict:
        quote = self._quote_return(refund.pnr, refund.ticket_numbers)
        if quote:
            self._refuse_more_than(refund.ticket_numbers, quote)
        return {"refundable": bool(quote), "tickets": list(refund.ticket_numbers), "context": {"quote": quote},
                "reason": None if quote else "the airline gave no refund amount for these tickets",
                **{key: (quote or {}).get(key) for key in ("amount", "penalty", "currency", "breakdown")}}

    def refund_ticket(self, refund: RefundTicketRequest, quote: dict) -> dict:
        """Accepts the refund just quoted (operations compares its amount with the confirmed one first)."""
        self._give_back(refund.pnr, quote["context"]["quote"])
        return {"status": "Success", "pnr": refund.pnr, "refund_status": "success"}

    def _change_order(self, params: Dict[str, str], flow_id: Optional[str], body: Dict[str, Any]) -> None:
        try:
            self.request("PUT", VerteilEndpoints.ORDER_CHANGE, params=params, flow_id=flow_id, unknown_unless_clear=True, json=body)
        except SupplierError as exc:
            if "HTTP 404" in str(exc):
                raise OperationNotSupportedError(CHANGES_ARE_OFF) from exc
            raise

    # ── Reissue ──────────────────────────────────────────────────────────────

    def quote_exchange(self, params: ExchangeQuoteRequest, passenger_types: Optional[list] = None, keep_open: bool = False) -> dict:
        """The airline's price for the new flights, for every passenger of the order. It changes nothing."""
        order = self._order(params.pnr)
        reference, people = self._params(params.pnr), (order.get("dataMap") or {}).get("passengers") or {}
        flights = [verteil_reissue.wanted_flight(s, parse_any_segment(s)) for s in params.new_flight_segments]
        flights += verteil_reissue.kept_flights(verteil.order_flights(order), params.replaced_segments)
        found = self.request("POST", VerteilEndpoints.RESHOP_ORDER, params=reference,
                             json=verteil_reissue.reshop_request(flights, MOST_OFFERS))
        offer = verteil_reissue.matching_offer(found, flights)
        if not offer:
            raise ValueError("The airline does not offer these flights in this booking class for a reissue. Choose another flight.")
        answer = self.request("POST", VerteilEndpoints.REQUOTE_ORDER, params=reference, flow_id=found["_flow_id"],
                              json=verteil_reissue.requote_request(offer, found, people))
        price = verteil_reissue.reissue_price(answer)
        if not price:
            raise ValueError("The airline gave no clear price for this reissue. Choose another flight, or ask the airline.")
        return {**{key: price[key] for key in ("amount", "currency", "residual", "breakdown")},
                "context": {"flow_id": answer["_flow_id"], "due": price["due"], "people": people,
                            "offer_id": price["offer"]["offerId"], "items": verteil_reissue.chosen_items(price["offer"]),
                            "tickets": [t["ticket_number"] for t in verteil.order_tickets(order) if t["live"]]}}

    def exchange_ticket(self, params: ExchangeTicketRequest, quote: dict) -> dict:
        """Accepts the price just quoted and pays it: the airline changes the flights and issues the new tickets."""
        context, reference = quote["context"], self._params(params.pnr)
        body = {"acceptOffer": {"selectedPricedOffers": [{"offerRefId": context["offer_id"], "ownerCode": reference["ownerCode"],
                                                          "selectedOfferItems": context["items"]}]},
                "dataMap": {"passengers": context["people"]}}
        if quote["amount"]:
            body["paymentFunctions"] = [{"paymentProcessingDetails": {"typeCode": "CA", "amount": context["due"]}}]
        self._change_order(reference, context["flow_id"], body)
        new = [t for t in self._tickets_after_paying(params.pnr, None) if t["ticket_number"] not in context["tickets"]]
        if not new:
            raise SupplierError(f"Verteil accepted the reissue of PNR {params.pnr} but lists no new ticket yet, so the outcome is "
                                f"UNKNOWN. Check the order before trying again.", outcome_unknown=True)
        return {"status": "Success", "pnr": params.pnr, "exchanged_tickets": context["tickets"],
                "TicketDetails": [{"TicketNumber": t["ticket_number"], "PassengerName": t["holder"]} for t in new]}

    def flights_on_pnr(self, pnr: str, segments: list) -> Optional[bool]:
        """Whether these flights are on the order now. None when it can't be read. Used to settle a reissue without an answer."""
        try:
            booked = [{"origin": f["origin"], "destination": f["destination"], "departure_date": f["departure_date"],
                       "carrier": f["carrier"], "flight_number": f["number"]} for f in verteil.order_flights(self._order(pnr))]
        except Exception:
            return None
        if not booked or not segments:
            return None
        wanted = [verteil_reissue.wanted_flight(s, parse_any_segment(s)) for s in segments]
        return not exchange_segments.unmatched([{**f, "flight_number": f["number"]} for f in wanted], booked)

    # ── Not available ────────────────────────────────────────────────────────

    def _refuse(self, what: str) -> None:
        raise OperationNotSupportedError(f"{what} is not available here for a Verteil (NDC) booking yet. "
                                         f"Our staff can do it with Verteil and enter it under Offline Tickets.")

    def get_seat_maps(self, *_: Any, **__: Any) -> dict:
        self._refuse("The seat map")

    def place_in_queue(self, *_: Any, **__: Any) -> dict:
        self._refuse("A queue")

    def update_passengers(self, *_: Any, **__: Any) -> dict:
        self._refuse("Changing a passenger")

    def add_ssrs(self, *_: Any, **__: Any) -> dict:
        self._refuse("A special service")

    def remove_ssrs(self, *_: Any, **__: Any) -> dict:
        self._refuse("A special service")

    def cancel_segments(self, *_: Any, **__: Any) -> dict:
        self._refuse("Cancelling one flight")

    def split_pnr(self, *_: Any, **__: Any) -> dict:
        self._refuse("Splitting a PNR")


# ── Request parts ────────────────────────────────────────────────────────────

def _shop_request(search: FlightSearchRequest) -> Dict[str, Any]:
    if search.trip_type == "multi_city":
        journeys = [(s.origin, s.destination, s.departure_date) for s in search.segments]
    else:
        journeys = [(search.origin, search.destination, search.departure_date)]
        if search.trip_type == "round_trip":
            journeys.append((search.destination, search.origin, search.return_date))
    cabin = CABINS.get(search.cabin_class)          # "ALL" has none: every cabin is searched
    asked = [{"originStationCode": origin, "destStationCode": destination, "depDate": str(date)[:10],
              **({"cabinPreferences": [cabin]} if cabin else {})} for origin, destination, date in journeys]
    # A child's birthday is not known at search. Verteil also takes an age; the real birthday goes with the booking.
    party = [{"ptc": "ADT"}] * search.adults + [{"ptc": "CHD", "ageMeasure": 10}] * search.children \
        + [{"ptc": "INF", "ageMeasure": 1}] * search.infants
    request: Dict[str, Any] = {
        "flightRequest": {"originDestinationsCriteria": {"originDestCriteria": asked}},
        "offerCriteria": {"fareCriteria": [{"fareTypeCodes": ["PUBL", "PVT"]}]},
        "passengers": {f"P{i + 1}": passenger for i, passenger in enumerate(party)},
        "responseControls": {"resultsLimit": MOST_OFFERS, "orderBy": [{"order": "ASCENDING", "parameter": "PRICE"}]},
    }
    if search.included_airlines:
        request["flightRelatedCriteria"] = {"carrierCriteria": [{"carrierCode": code} for code in search.included_airlines]}
    return request


def _is_past(moment: str) -> bool:
    """'2026-12-28T19:04:47.546Z' (UTC). A time we can't read is left to Verteil."""
    try:
        return datetime.datetime.fromisoformat(moment[:19]) <= datetime.datetime.utcnow()
    except ValueError:
        return False


def _is_closed(error: SupplierError) -> bool:
    return ORDER_CLOSED in str(error).lower()


def _kind(passenger: AtBookingPassenger) -> str:
    return "CHD" if passenger.passenger_type == "CNN" else passenger.passenger_type


def _name(name: str) -> str:
    """Letters and spaces only: Verteil refuses anything else in a name."""
    letters = " ".join(re.sub(r"[^A-Za-z ]", "", name.replace("-", " ")).split())
    if not letters:
        raise ValueError(f"The name '{name}' has no English letters. Write it as in the passport.")
    return letters


def _title(passenger: AtBookingPassenger, kind: str) -> str:
    if passenger.title:
        return passenger.title.strip().rstrip(".").capitalize()
    if kind == "ADT":
        return "Mr" if passenger.gender == "M" else "Ms"
    return "Mstr" if passenger.gender == "M" else "Miss"
