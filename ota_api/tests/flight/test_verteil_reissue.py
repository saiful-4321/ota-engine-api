"""Reissue with Verteil (NDC). data/verteil_reissue.json holds real answers of its staging system: Singapore Airlines, three adults."""

import copy
import json
import unittest
from pathlib import Path

import requests

from app.helpers.finance.hooks import is_unknown_outcome
from app.models.flight_schemas import ExchangeQuoteRequest, ExchangeTicketRequest
from app.utils.flight import verteil_reissue
from app.utils.flight.errors import OperationNotSupportedError, SupplierError
from tests.flight.test_verteil import VerteilCase, http

REAL = json.loads((Path(__file__).parent / "data" / "verteil_reissue.json").read_text())
OLD_TICKETS = ["6182483273324", "6182483273325", "6182483273326"]
NEW_FLIGHT = {"carrier_code": "SQ", "flight_number": "447", "origin": "DAC", "destination": "SIN", "booking_class": "N",
              "departure_at": "2027-08-25 23:55:00", "arrival_at": "2027-08-26 06:00:00"}


def differential(answer):
    return next(iter(answer["reshopOffers"].values()))["addOfferItems"][0]["reshopPrice"]["differential"]


def reissued_order():
    """The order as it looks once the airline has changed it: the new flight and three new tickets."""
    order = copy.deepcopy(REAL["order"])
    order["dataMap"]["datedMarketingSegments"] = copy.deepcopy(REAL["requote"]["dataMap"]["datedMarketingSegments"])
    order["dataMap"]["paxSegments"] = copy.deepcopy(REAL["requote"]["dataMap"]["paxSegments"])
    for info in order["ticketDocInfos"]:
        for ticket in info["tickets"]:
            ticket["ticketNumber"] = ticket["ticketNumber"].replace("61824832733", "61824832799")
    return order


class ReissueTest(VerteilCase):
    def setUp(self):
        super().setUp()
        self.saved.return_value = "SQ/SQ6185CKSZ700"

    def quote(self, flight=NEW_FLIGHT, order=None, requote=None, **more):
        self.answers(http(order or REAL["order"]), http(REAL["reshop"], flow="flow-r"), http(requote or REAL["requote"], flow="flow-q"))
        return self.service.quote_exchange(ExchangeQuoteRequest(pnr="5CKSZ7", original_ticket_number=OLD_TICKETS[0],
                                                                new_flight_segments=[flight], **more))

    def confirm(self, quote, *answers):
        self.answers(*answers)
        return self.service.exchange_ticket(ExchangeTicketRequest(pnr="5CKSZ7", original_ticket_number=OLD_TICKETS[0], quote_id="q",
                                                                  confirmed_amount=quote["amount"]), quote)

    def test_the_price_of_a_new_date(self):
        quote = self.quote()
        self.assertEqual((quote["amount"], quote["currency"], quote["residual"]), (13935.0, "INR", None))
        self.assertEqual(quote["breakdown"], {"fare_difference": 0.0, "tax_difference": 0.0, "change_fee": 13935.0})
        asked = self.sent(1)
        self.assertEqual((asked[0], asked[1], asked[2]["params"]["orderId"]), ("POST", "offers:reshopOrder", "SQ6185CKSZ700"))
        self.assertEqual(asked[2]["json"]["reshopOrderChoice"]["serviceOrder"]["addOfferItem"]["flightRequest"], {
            "originDestinationsCriteria": {"originDestCriteria": [
                {"depDate": "2027-08-25", "originStationCode": "DAC", "destStationCode": "SIN"}]}})
        chosen = self.sent(2)[2]
        self.assertEqual((self.sent(2)[1], chosen["headers"]["flowid"]), ("offers:requoteOrder", "flow-r"))
        self.assertEqual(sorted(chosen["json"]["selected_offers"][0]["selectedOfferItems"][0]["paxRefIds"]), ["PAX2", "PAX3", "PAX4"])
        self.assertEqual(sorted(chosen["json"]["passengers"]), ["PAX2", "PAX3", "PAX4"])
        self.assertEqual(sorted(chosen["json"]["augmentations"]), sorted(chosen["json"]["selected_offers"][0]["augRefIds"]))

    def test_the_booking_class_chosen_is_the_one_priced(self):
        self.quote({**NEW_FLIGHT, "booking_class": "W"})
        self.assertTrue(self.sent(2)[2]["json"]["selected_offers"][0]["offerRefId"].endswith("-2"))
        for other in ({"booking_class": "K"}, {"flight_number": "449"}, {"departure_at": "2027-08-24 23:55:00"}):
            with self.subTest(other), self.assertRaisesRegex(ValueError, "Choose another flight"):
                self.quote({**NEW_FLIGHT, **other})

    def test_an_amount_that_is_not_clear_is_refused(self):
        answer = copy.deepcopy(REAL["requote"])
        del differential(answer)["diff"]["price"]["dueToAirlineAmount"]
        with self.assertRaisesRegex(ValueError, "no clear price"):
            self.quote(requote=answer)

    def test_a_cheaper_fare_gives_value_back(self):
        answer = copy.deepcopy(REAL["requote"])
        price = differential(answer)["diff"]["price"]
        price["dueToAirlineAmount"], price["dueByAirlineAmount"] = {"currencyCode": "INR"}, {"currencyCode": "INR", "units": "500"}
        quote = self.quote(requote=answer)
        self.assertEqual((quote["amount"], quote["residual"]["amount"], quote["residual"]["refundable_source"]), (0.0, 500.0, "assumed"))
        self.assertEqual(quote["breakdown"], {}, "the parts do not fit the amount, so none are shown")
        self.confirm(quote, http({"ok": 1}), http(reissued_order()))
        self.assertNotIn("paymentFunctions", self.sent(0)[2]["json"])

    def test_the_airline_changes_and_pays_at_the_quoted_price(self):
        result = self.confirm(self.quote(), http({"ok": 1}), http(reissued_order()))
        method, path, sent = self.sent(0)
        self.assertEqual((method, path, sent["headers"]["flowid"]), ("PUT", "orders:updateOrderItems", "flow-q"))
        self.assertEqual(sent["json"]["paymentFunctions"][0]["paymentProcessingDetails"],
                         {"typeCode": "CA", "amount": {"currencyCode": "INR", "units": "13935"}})
        self.assertEqual(result["exchanged_tickets"], OLD_TICKETS)
        self.assertEqual([t["TicketNumber"] for t in result["TicketDetails"]], ["6182483279924", "6182483279925", "6182483279926"])

    def test_what_is_known_after_each_kind_of_failure(self):
        cases = {"switched off": ([http({}, 404)], False), "no answer": ([requests.exceptions.ReadTimeout("x")], True),
                 "server error": ([http({}, 502)], True), "no new ticket": ([http({"ok": 1}), http(REAL["order"])], True),
                 "order not readable": ([http({"ok": 1}), http({}, 503)], True),
                 "refused": ([http({"errors": [{"message": "Offer expired"}]}, 400)], False)}
        for name, (answers, unknown) in cases.items():
            quote = self.quote()
            with self.subTest(name), self.assertRaises((SupplierError, OperationNotSupportedError)) as raised:
                self.confirm(quote, *answers)
            self.assertEqual(is_unknown_outcome(raised.exception), unknown, name)

    def test_whether_the_new_flights_are_on_the_order(self):
        self.answers(http(REAL["order"]), http(reissued_order()), http({}, 503))
        self.assertEqual([self.service.flights_on_pnr("5CKSZ7", [NEW_FLIGHT]) for _ in range(3)], [False, True, None])


class FlightsAskedForTest(unittest.TestCase):
    @staticmethod
    def flight(origin, destination, leaves, lands, number="1"):
        return {"carrier": "QR", "number": number, "origin": origin, "destination": destination, "departure_date": leaves[:10],
                "departure_time": leaves[11:], "arrival_date": lands[:10], "arrival_time": lands[11:]}

    def asked(self, *flights):
        request = verteil_reissue.reshop_request(list(flights), 5)["reshopOrderChoice"]["serviceOrder"]["addOfferItem"]
        return [(j["originStationCode"], j["destStationCode"], j["depDate"])
                for j in request["flightRequest"]["originDestinationsCriteria"]["originDestCriteria"]]

    def test_a_connection_is_one_journey_and_a_return_is_another(self):
        out = [self.flight("DAC", "DOH", "2027-08-01T04:00", "2027-08-01T07:00"), self.flight("DOH", "LHR", "2027-08-01T09:00", "2027-08-01T14:00")]
        back = [self.flight("LHR", "DOH", "2027-08-02T08:00", "2027-08-02T16:00"), self.flight("DOH", "DAC", "2027-08-02T19:00", "2027-08-03T03:00")]
        self.assertEqual(self.asked(*back, *out)[0], ("DAC", "LHR", "2027-08-01"))
        self.assertEqual(self.asked(*out, self.flight("LHR", "DAC", "2027-08-01T20:00", "2027-08-02T08:00")),
                         [("DAC", "LHR", "2027-08-01"), ("LHR", "DAC", "2027-08-01")])

    def test_the_flights_that_stay_are_asked_for_again(self):
        booked = [self.flight("DAC", "SIN", "2027-08-01T04:00", "2027-08-01T10:00"), self.flight("SIN", "DAC", "2027-08-09T04:00", "2027-08-09T07:00", "2")]
        replaced = [{"origin": "DAC", "destination": "SIN", "departure_date": "2027-08-01"}]
        self.assertEqual([f["number"] for f in verteil_reissue.kept_flights(booked, replaced)], ["2"])
        self.assertEqual(verteil_reissue.kept_flights(booked, None), [])
        with self.assertRaisesRegex(ValueError, "does not show"):
            verteil_reissue.kept_flights(booked, [{**replaced[0], "departure_date": "2027-08-05"}])


if __name__ == "__main__":
    unittest.main()
