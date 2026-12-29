"""The back office shows booking_status before status, so the engine keeps them the same."""

import unittest

from app.helpers.flight.logger import AtBooking      # loads every model a booking refers to


class BookingStatusTest(unittest.TestCase):
    def test_both_change_together(self):
        booking = AtBooking(status="CONFIRMED", booking_status="CONFIRMED")
        booking.status = "TICKETED"
        self.assertEqual(booking.booking_status, "TICKETED")


if __name__ == "__main__":
    unittest.main()
