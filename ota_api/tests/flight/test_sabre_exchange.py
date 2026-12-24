"""What we ask Sabre's Exchange Booking 1.1.0 and how we read it (Sabre's documentation and sample answer)."""

import unittest
from types import SimpleNamespace
from unittest import mock

from app.helpers.flight.registry import SabreFlightService
from app.utils.flight.errors import SupplierError

TICKET = "9974883801756"
OUT = {"itemId": "7", "fromAirportCode": "DAC", "toAirportCode": "CXB", "airlineCode": "BG", "flightNumber": 433,
       "departureDate": "2027-01-27", "departureTime": "08:00:00"}
BACK = {"itemId": "8", "fromAirportCode": "CXB", "toAirportCode": "DAC", "airlineCode": "BG", "flightNumber": 434,
        "departureDate": "2027-01-30", "departureTime": "10:00:00"}
BOOKING = {"flights": [OUT, BACK], "travelers": [{"travelerIndex": 1, "passengerCode": "ADT"}], "flightTickets": [{
    "number": TICKET, "travelerIndex": 1, "ticketStatusName": "Issued", "ticketStatusCode": "TE",
    "flightCoupons": [{"itemId": "7", "couponStatusCode": "I"}, {"itemId": "8", "couponStatusCode": "I"}],
    "payment": {"subtotal": "4824", "taxes": "1225", "total": "6049", "currencyCode": "BDT"}}]}
NEW_BACK = {"flightNumber": "434", "airline": {"code": "BG"}, "bookingCode": "G",
            "departure": {"date": "2027-01-31", "time": "10:00", "code": "CXB"},
            "arrival": {"date": "2027-01-31", "time": "11:15", "code": "DAC"}}
REPLACED = [{"origin": "CXB", "destination": "DAC", "departure_date": "2027-01-30"}]


def halted(**comparison):
    return {"ExchangeBookingRS": {"ApplicationResults": {"status": "Incomplete"},
                                  "ExchangeConfirmation": [{"PriceComparison": comparison}] if comparison else []}}


class SabreExchangeTest(unittest.TestCase):
    def setUp(self):
        self.service = SabreFlightService.__new__(SabreFlightService)
        self.service.pcc = "N3SL"
        self.service._invalidate_token = mock.Mock()

    def quote(self, answer, replaced=None):
        self.service._post = mock.Mock(side_effect=[BOOKING, answer])
        return self.service.quote_exchange(SimpleNamespace(pnr="RTVQJY", original_ticket_number=TICKET,
                                                           new_flight_segments=[NEW_BACK], replaced_segments=replaced))

    def asked(self):
        return self.service._post.call_args.args[1]["ExchangeBookingRQ"]

    def test_the_flights_that_stay_are_named_so_they_stay_on_the_ticket(self):
        self.quote(halted(amountReturned="500.00"), REPLACED)
        self.assertEqual(self.asked()["Cancel"], {"Segment": [{"Number": 2}]})
        self.assertEqual(self.asked()["Itinerary"], {"id": "RTVQJY", "SegmentPricing": {"SegmentSelect": [{"number": 1}]}})

    def test_replacing_every_flight_names_none(self):
        self.quote(halted(amountReturned="500.00"))
        self.assertEqual(self.asked()["Itinerary"], {"id": "RTVQJY"})

    def test_the_price_is_in_the_tickets_currency_when_sabre_names_none(self):
        quote = self.quote(halted(amountReturned="500.00"))
        self.assertEqual((quote["amount"], quote["currency"], quote["residual"]), (500.0, "BDT", None))

    def test_value_given_back_collects_nothing(self):
        quote = self.quote(halted(amountSpecified="-1", amountReturned="-375.21"))
        self.assertEqual((quote["amount"], quote["residual"]["amount"]), (0.0, 375.21))

    def test_no_total_is_no_quote_even_when_the_details_say_even(self):
        answer = halted()
        answer["ExchangeBookingRS"]["PriceQuoteReissue"] = [{"PricedItinerary": {"AirItineraryPricingInfo": {
            "ExchangeDetails": {"CurrencyCode": "BDT", "TransactionInformation": [{"Amount": "0.00", "Text": "EVEN"}]}}}}]
        with self.assertRaises(SupplierError):
            self.quote(answer)


if __name__ == "__main__":
    unittest.main()
