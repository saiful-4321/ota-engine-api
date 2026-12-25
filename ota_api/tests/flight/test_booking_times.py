"""Booking records are written in Dhaka time, the time zone the back office shows them in."""

import datetime
import glob
import unittest
from types import SimpleNamespace

from app.helpers.flight.changes import _deadline_info
from app.models.otadb.AtBooking import AtBooking
from app.utils.clock import local_now, to_utc


class BookingTimesTest(unittest.TestCase):
    def test_a_new_booking_gets_dhaka_time(self):
        written = AtBooking.__table__.c.created_at.default.arg(None)
        self.assertLess(abs(written - (datetime.datetime.utcnow() + datetime.timedelta(hours=6))), datetime.timedelta(seconds=5))

    def test_no_booking_table_writes_utc(self):
        for path in glob.glob("app/models/otadb/At*.py"):
            with open(path) as f:
                self.assertNotIn("utcnow", f.read(), path)

    def test_the_hold_runs_from_the_booking_time(self):
        booked = local_now()
        svc = SimpleNamespace(config=SimpleNamespace(settings={}, country_code="BD", raw_config={"hold_time_limit": "60 minutes"}))
        info = _deadline_info(svc, {"raw": {}}, booked)
        self.assertEqual(info["hold_deadline"], booked + datetime.timedelta(hours=1))
        self.assertEqual(to_utc(booked), booked - datetime.timedelta(hours=6))


if __name__ == "__main__":
    unittest.main()
