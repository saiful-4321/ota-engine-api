"""The nightly comparison of our tickets with the airline's: which differences are reported, and which never are."""

import datetime
import unittest
from unittest import mock

from sqlalchemy import BigInteger, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from app.helpers.flight import booking_records, ticket_check
from app.models.otadb.AtBooking import AtBooking
from app.models.otadb.AtFlightTicket import AtFlightTicket

NOW = datetime.datetime(2026, 12, 25, 2, 0)
T1, T2 = "1571234567890", "1571234567891"


def theirs(number, live=True, status="Issued"):
    return {"ticket_number": number, "live": live, "status": status, "coupons": []}


class CompareTest(unittest.TestCase):
    config = mock.Mock(pcc="N3SL")
    TICKET_LIST_LAGS = False

    def setUp(self):
        self.bookings, self.answers, self.read, self.unsettled, self.elsewhere = [], {}, [], False, set()
        self.redis = mock.Mock()
        self.asked = set()
        self.redis.set_if_absent = lambda key, *a: not (key in self.asked or self.asked.add(key))
        for target, name, new in [
            (ticket_check, "local_now", lambda: NOW), (ticket_check, "RedisHelper", lambda: self.redis),
            (ticket_check, "resolve_booking_supplier", lambda *a, **k: self), (ticket_check, "write_log", mock.Mock()),
            (ticket_check.records, "recently_ticketed", lambda since, before: self.bookings),
            (ticket_check.records, "known_tickets", lambda numbers: self.elsewhere),
            (ticket_check.outcomes, "is_open", lambda booking_id: self.unsettled),
        ]:
            patcher = mock.patch.object(target, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ticket_status(self, pnr):
        self.read.append(pnr)
        if isinstance(self.answers[pnr], Exception):
            raise self.answers[pnr]
        return self.answers[pnr] if isinstance(self.answers[pnr], dict) else {"tickets": self.answers[pnr]}

    def add(self, pnr, ours, answer, supplier="SABRE", pcc="N3SL"):
        self.bookings.append({"booking_id": len(self.bookings) + 1, "pnr": pnr, "supplier_code": supplier, "supplier_id": 1,
                              "pcc": pcc, "tickets": ours})
        self.answers[pnr] = answer

    def kinds(self, ours, answer):
        self.bookings, self.asked = [], set()
        self.add("AAAAAA", ours, answer)
        return [(d["ticket_number"], d["kind"]) for d in ticket_check.compare()["differences"]]

    def test_the_four_differences(self):
        self.assertEqual(self.kinds({T1: "ISSUED"}, [theirs(T1), theirs(T2)]), [(T2, "not_recorded")])
        for closed in ("VOIDED", "REFUNDED", "EXCHANGED"):
            self.assertEqual(self.kinds({T1: closed}, [theirs(T1)]), [(T1, "still_live")])
        for word in ("Voided", "Refunded", "Exchanged", None):       # None: Travelport
            self.assertEqual(self.kinds({T1: "ISSUED"}, [theirs(T1, False, word)]), [(T1, "not_live")])
        self.assertEqual(self.kinds({T1: "ISSUED"}, []), [(T1, "not_listed")])

    def test_what_is_no_difference(self):
        self.assertEqual(self.kinds({"157-1234567890": "issued"}, [theirs(T1)]), [])
        self.assertEqual(self.kinds({T1: "VOIDED"}, [theirs(T1, False, "Voided")]), [])
        self.assertEqual(self.kinds({T1: "VOIDED"}, []), [])
        self.assertEqual(self.kinds({}, [theirs(T1, False, "Voided")]), [])
        self.assertEqual(self.kinds({T1: "ISSUED"}, [theirs(T1, False, "Used")]), [])
        self.assertEqual(self.kinds({T1: "REISSUE_PENDING"}, []), [])
        self.elsewhere = {T2}
        self.assertEqual(self.kinds({T1: "ISSUED"}, [theirs(T1), theirs(T2)]), [])

    def test_a_list_that_lags_does_not_prove_a_ticket_is_missing(self):
        with mock.patch.object(CompareTest, "TICKET_LIST_LAGS", True):
            self.assertEqual(self.kinds({T1: "ISSUED"}, []), [])
            self.assertEqual(self.kinds({T1: "VOIDED"}, [theirs(T1, True, None)]), [(T1, "still_live")])

    def test_no_clear_answer_is_never_a_difference(self):
        self.add("AAAAAA", {T1: "ISSUED"}, {"tickets": [], "booking": {"errors": [{"type": "SYSTEM_ERROR"}]}})
        self.add("BBBBBB", {T1: "ISSUED"}, RuntimeError("timed out"))
        self.add("CCCCCC", {T1: "ISSUED"}, [], pcc="N3SL")
        self.assertEqual(ticket_check.compare(), {"checked": 2, "failed": 1, "unclear": 1, "skipped": 0, "differences": []})
        self.assertEqual(self.read, ["AAAAAA", "BBBBBB"])        # a supplier that fails is left for the next run

    def test_an_open_case_or_another_office_is_skipped(self):
        self.add("AAAAAA", {T1: "ISSUED"}, [], pcc="OLD1")
        self.assertEqual(ticket_check.compare()["skipped"], 1)
        self.unsettled = True
        self.add("BBBBBB", {T1: "ISSUED"}, [])
        self.assertEqual(ticket_check.compare()["skipped"], 1)
        self.assertEqual(self.read, [])

    def test_each_pnr_once_a_night_and_only_so_many_per_run(self):
        for pnr in ("AAAAAA", "BBBBBB", "CCCCCC"):
            self.add(pnr, {T1: "ISSUED"}, [theirs(T1)])
        self.assertEqual([ticket_check.compare(limit=2)["checked"] for _ in range(3)], [2, 1, 0])


@compiles(BigInteger, "sqlite")
def _integer_id(*args, **kwargs):
    return "INTEGER"


class RecordsTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        AtBooking.metadata.create_all(engine, tables=[t for t in AtBooking.metadata.sorted_tables if t.name.startswith("at_")])
        self.session = sessionmaker(bind=engine, expire_on_commit=False)()
        patcher = mock.patch.object(booking_records, "get_ota_db_session", lambda: iter([self.session]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def add(self, id, pnr, tickets, source="SABRE"):
        self.session.add(AtBooking(id=id, uuid=pnr, code=pnr, booking_reference=pnr, pnr=pnr, primary_pnr=pnr, pnr_code=pnr, gds_source=source,
                                   status="TICKETED", supplier_id=1, user_id=1, journey_type="ONE_WAY", contact_email="a@b.test", contact_phone="1"))
        for number, status, hours_ago in tickets:
            self.session.add(AtFlightTicket(booking_id=id, ticket_number=number, status=status, updated_at=NOW - datetime.timedelta(hours=hours_ago)))
        self.session.commit()

    def test_recent_settled_bookings_with_all_their_tickets(self):
        self.add(1, "AAAAAA", [(T1, "VOIDED", 5), (T2, "ISSUED", 900)])
        self.add(2, "OLDOLD", [("1", "ISSUED", 900)])
        self.add(3, "JUSTNW", [("2", "ISSUED", 0.5), ("3", "ISSUED", 5)])
        self.add(4, "OFFLIN", [("4", "ISSUED", 5)], source="OFFLINE")
        self.add(5, "BBBBBB", [("157-0000000001", "ISSUED", 2)])
        found = booking_records.recently_ticketed(NOW - ticket_check.CHANGED_WITHIN, NOW - ticket_check.SETTLED_AFTER)

        self.assertEqual([b["pnr"] for b in found], ["BBBBBB", "AAAAAA"])
        self.assertEqual(found[1]["tickets"], {T1: "VOIDED", T2: "ISSUED"})
        self.assertEqual(booking_records.known_tickets(["1570000000001", T1, "999"]), {"1570000000001", T1})


if __name__ == "__main__":
    unittest.main()
