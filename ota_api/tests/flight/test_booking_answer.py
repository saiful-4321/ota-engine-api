"""The booking answer names our own booking, so the agent portal can open it."""

import unittest
from types import SimpleNamespace
from unittest import mock

from app.helpers.flight import operations


class BookingAnswerTest(unittest.TestCase):
    def book(self, saved, hold=100, pnr="ABC123"):
        request = SimpleNamespace(customer_price_bdt=None, flight_segments=[], validating_carrier="BG", passengers=[1], price_info={})
        stubs = {
            "require_agency": 5, "resolve_request_service": mock.Mock(supplier_code="S"), "_refuse_unbookable_ndc": None,
            "check_passengers": None, "refuse_closed_trip": None, "pricing_mode": "off", "_booking_hold": (hold, "BDT"),
            "_supplier_id": 1, "format_pnr_response": {"pnr": pnr}, "_refuse_closed_booked_trip": None,
            "record_booking": ({"verified": True}, saved),
            "get_booking_snapshot": {"booking_id": 7, "pricing": None, "booked_fare_bdt": 100}, "write_log": None, "_held_bdt": 100.0,
        }
        with mock.patch.multiple(operations, **{name: mock.Mock(return_value=value) for name, value in stubs.items()}), \
                mock.patch.object(operations.Context, "from_caller", return_value=None), \
                mock.patch("app.helpers.flight.booking_lock.redis_helper"), \
                mock.patch.object(operations, "lost_bookings") as self.lost, \
                mock.patch.object(operations.money, "reserve", return_value="hold-1"), \
                mock.patch.object(operations.money_hooks, "safely") as self.safely:
            return operations.book(request, None, SimpleNamespace(user_id="1"))

    def test_a_saved_booking_gives_its_id(self):
        self.assertEqual(7, self.book(saved=True)["booking_id"])
        self.assertEqual("Attach booking hold", self.safely.call_args.args[0])

    def test_it_does_so_without_a_hold_too(self):
        self.assertEqual(7, self.book(saved=True, hold=0)["booking_id"])
        self.safely.assert_not_called()

    def test_a_pnr_we_could_not_save_goes_to_staff_with_its_hold(self):
        self.assertIsNone(self.book(saved=False)["booking_id"])
        case = self.lost.keep.call_args.kwargs
        self.assertEqual(("ABC123", "hold-1", 5), (case["pnr"], case["reservation"], case["agency_id"]))
        self.safely.assert_not_called()

    def test_without_a_pnr_the_hold_is_released(self):
        self.book(saved=False, pnr=None)
        self.lost.keep.assert_not_called()
        self.assertEqual("Release booking hold", self.safely.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
