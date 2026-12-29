"""What the fare says about refunds reaches the saved booking, also when the supplier's own price is recorded."""

import unittest
from unittest import mock

from app.helpers.flight import operations
from app.models.flight_schemas import FlightBookingRequest


class BookedRefundableTest(unittest.TestCase):
    def test_refundable_is_kept(self):
        person = {"first_name": "A", "last_name": "B", "passenger_type": "ADT", "gender": "M", "date_of_birth": "1981-10-20"}
        service = mock.Mock(**{"extract_booked_price.return_value": {"total_fare": 100, "currency": "BDT"}})
        for refundable in (True, False):
            request = FlightBookingRequest(flight_segments=[{}], passengers=[person], price_info={"total": 100, "refundable": refundable})
            with mock.patch.object(operations, "supplier_tolerance", return_value=0):
                _, saved = operations._verified_booking_price(service, request, {})
            self.assertIs(saved.price_info["refundable"], refundable)

    def test_the_suppliers_own_passenger_fares_come_first(self):
        person = {"first_name": "A", "last_name": "B", "passenger_type": "ADT", "gender": "M", "date_of_birth": "1981-10-20"}
        ours, theirs = [{"type": "ADT", "total": 100}], [{"type": "ADT", "total": 100, "taxes": {"UT": 20}}]
        for booked, kept in ((theirs, theirs), ([], ours)):
            service = mock.Mock(**{"extract_booked_price.return_value": {"total_fare": 100, "currency": "BDT", "fareBreakdown": booked}})
            request = FlightBookingRequest(flight_segments=[{}], passengers=[person], price_info={"total": 100, "fareBreakdown": ours})
            with mock.patch.object(operations, "supplier_tolerance", return_value=0):
                _, saved = operations._verified_booking_price(service, request, {})
            self.assertEqual(saved.price_info["fareBreakdown"], kept)


if __name__ == "__main__":
    unittest.main()
