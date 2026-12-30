"""Verteil (NDC). The files in data/ are answers of Verteil's staging system and its Postman collection."""

import copy
import json
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

import requests

from app.helpers.finance.hooks import is_unknown_outcome
from app.helpers.flight.logger import _extract_pnrs, _find_ttl
from app.helpers.flight.registry import INTEGRATION_REGISTRY
from app.models.flight_schemas import (
    CancelItineraryRequest, FlightBookingRequest, FlightPricingRequest, FlightSearchRequest, RefundQuoteRequest, TicketingRequest,
    VoidTicketRequest,
)
from app.services import verteil_auth_service, verteil_service
from app.services.monitoring.masking import mask_supplier_body
from app.services.supplier_config_service import SupplierConfig
from app.services.verteil_service import VerteilFlightService
from app.utils.flight import (
    format_baggage_response, format_fare_rules_response, format_pnr_response, format_pricing_response, format_search_response,
    verteil,
)
from app.utils.flight.errors import OperationNotSupportedError, SupplierError

ORDER = json.loads((Path(__file__).parent / "data" / "verteil_order.json").read_text())
DATA = Path(__file__).parent / "data"
FAMILY = json.loads((DATA / "verteil_family.json").read_text())
REFUND = json.loads((DATA / "verteil_refund_quote.json").read_text())
FAMILY_TICKETS = ["6182483269379", "6182483269378", "6182483269380"]
CLOSED = {"errors": [{"message": "Cancelled order cannot be retrieved. Please contact airline for support."}]}
PNR, REFERENCE = "9WDANR", "QR/QR1579WDANR00"


def order(**changes):
    return {**copy.deepcopy(ORDER), **changes}


def unpaid_order():
    return order(ticketDocInfos=[], paymentFunctions=[])


def search_answer(offers=1, owner="QR"):
    """The sample order as an offer: same flights, fares and data."""
    sample = order()
    item = sample["airOrders"][0]["orderItems"][0]
    item["offerItemId"] = item.pop("orderItemId")
    offer = {"ownerCode": owner, "offerItems": [item], "totalPrice": sample["airOrders"][0]["totalPrice"], "augRefIds": ["AUG1"]}
    return {"offers": {f"OFFER{i + 1}": copy.deepcopy(offer) for i in range(offers)}, "dataMap": sample["dataMap"],
            "augmentations": {"AUG1": {"a": "1"}, "SHOPPING_RESPONSE_IDS": {"id": "x"}, "OTHER": {}}}


def price_answer():
    answer = search_answer()
    return {"pricedOfferId": "PRICED1", "pricedOffer": answer["offers"]["OFFER1"], "dataMap": answer["dataMap"]}


def http(body, status=200, flow="flow-1"):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode() if body is not None else b"<html>"
    response.headers["flowid"] = flow
    return response


class FakeRedis(dict):
    def get_data(self, key):
        return json.loads(self[key]) if key in self else None

    def set_data_ttl(self, key, data, ttl_minutes=60):
        self[key] = json.dumps(data)


class VerteilCase(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        for module in (verteil_auth_service, verteil_service):
            patch = mock.patch.object(module, "redis_helper", self.redis)
            patch.start()
            self.addCleanup(patch.stop)
        saved = mock.patch.object(VerteilFlightService, "_saved_reference", return_value=None)
        self.saved = saved.start()
        self.addCleanup(saved.stop)
        self.service = VerteilFlightService(config=SupplierConfig(
            7, "", "Verteil", "VERTEIL-BD", "verteil", endpoints={"base_url": "https://verteil.test"},
            credentials={"username": "user", "password": "pass"}))
        self.redis.set_data_ttl(self.service.token_cache_key, "token")

    def answers(self, *answers):
        self.http = mock.Mock(side_effect=list(answers))
        self.service.session.request = self.http

    def sent(self, call=-1):
        method, url = self.http.call_args_list[call].args
        return method, url.replace("https://verteil.test/air/v4/", ""), self.http.call_args_list[call].kwargs

    def searched(self):
        self.answers(http(search_answer()))
        found = format_search_response("verteil", self.service.search_flights(self.search()))
        return found["flights"][0]

    @staticmethod
    def search(**fields):
        return FlightSearchRequest(**{"trip_type": "round_trip", "origin": "DOH", "destination": "LHR", "departure_date": "2099-08-20",
                                      "return_date": "2099-08-26", **fields})

    @staticmethod
    def booking(offer_id, **passenger):
        person = {"first_name": "John", "last_name": "Smith", "passenger_type": "ADT", "gender": "M", "date_of_birth": "1981-10-20",
                  "phone": "+8801700000000", "email": "a@example.com", **passenger}
        return FlightBookingRequest(offer_id=offer_id, flight_segments=[{}], passengers=[person], price_info={"total_fare": 102423})


class SignInTest(VerteilCase):
    def test_the_token_is_asked_once_and_kept(self):
        self.redis.clear()
        self.service.session.post = mock.Mock(return_value=http({"access_token": "abc", "expires_in": 3600}))
        self.assertEqual([self.service._access_token(), self.service._access_token()], ["abc", "abc"])
        self.assertEqual(self.service.session.post.call_count, 1)
        self.assertEqual(self.service.session.post.call_args.kwargs["auth"], ("user", "pass"))

    def test_an_old_token_is_renewed_once(self):
        self.service.session.post = mock.Mock(return_value=http({"access_token": "new", "expires_in": 3600}))
        self.answers(http({}, 401), http({"ok": 1}))
        self.service.request("POST", "/x")
        self.assertEqual(self.http.call_args.kwargs["headers"]["Authorization"], "Bearer new")

    @mock.patch.dict("os.environ", {"VERTEIL_SANDBOX_BASE_URL": ""})
    def test_a_supplier_without_address_or_login_is_not_used(self):
        config = SupplierConfig(7, "", "", "V", "verteil")
        self.assertEqual(config.missing_credentials()[:2], ["username", "password"])
        self.assertIn("base_url", config.missing_credentials()[2])
        self.assertIs(INTEGRATION_REGISTRY["verteil"], VerteilFlightService)

    def test_no_clear_answer_is_unknown_only_when_booking_or_paying(self):
        for answer in (requests.exceptions.ReadTimeout("x"), http({}, 502), http(None)):
            for unknown in (True, False):
                with self.subTest(answer=answer, unknown=unknown), self.assertRaises(SupplierError) as raised:
                    self.answers(answer)
                    self.service.request("POST", "/x", unknown_unless_clear=unknown)
                self.assertEqual(is_unknown_outcome(raised.exception), unknown)

    def test_a_refusal_is_not_unknown(self):
        for answer in (http({"errors": [{"code": "325", "message": "Sold out"}]}), http({"message": "Bad"}, 400)):
            with self.subTest(answer=answer), self.assertRaises(SupplierError) as raised:
                self.answers(answer)
                self.service.request("POST", "/x", unknown_unless_clear=True)
            self.assertFalse(is_unknown_outcome(raised.exception))

    def test_the_passenger_is_hidden_in_the_logs(self):
        body = mask_supplier_body(json.dumps(ORDER))
        for private in ("JOHN", "SMITH", "1981-10-20", "MAIN STREET", "EXAMPLE.COM", "1700000000"):
            self.assertNotIn(private, body)


class SearchTest(VerteilCase):
    def test_what_is_asked(self):
        self.answers(http(search_answer()))
        self.service.search_flights(self.search(children=1, infants=1, cabin_class="S", included_airlines=["QR"]))
        _, path, sent = self.sent()
        body = sent["json"]
        journeys = body["flightRequest"]["originDestinationsCriteria"]["originDestCriteria"]
        self.assertEqual(path, "offers:shop")
        self.assertEqual([(j["originStationCode"], j["destStationCode"], j["depDate"], j["cabinPreferences"]) for j in journeys],
                         [("DOH", "LHR", "2099-08-20", ["W"]), ("LHR", "DOH", "2099-08-26", ["W"])])
        self.assertEqual([p["ptc"] for p in body["passengers"].values()], ["ADT", "CHD", "INF"])
        self.assertEqual(body["flightRelatedCriteria"]["carrierCriteria"], [{"carrierCode": "QR"}])

    def test_a_flight_as_the_agent_sees_it(self):
        flight = self.searched()
        self.assertEqual((flight["numericPrice"], flight["baseFare"], flight["taxes"], flight["currency"]), (102423, 60710, 41713, "INR"))
        self.assertEqual((flight["airline"]["code"], flight["tripType"], flight["isNdc"], flight["brand"]),
                         ("QR", "round-trip", True, "ECONOMY CLASSIC"))
        self.assertTrue(flight["isRefundable"])
        there, back = flight["legs"]
        self.assertEqual((there["departure"]["code"], there["departure"]["time"], there["duration"]), ("DOH", "01:10", "7h 15m"))
        self.assertEqual((back["flightNumber"], back["arrival"]["time"], back["durationMinutes"]), ("6", "16:55", 410))
        segment = there["segments"][0]
        self.assertEqual((segment["cabinClass"], segment["bookingClass"], segment["fareBasis"], segment["baggage"], segment["aircraft"]),
                         ("Economy", "Q", "QJQAP7RE", "30KG", "388"))

    def test_a_connection(self):
        answer = search_answer()
        data = answer["dataMap"]
        data["paxJourneys"] = {"J": {"duration": "PT14H45M", "paxSegmentRefIds": ["SEG1", "SEG2"]}}
        data["datedMarketingSegments"]["MS-SEG2"]["dep"]["schedDateTime"] = "2027-08-20T07:55"
        leg, = format_search_response("verteil", {**answer, "_search_ref": "S"})["flights"][0]["legs"]
        self.assertEqual((leg["stops"], leg["duration"], leg["layovers"][0]["duration_minutes"]), (["LHR"], "14h 45m", 90))

    def test_an_offer_that_cannot_be_read_is_left_out(self):
        answer = search_answer(offers=3)
        answer["offers"]["OFFER1"]["totalPrice"] = {}
        answer["offers"]["OFFER2"]["offerItems"][0]["fareDetails"][0]["fareComponents"][0]["paxSegmentRefIds"] = ["GONE"]
        found = format_search_response("verteil", {**answer, "_search_ref": "S"})
        self.assertEqual([f["id"] for f in found["flights"]], ["S@@OFFER3"])
        self.assertEqual(found["metadata"], {"total_results": 1, "unreadable_offers": 2})

    def test_a_dropped_line_is_tried_once_more(self):
        self.answers(http({}, 503), http(search_answer()))
        self.assertEqual(len(self.service.search_flights(self.search())["offers"]), 1)
        self.answers(http({}, 503), http({}, 503))
        with self.assertRaises(SupplierError):
            self.service.search_flights(self.search())

    def test_an_airline_to_avoid(self):
        self.answers(http(search_answer(owner="QR")))
        self.assertEqual(self.service.search_flights(self.search(excluded_airlines=["QR"]))["offers"], {})

    def test_money_with_decimals(self):
        self.assertEqual(float(verteil.money({"units": "12", "nanos": 500000000})), 12.5)
        self.assertIsNone(verteil.money({"currencyCode": "BDT"}))


class PriceTest(VerteilCase):
    def test_the_searched_offer_is_priced(self):
        flight = self.searched()
        self.answers(http(price_answer()))
        priced = format_pricing_response("verteil", self.service.price_flight(FlightPricingRequest(
            offer_id=flight["id"], flight_segments=[{}], passengers=[{"passenger_type": "ADT", "quantity": 1}])))
        _, path, sent = self.sent()
        chosen, = sent["json"]["pricedOffer"]["selectedOffers"]
        self.assertEqual((path, sent["headers"]["flowid"], chosen["offerRefId"], chosen["augRefIds"]),
                         ("offers:price", "flow-1", "OFFER1", ["AUG1"]))
        self.assertEqual(sorted(sent["json"]["augmentations"]), ["AUG1", "SHOPPING_RESPONSE_IDS"])
        self.assertEqual((priced["pricing"]["total_fare"], priced["pricing"]["tax_amount"]), (102423, 41713))

    def test_an_offer_we_no_longer_have(self):
        for offer_id in (None, "o1", "gone@@OFFER1"):
            with self.subTest(offer_id=offer_id), self.assertRaisesRegex(ValueError, "Search again"):
                self.service._searched_offer(offer_id)


class BookingTest(VerteilCase):
    def book(self, *answers, **passenger):
        flight = self.searched()
        self.answers(http(price_answer(), flow="flow-2"), *answers)
        return self.service.create_pnr(self.booking(flight["id"], **passenger))

    def test_the_order_is_held_and_never_paid(self):
        response = self.book(http(unpaid_order()), first_name="Jean-Luc", document_number="A1", document_expiry="2099-01-01",
                             document_issue_country="BD")
        _, path, sent = self.sent()
        self.assertEqual((path, sent["headers"]["flowid"]), ("orders:create", "flow-2"))
        self.assertNotIn("paymentFunctions", sent["json"])
        person = sent["json"]["dataMap"]["passengers"]["PAX2"]
        self.assertEqual((person["individual"]["givenNames"], person["individual"]["titleName"], person["contactInfoRefId"]),
                         (["Jean Luc"], "Mr", "CT1"))
        self.assertEqual((person["identityDocs"][0]["identityDocId"], person["citizenshipCountryCode"]), ("A1", "BD"))
        self.assertEqual(sent["json"]["dataMap"]["contactInfos"]["CT1"]["phone"], [{"countryDialingCode": "880", "phoneNumber": "1700000000"}])
        price = self.service.extract_booked_price(response)
        (adult,) = price.pop("fareBreakdown")
        self.assertEqual(price, {"total_fare": 102423, "base_fare": 60710, "tax_amount": 41713, "currency": "INR"})
        self.assertEqual((adult["type"], adult["count"], sum(adult["taxes"].values())), ("ADT", 1, 41713), "AIT needs the tax codes")

    def test_our_records_keep_the_pnr_and_the_order_number(self):
        self.assertEqual(_extract_pnrs(ORDER), (PNR, PNR))
        self.assertEqual(verteil.order_reference(ORDER), REFERENCE)
        booking = format_pnr_response("verteil", ORDER)["booking"]
        self.assertEqual([(f["carrier"], f["flightNumber"], f["origin"]) for f in booking["itinerary"]], [("QR", "11", "DOH"), ("QR", "6", "LHR")])
        self.assertEqual(booking["travelers"][0]["name"], "JOHN SMITH")

    def test_the_time_limit(self):
        self.assertEqual(_find_ttl(order(paymentTimeLimit="2099-01-01T10:00:00Z")).isoformat(), "2099-01-01T16:00:00")

    def test_other_passengers_than_searched(self):
        with self.assertRaisesRegex(ValueError, "Search again"):
            self.service._travellers(
                [{"paxRefIds": ["P1", "P2"]}], {"P1": {"ptc": "ADT"}, "P2": {"ptc": "CHD"}}, self.booking("x").passengers)

    def test_a_name_without_english_letters(self):
        with self.assertRaisesRegex(ValueError, "English letters"):
            self.book(first_name="জন")

    def test_no_answer_to_the_booking_is_unknown_but_none_to_the_price_is_not(self):
        with self.assertRaises(SupplierError) as raised:
            self.book(requests.exceptions.ReadTimeout("x"))
        self.assertTrue(is_unknown_outcome(raised.exception))
        flight = self.searched()
        self.answers(requests.exceptions.ReadTimeout("x"))
        with self.assertRaises(SupplierError) as raised:
            self.service.create_pnr(self.booking(flight["id"]))
        self.assertFalse(is_unknown_outcome(raised.exception))

    def test_an_order_without_a_pnr_goes_to_our_staff(self):
        lost = unpaid_order()
        lost["airOrders"][0]["bookingRefs"] = []
        with self.assertRaisesRegex(SupplierError, REFERENCE) as raised:
            self.book(http(lost))
        self.assertTrue(is_unknown_outcome(raised.exception))

    def test_cancel(self):
        self.book(http(unpaid_order()))
        self.answers(http(unpaid_order()), http({"ok": 1}))
        self.service.cancel_itinerary(CancelItineraryRequest(pnr=PNR))
        method, path, sent = self.sent()
        self.assertEqual((method, path, sent["params"]), ("PUT", "orders:cancelOrder", {"ownerCode": "QR", "orderId": "QR1579WDANR00", "channel": "NDC"}))
        self.assertEqual(sent["json"], {"cancelUnpaidOrder": {"orderRefId": "QR1579WDANR00", "ownerCode": "QR"}})


class TicketTest(VerteilCase):
    def setUp(self):
        super().setUp()
        self.saved.return_value = REFERENCE

    def quote(self):
        self.answers(http({"repriceResult": {"totalPrice": ORDER["airOrders"][0]["totalPrice"]}}, flow="flow-9"), http(unpaid_order(), flow="flow-10"))
        return self.service.quote_issue(PNR)

    def issue(self, *answers):
        quote = self.quote()
        self.answers(*answers)
        return self.service.issue_ticket(TicketingRequest(pnr=PNR), quote)

    def test_pays_the_quoted_price(self):
        result = self.issue(http({"ok": 1}), http(ORDER))
        method, path, sent = self.sent(0)
        payment = sent["json"]["paymentFunctions"][0]["paymentProcessingDetails"]
        self.assertEqual((method, path, sent["headers"]["flowid"]), ("PUT", "orders:acceptRepricedOrder", "flow-9"))
        self.assertEqual(payment, {"typeCode": "CA", "amount": {"currencyCode": "INR", "units": "102423"}})
        self.assertEqual(result["TicketDetails"], [{"TicketNumber": "1572141760519", "PassengerName": "SMITH JOHN"}])

    def test_the_quote_knows_what_each_passenger_pays(self):
        quote = self.quote()
        self.assertEqual((quote["base"], quote["tax"]), (60710, 41713))
        self.assertEqual(quote["context"]["passenger_fares"], {"adult": {"count": 1, "base": 60710, "tax": 41713}})
        self.assertEqual(quote["context"]["flow_id"], "flow-9", "the payment follows the quote, not the read after it")

    def test_a_fare_per_passenger_that_does_not_add_up_is_not_used(self):
        held = verteil.order_of(unpaid_order())
        people = {"PAX2": {"ptc": "ADT"}, "PAX3": {"ptc": "ADT"}}
        self.assertEqual(verteil.passenger_rows(held, people)[0]["total"], 102423)
        held["orderItems"][0]["fareDetails"][0]["paxRefIds"] = ["PAX2", "PAX3"]
        self.assertEqual(verteil.passenger_rows(held, people), [])

    def test_no_price_no_ticket(self):
        self.answers(http({"repriceResult": {}}))
        with self.assertRaisesRegex(SupplierError, "no price"):
            self.service.quote_issue(PNR)

    def test_unclear_results_keep_the_money_on_hold(self):
        cases = {"no answer": [requests.exceptions.ReadTimeout("x")], "no ticket listed": [http({"ok": 1}), http(unpaid_order())],
                 "order not readable": [http({"ok": 1}), http({}, 500)],
                 "refused, order not readable": [http({"errors": ["no"]}), http({}, 500)]}
        for name, answers in cases.items():
            with self.subTest(name), self.assertRaises(SupplierError) as raised:
                self.issue(*answers)
            self.assertTrue(is_unknown_outcome(raised.exception), name)

    def test_a_clear_refusal(self):
        with self.assertRaisesRegex(SupplierError, "no credit") as raised:
            self.issue(http({"errors": [{"message": "no credit"}]}), http(unpaid_order()))
        self.assertFalse(is_unknown_outcome(raised.exception))

    def test_refused_but_ticketed(self):
        self.assertEqual(len(self.issue(http({"errors": ["late"]}), http(ORDER))["TicketDetails"]), 1)

    def test_tickets_and_coupons(self):
        ticket, = verteil.order_tickets(ORDER)
        self.assertTrue(ticket["live"])
        self.assertEqual([(c["origin"], c["flight_number"], c["open"]) for c in ticket["coupons"]], [("DOH", "11", True), ("LHR", "6", True)])
        closed = order()
        for coupon in closed["ticketDocInfos"][0]["tickets"][0]["coupons"]:
            coupon["couponStatus"] = "REFUNDED"
        self.assertFalse(verteil.order_tickets(closed)[0]["live"])

    def test_rules_bags_and_view(self):
        rules = format_fare_rules_response("verteil", ORDER)["fare_rules"]
        self.assertEqual([(r["route"], r["refundable"], r["changeable"]) for r in rules], [("DOH-LHR", True, True), ("LHR-DOH", True, True)])
        there = {(p["action"], p["applies"][0]): (p["allowed"], p["amount"]) for p in rules[0]["penalties"]}
        self.assertEqual(len(there), len(rules[0]["penalties"]), "one line per action and stage")
        self.assertEqual(there[("refund", "before_departure")], (True, 19890.0))
        self.assertEqual(there[("refund", "after_departure")][0], False)
        self.assertEqual(there[("refund", "no_show")], (None, 19890.0), "allowed until the flight leaves, not after")
        bags = format_baggage_response("verteil", ORDER)["allowances"]
        self.assertEqual([(b["segments"], b["checked"]["weight_kg"]) for b in bags], [(["DOH-LHR"], 30), (["LHR-DOH"], 30)])
        view = verteil.order_view(PNR, ORDER)
        self.assertEqual([(s["carrier"], s["date"], s["time"]) for s in view["segments"]], [("QR", "2027-08-20", "01:10"), ("QR", "2027-08-26", "08:05")])

    def test_what_is_not_possible_is_refused_before_verteil_is_called(self):
        self.answers()
        for action in ("get_seat_maps", "split_pnr"):
            with self.subTest(action), self.assertRaises(OperationNotSupportedError):
                getattr(self.service, action)()
        self.http.assert_not_called()

    def test_a_pnr_we_do_not_know(self):
        self.saved.return_value = None
        with self.assertRaisesRegex(ValueError, "not booked here"):
            self.service.get_pnr_details(mock.Mock(pnr="ABCDEF"))


class GivingBackTest(VerteilCase):
    def setUp(self):
        super().setUp()
        self.saved.return_value = "SQ/SQ618DRAY7W00"

    def void(self, number, *others, end=None):
        self.answers(http(FAMILY["order"]), http(FAMILY["void_quote"], flow="flow-v"), end or http({"ok": 1}))
        return self.service.void_ticket(VoidTicketRequest(pnr="DRAY7W", ticket_number=number, also_voiding=others))

    def refund(self, quote, tickets=("1572141760519",)):
        self.answers(http(ORDER), http(quote))
        return self.service.quote_refund(RefundQuoteRequest(pnr=PNR, ticket_numbers=list(tickets)))

    def test_one_passenger_is_never_voided_with_the_others(self):
        with self.assertRaisesRegex(ValueError, "Choose all of them"):
            self.void(FAMILY_TICKETS[2])
        self.assertEqual(self.http.call_count, 2, "nothing was sent after the quote")

    def test_all_chosen_tickets_are_voided_together(self):
        result = self.void(*FAMILY_TICKETS)
        method, path, sent = self.sent()
        self.assertEqual(sorted(result["voided_tickets"]), sorted(FAMILY_TICKETS))
        self.assertEqual((method, path, sent["headers"]["flowid"]), ("PUT", "orders:cancelOrder", "flow-v"))
        self.assertEqual(sent["json"]["acceptCancelledOffer"]["offerId"], next(iter(FAMILY["void_quote"]["reshopOffers"])))

    def test_one_ticket_when_the_airline_offers_only_that_one(self):
        quote = copy.deepcopy(FAMILY["void_quote"])
        offer = next(iter(quote["reshopOffers"].values()))
        offer["deleteOrderItems"] = [p for p in offer["deleteOrderItems"] if "PAX4" in p["existingOrderItems"][0]["orderItemRefId"]]
        self.answers(http(FAMILY["order"]), http(quote), http({"ok": 1}))
        result = self.service.void_ticket(VoidTicketRequest(pnr="DRAY7W", ticket_number=FAMILY_TICKETS[2]))
        self.assertEqual((result["voided_tickets"], self.sent()[1]), ([FAMILY_TICKETS[2]], "orders:updateOrderItems"))
        self.assertEqual(self.sent(1)[2]["json"], {"orderItemRefIds": ["SQ618DRAY7W00_AIR-1-2-PAX4--PAX4"]})

    def test_adults_who_share_one_fare_item_are_given_back_together(self):
        order, quote = copy.deepcopy(FAMILY["order"]), copy.deepcopy(FAMILY["void_quote"])
        items = order["airOrders"][0]["orderItems"]
        for item in items[1:]:
            items[0]["fareDetails"] += item["fareDetails"]
        del items[1:]
        for part in next(iter(quote["reshopOffers"].values()))["deleteOrderItems"]:
            part["existingOrderItems"][0]["orderItemRefId"] = items[0]["orderItemId"]

        self.answers(http(order), http(quote))
        with self.assertRaisesRegex(ValueError, FAMILY_TICKETS[1]):
            self.service.void_ticket(VoidTicketRequest(pnr="DRAY7W", ticket_number=FAMILY_TICKETS[0]))
        self.answers(http(order), http(quote), http({"ok": 1}))
        result = self.service.void_ticket(VoidTicketRequest(pnr="DRAY7W", ticket_number=FAMILY_TICKETS[0], also_voiding=FAMILY_TICKETS[1:]))
        self.assertEqual((sorted(result["voided_tickets"]), self.sent()[1]), (sorted(FAMILY_TICKETS), "orders:cancelOrder"))

    def test_a_void_without_an_answer_names_every_ticket(self):
        with self.assertRaises(SupplierError) as raised:
            self.void(*FAMILY_TICKETS, end=requests.exceptions.ReadTimeout("x"))
        self.assertTrue(is_unknown_outcome(raised.exception))
        self.assertEqual(sorted(raised.exception.tickets), sorted(FAMILY_TICKETS))

    def test_a_refund_with_its_penalty(self):
        quote = self.refund(REFUND)
        self.assertEqual((quote["refundable"], quote["amount"], quote["penalty"], quote["currency"]), (True, 90808, 11615, "INR"))
        self.answers(http({"ok": 1}))
        self.service.refund_ticket(mock.Mock(pnr=PNR), quote)
        self.assertEqual(self.sent()[1], "orders:cancelOrder")

    def test_an_older_ticket_is_not_voided(self):
        self.answers(http(ORDER), http(REFUND))
        with self.assertRaisesRegex(SupplierError, "Refund it instead"):
            self.service.void_ticket(VoidTicketRequest(pnr=PNR, ticket_number="1572141760519"))

    def test_the_taxes_come_back_in_full_and_the_cancel_fee_is_taken_from_the_fare(self):
        parts = self.refund(REFUND)["breakdown"]
        self.assertEqual((parts["fare_paid"], parts["tax_paid"]), (60710, 41713))
        self.assertEqual((parts["cancel_fee"], parts["fare_back"], parts["tax_back"]), (11615, 49095, 41713))

    def test_the_charge_of_an_earlier_reissue_is_not_called_a_cancel_fee(self):
        parts = verteil._refund_breakdown(Decimal(37155), Decimal(22290), {"BD": Decimal(10949), "XP": Decimal(5575)})
        self.assertEqual((parts["reissue_charge"], parts["cancel_fee"], parts["tax_back"]), (5575, 9290, 10949))

    def test_a_cancel_fee_above_the_fare_takes_some_of_the_taxes(self):
        parts = verteil._refund_breakdown(Decimal(19187), Decimal(9847), {"BD": Decimal(11318)})
        self.assertEqual((parts["fare_back"], parts["tax_back"], parts["cancel_fee"]), (0, 9847, 9340))

    def test_no_clear_amount_is_no_refund(self):
        unclear = copy.deepcopy(REFUND)
        part = next(iter(unclear["reshopOffers"].values()))["deleteOrderItems"][0]
        del part["priceDifferential"]["diff"]["price"]["dueByAirlineAmount"]
        for answer in (unclear, {"reshopOffers": {}}):
            self.assertFalse(self.refund(answer)["refundable"])

    def test_after_the_last_ticket_the_airline_closes_the_order(self):
        self.answers(*[http(CLOSED, 404) for _ in range(3)])
        self.assertEqual(self.service.issued_tickets("DRAY7W"), [])
        self.assertEqual(self.service.ticket_status("DRAY7W")["tickets"], [])
        self.assertEqual(self.service.cancel_itinerary(CancelItineraryRequest(pnr="DRAY7W"))["status"], "success")

    def test_another_error_is_not_an_empty_order(self):
        self.answers(http({"errors": [{"message": "Order not found"}]}, 404))
        with self.assertRaises(SupplierError):
            self.service.issued_tickets("DRAY7W")


class StagingSearchTest(VerteilCase):
    def test_a_real_offer_with_a_discount(self):
        answer = json.loads((DATA / "verteil_search.json").read_text())
        flight, = format_search_response("verteil", {**answer, "_search_ref": "S"})["flights"]
        self.assertGreater(flight["taxes"], 0)
        self.assertEqual(round(flight["baseFare"] + flight["taxes"], 2), flight["numericPrice"])
        self.assertEqual([row["type"] for row in sorted(flight["fareBreakdown"], key=lambda r: r["type"])], ["ADT", "CHD", "INF"])
        self.assertTrue(all(row["tax"] >= 0 and row["base"] > 0 for row in flight["fareBreakdown"]))
        self.assertRegex(flight["baggageSummary"], r"\d+(KG|PC)")

    def test_an_expired_offer(self):
        answer = search_answer()
        answer["offers"]["OFFER1"]["offerExpirationTimeLimit"] = "2020-01-01T00:00:00Z"
        self.answers(http(answer))
        found = format_search_response("verteil", self.service.search_flights(self.search()))["flights"][0]
        with self.assertRaisesRegex(ValueError, "Search again"):
            self.service._searched_offer(found["id"])


if __name__ == "__main__":
    unittest.main()
