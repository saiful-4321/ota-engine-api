"""Which passenger gets which ticket number in our records, read back from a real (SQLite) database."""

import unittest
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.models.otadb  # noqa: F401  (registers the tables)
from app.helpers.flight import logger

TABLES = (logger.AtBooking, logger.AtBookingPassenger, logger.AtFlightTicket, logger.AtBookingSegment,
          logger.AtPricingSnapshot, logger.AtTicketCoupon, logger.AtAuditEvent, logger.AtBookingStatusHistory)
RAHIM, KARIM = "1571234567890", "1571234567891"


class LogTicketTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        logger.AtBooking.metadata.create_all(engine, tables=[model.__table__ for model in TABLES])
        self.db = sessionmaker(bind=engine)()
        self.db.add(logger.AtBooking(id=1, pnr="ABC123", booking_reference="BK1", contact_email="-", contact_phone="-"))
        for number, name in ((1, "RAHIM"), (2, "KARIM")):
            self.db.add(logger.AtBookingPassenger(id=number, booking_id=1, first_name=name, last_name="UDDIN"))
        self.db.commit()
        patcher = mock.patch.object(logger, "get_ota_db_session", lambda: iter([self.db]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def log(self, *tickets):
        """tickets: (number, passenger name)"""
        details = [{"TicketNumber": number, "PassengerName": name} for number, name in tickets]
        self.assertTrue(logger.log_ticket(SimpleNamespace(pnr="ABC123", validating_carrier="BG"),
                                          {"status": "Success", "AirTicketRS": {"TicketDetails": details}}, "SABRE"))
        return {t.passenger_id: t.ticket_number for t in self.db.query(logger.AtFlightTicket).all()}

    def test_only_the_named_passenger_gets_the_ticket(self):
        self.assertEqual(self.log((KARIM, "UDDIN/KARIM MR")), {2: KARIM})

    def test_the_missing_ticket_is_added_and_the_first_stays(self):
        self.log((KARIM, "UDDIN/KARIM MR"))
        self.assertEqual(self.log((KARIM, ""), (RAHIM, "")), {1: RAHIM, 2: KARIM})
        self.assertEqual(self.log((KARIM, ""), (RAHIM, "")), {1: RAHIM, 2: KARIM})

    def test_a_ticket_without_a_name_takes_the_passenger_who_is_left(self):
        self.assertEqual(self.log((KARIM, ""), (RAHIM, "UDDIN/RAHIM MR")), {1: RAHIM, 2: KARIM})

    def test_each_ticket_is_saved_with_its_passengers_fare(self):
        self.db.get(logger.AtBookingPassenger, 2).type = "INF"
        self.db.commit()
        details = [{"TicketNumber": RAHIM, "PassengerName": ""}, {"TicketNumber": KARIM, "PassengerName": ""}]
        logger.log_ticket(SimpleNamespace(pnr="ABC123", validating_carrier="BG"),
                          {"status": "Success", "AirTicketRS": {"TicketDetails": details}}, "SABRE",
                          fares={"adult": {"base": "35000", "tax": "5000"}, "infant": {"base": "3500", "tax": "500"}})
        saved = {t.ticket_number: (t.base_fare, t.tax_amount, t.total_amount)
                 for t in self.db.query(logger.AtFlightTicket).all()}
        self.assertEqual(saved, {RAHIM: (35000, 5000, 40000), KARIM: (3500, 500, 4000)})


if __name__ == "__main__":
    unittest.main()
