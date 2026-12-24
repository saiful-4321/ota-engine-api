"""When a booking's seats are gone its flights say so, read back from a real (SQLite) database."""

import datetime
import unittest
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.models.otadb  # noqa: F401  (registers the tables)
from app.helpers.flight import booking_records, logger

TABLES = (logger.AtBooking, logger.AtFlightTicket, logger.AtBookingSegment, logger.AtAuditEvent, logger.AtBookingStatusHistory)
MORNING = datetime.datetime(2027, 1, 27, 8, 0)


class CancelledFlightsTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        logger.AtBooking.metadata.create_all(engine, tables=[model.__table__ for model in TABLES])
        self.db = sessionmaker(bind=engine)()
        self.db.add(logger.AtBooking(id=1, pnr="SBVVHW", booking_reference="BK1", contact_email="-", contact_phone="-", status="TICKETED"))
        for number, status in ((1, "EXCHANGED"), (2, "CONFIRMED")):
            self.db.add(logger.AtBookingSegment(id=number, booking_id=1, segment_number=number, carrier_code="BG", flight_number="433",
                                                origin="DAC", destination="CXB", departure_at=MORNING, arrival_at=MORNING,
                                                segment_status=status, status="HK"))
        self.db.commit()
        for module in (logger, booking_records):
            patcher = mock.patch.object(module, "get_ota_db_session", lambda: iter([self.db]))
            patcher.start()
            self.addCleanup(patcher.stop)

    def flights(self):
        return [(s.segment_status, s.status) for s in self.db.query(logger.AtBookingSegment).order_by(logger.AtBookingSegment.id)]

    def test_a_cancelled_booking_has_cancelled_flights(self):
        self.assertTrue(logger.log_ticket_status_change("SBVVHW", [], "CANCELLED", "CANCEL", booking_status="CANCELLED"))
        self.assertEqual(self.flights(), [("EXCHANGED", "HK"), ("CANCELLED", "HK")])

    def test_an_expired_booking_has_cancelled_flights(self):
        self.assertTrue(booking_records.record_hold_expired("SBVVHW", None, "Gone at the airline"))
        self.assertEqual(self.flights(), [("EXCHANGED", "HK"), ("CANCELLED", "HK")])

    def test_a_void_that_keeps_the_seats_leaves_the_flights(self):
        self.assertTrue(logger.log_ticket_status_change("SBVVHW", [], "VOIDED", "VOID", booking_status="VOIDED"))
        self.assertEqual(self.flights(), [("EXCHANGED", "HK"), ("CONFIRMED", "HK")])


if __name__ == "__main__":
    unittest.main()
