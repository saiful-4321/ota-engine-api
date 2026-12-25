"""What get_booking_snapshot tells the ticket rules about a booking, read from a real (SQLite) database."""

import unittest
from datetime import datetime
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.models.otadb  # noqa: F401  (registers the tables)
from app.helpers.flight import logger

TABLES = (logger.AtBooking, logger.AtBookingPassenger, logger.AtFlightTicket, logger.AtBookingSegment, logger.AtPricingSnapshot,
          logger.AtTicketCoupon)


class BookingSnapshotTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        logger.AtBooking.metadata.create_all(engine, tables=[model.__table__ for model in TABLES])
        self.db = sessionmaker(bind=engine)()
        patcher = mock.patch.object(logger, "get_ota_db_session", lambda: iter([self.db]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_it_tells_which_tickets_came_from_a_reissue(self):
        self.db.add(logger.AtBooking(id=1, pnr="ABC123", booking_reference="BK1", contact_email="-", contact_phone="-"))
        self.db.add(logger.AtFlightTicket(id=1, booking_id=1, ticket_number="1571234567890", status="EXCHANGED"))
        self.db.add(logger.AtFlightTicket(id=2, booking_id=1, ticket_number="1571234567891", status="ISSUED", original_ticket_id=1))
        self.db.commit()

        found = logger.get_booking_snapshot("ABC123")

        self.assertEqual(found["ticket_statuses"], {"1571234567890": "EXCHANGED", "1571234567891": "ISSUED"})
        self.assertEqual(found["reissued_tickets"], ["1571234567891"])

    def test_it_tells_which_flights_each_live_ticket_covers(self):
        self.db.add(logger.AtBooking(id=1, pnr="ABC123", booking_reference="BK1", contact_email="-", contact_phone="-"))
        self.db.add(logger.AtBookingSegment(id=7, booking_id=1, segment_number=1, origin="DAC", destination="DXB",
                                            carrier_code="EK", flight_number="585",
                                            departure_at=datetime(2027, 1, 10, 10), arrival_at=datetime(2027, 1, 10, 14)))
        for n in (1, 2, 3):
            self.db.add(logger.AtFlightTicket(id=n, booking_id=1, ticket_number=f"157123456789{n}", status="ISSUED"))
        self.db.add(logger.AtTicketCoupon(id=1, ticket_id=1, segment_id=7, coupon_number=1, coupon_status="OPEN",
                                          departure_airport="DAC", arrival_airport="DXB",
                                          departure_time=datetime(2027, 1, 10, 10), carrier="EK", flight_number="585"))
        self.db.add(logger.AtTicketCoupon(id=2, ticket_id=2, segment_id=7, coupon_number=1, coupon_status="USED",
                                          departure_airport="DAC", arrival_airport="DXB",
                                          departure_time=datetime(2027, 1, 10, 10), carrier="EK", flight_number="585"))
        self.db.commit()

        found = logger.get_booking_snapshot("ABC123")["open_flights"]

        self.assertEqual({n: [f["id"] for f in flights] for n, flights in found.items()},
                         {"1571234567891": [7], "1571234567892": []})       # the third has no coupon records


if __name__ == "__main__":
    unittest.main()
