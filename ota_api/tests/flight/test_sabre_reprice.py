"""Re-pricing a Sabre flight: the class asked for, for the whole party (shapes and prices from the sandbox)."""

import unittest
from unittest import mock

from app.helpers.flight.registry import SabreFlightService
from app.models.flight_schemas import FlightPricingRequest
from app.utils.flight.sabre import format_pricing_response

FAMILY = {"Y": [(2, 8524, 1225), (1, 6393, 1025), (1, 853, 196)], "G": [(2, 4824, 1225), (1, 3618, 1025), (1, 483, 196)]}


def offer(name, booking_class, fares, total):
    return {"id": name, "totalPrice": {"amount": str(total), "currencyCode": "BDT"}, "items": [{"fares": [{
        "travelers": [{}] * count,
        "fareTotal": {"equivalentFare": str(base), "taxAmount": str(tax), "amount": str(base + tax), "currencyCode": "BDT"},
        "fareComponents": [{"segmentDetails": [{"bookingClassCode": booking_class}]}],
    } for count, base, tax in fares]}]}


class SabreRepriceTest(unittest.TestCase):
    def reprice(self, booking_class, *offers):
        segment = {"flightNumber": "433", "airline": {"code": "BG"}, "bookingCode": booking_class,
                   "departure": {"date": "2027-01-27", "time": "08:00", "code": "DAC"},
                   "arrival": {"date": "2027-01-27", "time": "09:15", "code": "CXB"}}
        request = FlightPricingRequest(flight_segments=[segment], passengers=[{"passenger_type": "ADT", "quantity": 1}])
        with mock.patch.object(SabreFlightService, "_post", return_value={"offers": list(offers)}):
            return format_pricing_response(SabreFlightService.__new__(SabreFlightService).price_flight(request))["pricing"]

    def test_the_price_is_for_every_traveler(self):
        price = self.reprice("G", offer("1", "G", FAMILY["G"], 17420))
        self.assertEqual((price["total"], price["base"], price["taxes"]), (17420, 13749, 3671))

    def test_the_class_asked_for_wins_over_a_dearer_first_offer(self):
        price = self.reprice("G", offer("1", "Y", FAMILY["Y"], 27965), offer("2", "G", FAMILY["G"], 17420))
        self.assertEqual(price["total"], 17420)
        self.assertEqual([o["offerId"] for o in price["allOffers"]], ["2", "1"])

    def test_a_class_that_is_gone_shows_the_new_price(self):
        self.assertEqual(self.reprice("G", offer("1", "Y", FAMILY["Y"], 27965))["total"], 27965)

    def test_no_offer_has_no_price(self):
        self.assertIsNone(self.reprice("G")["total"])


if __name__ == "__main__":
    unittest.main()
