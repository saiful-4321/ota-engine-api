"""Finding flights the airline changed or cancelled: what counts as a change, and what never does."""

import datetime
import unittest
from unittest import mock

from sqlalchemy import BigInteger, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from app.helpers.flight import booking_records, schedule_check
from app.models.otadb.AtBooking import AtBooking
from app.models.otadb.AtBookingSegment import AtBookingSegment
from app.models.otadb.AtFlightTicket import AtFlightTicket
from app.services.sabre_service import SabreFlightService
from app.services.travelport_service import _minutes, _reservation_view

NOW = datetime.datetime(2026, 12, 25, 12, 0)


def at(text):
    return datetime.datetime.fromisoformat(text)


def ours(id, route, number, departure, arrival, carrier="EK"):
    return {"segment_id": id, "origin": route[:3], "destination": route[3:], "carrier": carrier, "flight_number": number,
            "departure": at(departure), "arrival": at(arrival), "duration_minutes": 300}


def theirs(route, number, departure, arrival, status="HK", carrier="EK"):
    return {"origin": route[:3], "destination": route[3:], "carrier": carrier, "flight_number": number, "status": status,
            "date": departure[:10], "time": departure[11:] + ":00", "arrival_date": arrival[:10], "arrival_time": arrival[11:] + ":00",
            "duration_minutes": 310}


DXB = ours(1, "DACDXB", "585", "2027-01-10T10:00", "2027-01-10T14:00")
LHR = ours(2, "DXBLHR", "3", "2027-01-10T16:00", "2027-01-10T20:00")
DXB_NOW, LHR_NOW = theirs("DACDXB", "585", "2027-01-10T10:00", "2027-01-10T14:00"), theirs("DXBLHR", "003", "2027-01-10T16:00", "2027-01-10T20:00")


class CompareTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(schedule_check, "local_now", lambda: NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def found(self, airline, mine=(DXB, LHR)):
        return [(c["kind"], c["segment_id"], (c["new"] or {}).get("departure")) for c in schedule_check.compare(list(mine), airline)]

    def test_the_same_flights_are_no_change(self):
        self.assertEqual(self.found([DXB_NOW, LHR_NOW]), [])
        self.assertEqual(self.found([LHR_NOW, DXB_NOW, theirs("LHRJFK", "1", "2027-02-01T10:00", "2027-02-01T18:00")]), [])

    def test_a_new_time_date_or_number(self):
        later = theirs("DACDXB", "585", "2027-01-10T11:40", "2027-01-10T15:40", "TK")
        self.assertEqual(self.found([later, LHR_NOW]), [("changed", 1, "2027-01-10 11:40:00")])
        next_day = theirs("DACDXB", "585", "2027-01-11T10:00", "2027-01-11T14:00", "TK")
        self.assertEqual(self.found([next_day, LHR_NOW]), [("changed", 1, "2027-01-11 10:00:00")])
        renumbered = theirs("DACDXB", "587", "2027-01-10T10:00", "2027-01-10T14:00")
        self.assertEqual(self.found([renumbered, LHR_NOW]), [("changed", 1, "2027-01-10 10:00:00")])
        lands_later = theirs("DACDXB", "585", "2027-01-10T10:00", "2027-01-10T14:20")
        change = schedule_check.compare([DXB], [lands_later])[0]
        self.assertEqual((change["old"]["arrival"], change["new"]["arrival"], change["new"]["duration_minutes"]),
                         ("2027-01-10 14:00:00", "2027-01-10 14:20:00", 310))

    def test_the_old_line_kept_next_to_the_new_one_is_ignored(self):
        old, new = {**DXB_NOW, "status": "UN"}, theirs("DACDXB", "587", "2027-01-10T18:00", "2027-01-10T22:00", "TK")
        self.assertEqual(self.found([old, new, LHR_NOW]), [("changed", 1, "2027-01-10 18:00:00")])

    def test_a_cancelled_flight_names_what_is_there_instead(self):
        for airline in ([LHR_NOW], [{**DXB_NOW, "status": "HX"}, LHR_NOW]):
            self.assertEqual(self.found(airline), [("cancelled", 1, None)])
        via = theirs("DACDOH", "639", "2027-01-10T09:00", "2027-01-10T12:00", carrier="QR")
        self.assertEqual(schedule_check.compare([DXB], [via])[0]["other_flights"][0]["destination"], "DOH")

    def test_two_flights_on_one_route_are_not_mixed_up(self):
        back = ours(3, "DACDXB", "587", "2027-01-11T10:00", "2027-01-11T14:00")
        moved = theirs("DACDXB", "587", "2027-01-10T12:00", "2027-01-10T16:00")
        self.assertEqual(self.found([moved, DXB_NOW], [DXB, back]), [("changed", 3, "2027-01-10 12:00:00")])

    def test_one_of_two_same_flights_cancelled_does_not_touch_the_other(self):
        again = ours(3, "DACDXB", "585", "2027-01-12T10:00", "2027-01-12T14:00")
        still = theirs("DACDXB", "585", "2027-01-12T10:00", "2027-01-12T14:00")
        self.assertEqual(self.found([still], [DXB, again]), [("cancelled", 1, None)])
        self.assertEqual(self.found([{**still, "flight_number": "587", "carrier": "ek"}], [DXB, {**again, "flight_number": "589"}]),
                         [("changed", 3, "2027-01-12 10:00:00"), ("cancelled", 1, None)])
        self.assertEqual(self.found([{**still, "flight_number": "587"}, DXB_NOW], [DXB, again]), [("changed", 3, "2027-01-12 10:00:00")])

    def test_a_flight_about_to_leave_is_not_called_gone(self):
        leaving = ours(4, "DACDXB", "585", "2026-12-25T15:00", "2026-12-25T19:00")
        self.assertEqual(self.found([], [leaving]), [])

    def test_an_answer_without_times_changes_nothing_but_the_missing_flight(self):
        self.assertEqual(self.found([{**DXB_NOW, "arrival_date": None}, LHR_NOW]), [])


class FakeRedis:
    def __init__(self):
        self.keys = {}

    def set_if_absent(self, key, value, seconds):
        return not (key in self.keys or self.keys.update({key: seconds}))

    def delete_key(self, key):
        self.keys.pop(key, None)

    def set_data_ttl(self, key, value, ttl_minutes):
        self.keys[key] = ttl_minutes * 60


class CheckTest(unittest.TestCase):
    config = mock.Mock(pcc="N3SL")

    def setUp(self):
        self.redis, self.bookings, self.answers, self.read, self.unsettled = FakeRedis(), [], {}, [], False
        for target, name, new in [
            (schedule_check, "local_now", lambda: NOW), (schedule_check, "RedisHelper", lambda: self.redis),
            (schedule_check, "resolve_booking_supplier", lambda *a, **k: self), (schedule_check, "write_log", mock.Mock()),
            (schedule_check.records, "ticketed_and_ahead", lambda now: self.bookings),
            (schedule_check.outcomes, "is_open", lambda booking_id: self.unsettled),
        ]:
            patcher = mock.patch.object(target, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def pnr_view(self, pnr):
        self.read.append(pnr)
        if isinstance(self.answers[pnr], Exception):
            raise self.answers[pnr]
        return {"raw": {}, "passengers": [{}], **self.answers[pnr]}

    def add(self, pnr, answer, segments=(DXB, LHR), supplier="SABRE", pcc="N3SL"):
        self.bookings.append({"booking_id": len(self.bookings) + 1, "pnr": pnr, "supplier_code": supplier, "supplier_id": 1,
                              "pcc": pcc, "segments": list(segments)})
        self.answers[pnr] = answer

    def next_look(self):
        self.redis.keys = {k: v for k, v in self.redis.keys.items() if "schedule_read" not in k}
        return [c["kind"] for c in schedule_check.check()["changes"]]

    def test_a_flight_is_gone_only_at_the_second_answer_but_a_change_at_once(self):
        moved = theirs("DACDXB", "585", "2027-01-10T11:40", "2027-01-10T15:40")
        self.add("AAAAAA", {"segments": [moved]})
        self.assertEqual(self.next_look(), ["changed"])
        self.assertEqual(self.redis.keys["flight:schedule_read:1"], 1800)
        self.assertEqual(self.next_look(), ["changed", "cancelled"])

    def test_two_misses_count_only_in_a_row_and_for_the_same_flight(self):
        self.add("AAAAAA", {})
        looks = [([LHR_NOW], []), ([DXB_NOW, LHR_NOW], []), ([LHR_NOW], []), ([DXB_NOW], []), ([DXB_NOW], ["cancelled"])]
        for flights, reported in looks:
            self.answers["AAAAAA"] = {"segments": flights}
            self.assertEqual(self.next_look(), reported)

    def test_after_a_failure_it_asks_again_soon(self):
        self.add("AAAAAA", RuntimeError("timed out"))
        self.next_look()
        self.assertEqual(self.redis.keys["flight:schedule_read:1"], 1800)

    def test_no_clear_answer_is_never_a_change(self):
        self.add("AAAAAA", {"segments": [], "raw": {"errors": [{"type": "SYSTEM_ERROR"}]}})
        self.add("BBBBBB", {"segments": [], "passengers": []})
        self.add("CCCCCC", {"segments": []}, pcc="OLD1")
        self.add("DDDDDD", RuntimeError("timed out"))
        self.add("EEEEEE", {"segments": []})
        self.assertEqual(schedule_check.check(), {"checked": 4, "failed": 1, "unclear": 2, "skipped": 1, "changes": []})
        self.assertEqual(self.read, ["AAAAAA", "BBBBBB", "DDDDDD"])

    def test_an_unsettled_booking_is_skipped(self):
        self.unsettled = True
        self.add("AAAAAA", {"segments": []})
        self.assertEqual(schedule_check.check()["skipped"], 1)

    def test_a_flight_soon_is_read_more_often(self):
        self.add("AAAAAA", {"segments": [DXB_NOW, LHR_NOW]})
        self.add("BBBBBB", {"segments": []}, [ours(5, "DACDXB", "585", "2026-12-26T10:00", "2026-12-26T14:00")])
        self.add("CCCCCC", {"segments": []})
        self.assertEqual(schedule_check.check(limit=1)["checked"], 1)
        schedule_check.check(limit=1)
        self.assertEqual((self.redis.keys["flight:schedule_read:1"] / 3600, len(self.read)), (22, 2))
        self.assertIn("flight:schedule_gone:5", self.redis.keys)


class SupplierViewTest(unittest.TestCase):
    """The shapes as Sabre and Travelport really sent them."""

    def test_sabre(self):
        svc = SabreFlightService.__new__(SabreFlightService)
        svc.get_pnr_details = lambda request: {"travelers": [{}], "flights": [{
            "flightNumber": 251, "airlineCode": "GF", "fromAirportCode": "DAC", "toAirportCode": "BAH", "departureDate": "2026-12-31",
            "departureTime": "09:50:00", "arrivalDate": "2026-12-31", "arrivalTime": "13:15:00", "flightStatusCode": "HK", "durationInMinutes": 385}]}
        self.assert_flight(svc.pnr_view("AAAAAA"), "GF", "251", "2026-12-31 09:50", "2026-12-31 13:15", 385)

    def test_travelport(self):
        flight = {"duration": "PT6H35M", "carrier": "BS", "number": "341", "Departure": {"location": "DAC", "date": "2026-12-31", "time": "15:00:00"},
                  "Arrival": {"location": "DXB", "date": "2026-12-31", "time": "20:45:00"}}
        view = _reservation_view("AAAAAA", {"Traveler": [{}], "Offer": [{"Product": [{"FlightSegment": [{"Flight": flight}]}]}]}, {}, [])
        self.assert_flight(view, "BS", "341", "2026-12-31 15:00", "2026-12-31 20:45", 395)
        self.assertEqual([_minutes(d) for d in ("PT55M", "P1DT2H", None, "x")], [55, 1560, None, None])

    def assert_flight(self, view, carrier, number, departure, arrival, minutes):
        f = schedule_check._flight(view["segments"][0])
        self.assertEqual((f["carrier"], f["flight_number"], str(f["departure"])[:16], str(f["arrival"])[:16], f["duration_minutes"]),
                         (carrier, number, departure, arrival, minutes))


@compiles(BigInteger, "sqlite")
def _integer_id(*args, **kwargs):
    return "INTEGER"


class RecordsTest(unittest.TestCase):
    def test_ticketed_bookings_with_a_flight_ahead_the_soonest_first(self):
        engine = create_engine("sqlite://")
        AtBooking.metadata.create_all(engine, tables=[t for t in AtBooking.metadata.sorted_tables if t.name.startswith("at_")])
        session = sessionmaker(bind=engine, expire_on_commit=False)()

        def add(id, pnr, days, ticket="ISSUED", source="SABRE", status="CONFIRMED"):
            session.add(AtBooking(id=id, uuid=pnr, code=pnr, booking_reference=pnr, pnr=pnr, primary_pnr=pnr, pnr_code=pnr, gds_source=source, status="TICKETED",
                                  supplier_id=1, user_id=1, journey_type="ONE_WAY", contact_email="a@b.test", contact_phone="1"))
            for n, day in enumerate(days):
                when = NOW + datetime.timedelta(days=day)
                session.add(AtBookingSegment(booking_id=id, segment_number=n + 1, carrier_code="EK", flight_number="0585", origin="DAC", destination="DXB",
                                             departure_at=when, arrival_at=when, segment_status=status, status="HK"))
            session.add(AtFlightTicket(booking_id=id, ticket_number=f"157{id}", status=ticket))
        add(1, "LATER1", [-1, 9])
        add(2, "SOONER", [2])
        add(3, "FLOWN1", [-3])
        add(8, "NEWYRK", [-0.5])        # New York is 11 hours behind: it has not left yet
        add(4, "VOIDED", [2], ticket="VOIDED")
        add(5, "OFFLIN", [2], source="OFFLINE")
        add(6, "CANCEL", [2], status="CANCELLED")
        add(7, "REISSU", [2], ticket="REISSUE_PENDING")
        session.commit()
        with mock.patch.object(booking_records, "get_ota_db_session", lambda: iter([session])):
            found = booking_records.ticketed_and_ahead(NOW)

        self.assertEqual([(b["pnr"], len(b["segments"])) for b in found], [("NEWYRK", 1), ("SOONER", 1), ("LATER1", 1)])
        self.assertEqual((found[1]["segments"][0]["carrier"], found[1]["segments"][0]["flight_number"]), ("EK", "585"))


if __name__ == "__main__":
    unittest.main()
