"""The airline's time limit: reading it from the PNR in the right time zone, and the job that keeps it up to date."""

import datetime
import unittest
from unittest import mock

from sqlalchemy import BigInteger, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from app.helpers.flight import logger, time_limits
from app.models.otadb.AtBooking import AtBooking
from app.models.otadb.AtBookingPassenger import AtBookingPassenger
from app.models.otadb.AtFlightTicket import AtFlightTicket
from app.utils.flight.deadlines import find_deadlines

NOW = datetime.datetime(2026, 12, 23, 23, 54)          # Dhaka
LIMIT = datetime.datetime(2026, 12, 24, 7, 54)         # 01:54 UTC in Dhaka
REMARK = "ADTK1GBS// TTL FOR AUTO CANX FIXED FOR 24DEC26 AT 0154 GMT"      # as Travelport sent it


class ReadTimeLimitTest(unittest.TestCase):
    def found(self, text):
        return [(d["deadline"], d["time_reference"]) for d in find_deadlines({"value": text}, today=NOW.date())]

    def test_a_remark_in_gmt_is_utc_and_others_are_local(self):
        at = datetime.datetime(2026, 12, 24, 1, 54)
        self.assertEqual(self.found(REMARK), [(at, "UTC")])
        self.assertEqual(self.found("TKT BY 24DEC26 0154Z"), [(at, "UTC")])
        self.assertEqual(self.found("ADTK TKT BY 24DEC26 0154 OTHERWISE WILL BE XXLD"), [(at, "airline local time")])

    def test_a_new_booking_stores_dhaka_time(self):
        with mock.patch.object(logger, "local_now", return_value=NOW):
            self.assertEqual(logger._find_ttl({"Offer": [{"PaymentTimeLimit": "2026-12-24T01:54:00Z"}]}), LIMIT)
            self.assertEqual(logger._find_ttl({"PaymentTimeLimit": "2026-12-24T17:59:00Z", "Comment": [{"value": REMARK}]}), LIMIT)

    def test_a_session_expiry_or_a_past_date_is_not_a_time_limit(self):
        with mock.patch.object(logger, "local_now", return_value=NOW):
            self.assertIsNone(logger._find_ttl({"ExpiryDate": "2026-12-24T17:59:00Z"}))
            self.assertIsNone(logger._find_ttl({"PaymentTimeLimit": "2026-12-20T01:54:00Z"}))
            self.assertIsNone(logger._find_ttl(None))


class FakeRedis:
    def __init__(self):
        self.keys = {}

    def set_if_absent(self, key, value, seconds):
        if key in self.keys:
            return False
        self.keys[key] = seconds
        return True

    def set_data_ttl(self, key, value, ttl_minutes):
        self.keys[key] = ttl_minutes * 60

    def delete_key(self, key):
        self.keys.pop(key, None)


class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.redis, self.bookings, self.answers, self.read = FakeRedis(), [], {}, []
        self.record, self.keep = mock.Mock(), mock.Mock(__name__="keep")
        self.expire, self.release, self.unsettled = mock.Mock(return_value=True), mock.Mock(), False
        for target, name, new in [
            (time_limits, "local_now", lambda: NOW), (time_limits, "RedisHelper", lambda: self.redis),
            (time_limits, "resolve_booking_supplier", lambda *a, **k: self), (time_limits.records, "record_deadline", self.record),
            (time_limits.records, "awaiting_ticket", lambda since: self.bookings), (time_limits.money, "keep_holds_until", self.keep),
            (time_limits.records, "record_hold_expired", self.expire), (time_limits.money, "release_holds", self.release),
            (time_limits.outcomes, "is_open", lambda booking_id: self.unsettled),
            (time_limits, "write_log", mock.Mock()),
        ]:
            patcher = mock.patch.object(target, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    config = mock.Mock(settings={}, country_code="BD", raw_config={}, pcc="N3SL")

    def pnr_view(self, pnr):
        self.read.append(pnr)
        if isinstance(self.answers.get(pnr), Exception):
            raise self.answers[pnr]
        return {"issued_tickets": [], "raw": {}, "passengers": [{}], "segments": [{"status": "HK"}], **self.answers.get(pnr, {})}

    def add(self, pnr, limit=None, supplier="TP", booked_hours_ago=1, pcc="N3SL"):
        self.bookings.append({"booking_id": len(self.bookings) + 1, "pnr": pnr, "supplier_code": supplier, "supplier_id": 1,
                              "ticketing_time_limit": limit, "pcc": pcc,
                              "booked_at": datetime.datetime.utcnow() - datetime.timedelta(hours=booked_hours_ago)})

    def refresh(self, later=False):
        """Only the counts that are not zero. `later`: after the waiting time of the last read."""
        if later:
            self.redis.keys = {k: v for k, v in self.redis.keys.items() if "time_limit_read" not in k}
        return {k: v for k, v in time_limits.refresh().items() if v}

    def test_a_pnr_the_airline_no_longer_has_expires_at_the_second_answer(self):
        gone = {"not found": {"raw": {"errors": [{"type": "BOOKING_NOT_FOUND"}]}, "passengers": [], "segments": []},
                "no flights": {"segments": []}, "cancelled": {"segments": [{"status": "HX"}, {"status": "hx"}]}}
        for name, answer in gone.items():
            with self.subTest(name):
                self.redis.keys, self.bookings = {}, []
                self.expire.reset_mock(), self.release.reset_mock()
                self.add("AAAAAA", booked_hours_ago=200)
                self.answers["AAAAAA"] = answer

                self.assertEqual(self.refresh(), {"checked": 1, "gone": 1})
                self.assertEqual(self.redis.keys["flight:time_limit_read:1"], 1800)      # asked again in 30 minutes
                self.expire.assert_not_called()
                self.assertEqual(self.refresh(later=True), {"checked": 1, "expired": 1})
                self.expire.assert_called_once()
                self.assertEqual(self.release.call_args.args[:2], (1, "expiry"))

    def test_an_unclear_answer_never_expires_a_booking(self):
        unclear = [{"raw": {"errors": [{"type": "SYSTEM_ERROR"}]}, "passengers": [], "segments": []},
                   {"raw": {"errors": [{"type": "SYSTEM_ERROR"}]}, "segments": []},
                   {"raw": {}, "passengers": [], "segments": []},
                   {"segments": [{"status": "HX"}, {"status": "HK"}]},
                   {"segments": [], "issued_tickets": ["157"]}, RuntimeError("Sabre Auth HTTP 403")]
        self.add("AAAAAA")
        for answer in unclear:
            self.answers["AAAAAA"] = answer
            self.refresh(later=True), self.refresh(later=True), self.refresh(later=True)
        self.expire.assert_not_called()

    def test_seen_again_in_between_starts_over(self):
        self.add("AAAAAA")
        for answer in ({"segments": []}, {}, {"segments": []}):
            self.answers["AAAAAA"] = answer
            self.refresh(later=True)
        self.expire.assert_not_called()

    def test_another_office_or_an_unsettled_ticket_is_left_to_a_person(self):
        self.answers = {"AAAAAA": {"segments": []}, "BBBBBB": {"segments": []}}
        self.add("AAAAAA", pcc="OLD1")
        self.refresh(later=True), self.refresh(later=True)
        self.bookings, self.unsettled = [], True
        self.add("BBBBBB")
        self.refresh(later=True), self.refresh(later=True)
        self.expire.assert_not_called()
        self.release.assert_not_called()

    def test_it_saves_the_limit_and_keeps_the_hold_until_then(self):
        self.add("AAAAAA")
        self.answers["AAAAAA"] = {"raw": {"Comment": [{"value": REMARK}]}}

        self.assertEqual(self.refresh(), {"checked": 1, "saved": 1})
        self.record.assert_called_once_with("AAAAAA", LIMIT)
        self.keep.assert_called_once_with(1, LIMIT)
        self.assertEqual(time_limits.refresh()["checked"], 0)       # not again so soon

    def test_a_ticketed_pnr_or_one_without_a_limit_changes_nothing(self):
        self.add("AAAAAA")
        self.add("BBBBBB")
        self.answers["BBBBBB"] = {"issued_tickets": ["157"], "raw": {"value": REMARK}}

        self.assertEqual(time_limits.refresh()["no_limit"], 2)
        self.record.assert_not_called()

    def test_a_supplier_that_fails_is_asked_once(self):
        for pnr, supplier in (("AAAAAA", "SABRE"), ("BBBBBB", "SABRE"), ("CCCCCC", "TP")):
            self.add(pnr, supplier=supplier)
        self.answers["AAAAAA"] = RuntimeError("Sabre Auth HTTP 403")

        self.assertEqual(self.refresh(), {"checked": 2, "no_limit": 1, "failed": 1})
        self.assertEqual(self.read, ["AAAAAA", "CCCCCC"])

    def test_how_often_and_how_many(self):
        hours = lambda n: NOW + datetime.timedelta(hours=n)
        self.add("NEW111")
        self.add("OLD111", booked_hours_ago=30)
        self.add("SOON11", limit=hours(2))
        self.add("LATER1", limit=hours(20))
        self.add("PASSED", limit=hours(-2))
        self.add("LONGPA", limit=hours(-25))

        self.assertEqual(time_limits.refresh(limit=2)["checked"], 2)
        self.assertEqual(time_limits.refresh()["checked"], 3)
        self.assertNotIn("LONGPA", self.read)
        self.assertEqual([s / 3600 for s in self.redis.keys.values()], [0.5, 6, 0.5, 3, 3])


@compiles(BigInteger, "sqlite")
def _integer_id(*args, **kwargs):
    return "INTEGER"       # SQLite numbers only INTEGER keys by itself


class ReissueDateTest(unittest.TestCase):
    def test_a_reissued_ticket_has_dhaka_time_like_every_other_ticket(self):
        engine = create_engine("sqlite://")
        AtBooking.metadata.create_all(engine, tables=[t for t in AtBooking.metadata.sorted_tables if t.name.startswith("at_")])
        session = sessionmaker(bind=engine, expire_on_commit=False)()
        booking = AtBooking(id=1, uuid="b", code="BK-1", booking_reference="R1", pnr="AAAAAA", primary_pnr="AAAAAA", pnr_code="AAAAAA",
                            status="TICKETED", supplier_id=1, user_id=1, journey_type="ONE_WAY", contact_email="a@b.test", contact_phone="1")
        session.add_all([booking, AtBookingPassenger(id=1, booking_id=1, first_name="A", last_name="B"),
                         AtFlightTicket(id=1, booking_id=1, passenger_id=1, ticket_number="1571", status="ISSUED", issued_at=NOW)])
        session.commit()

        with mock.patch.object(logger, "get_ota_db_session", lambda: iter([session])), \
                mock.patch.object(logger, "local_now", return_value=NOW), mock.patch.object(logger, "write_log") as log:
            saved = logger.log_reissue(pnr="AAAAAA", old_ticket_numbers=["1571"], new_tickets=[{"TicketNumber": "1572"}],
                                       new_segments=[], amount=0, currency="BDT")

        self.assertTrue(saved, log.call_args_list)
        old, new = (session.query(AtFlightTicket).filter_by(ticket_number=n).one() for n in ("1571", "1572"))
        self.assertEqual((old.exchanged_at, new.issued_at), (NOW, NOW))


if __name__ == "__main__":
    unittest.main()
