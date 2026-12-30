"""A booking whose answer was lost: the hold stays, and staff save the PNR they find or say there is none."""

import datetime
import json
from types import SimpleNamespace
from unittest import mock

from app.helpers.finance import booking as money
from app.helpers.flight import lost_bookings, operations, outcomes
from app.models.flight_schemas import FlightBookingRequest, PNRDetailsRequest
from app.utils.flight.errors import BookingBusyError, SupplierError

from tests.finance.finance_db import NET, FinanceTestCase

DEPOSIT = 200000
FLIGHT = {"airline": "BG", "flightNumber": "0435", "origin": "DAC", "destination": "CXB",
          "departureDate": "2027-01-25", "departureTime": "10:00"}


def passenger(first="KARIM", last="RAHMAN", kind="ADT", born="1990-01-01"):
    return {"first_name": first, "last_name": last, "passenger_type": kind, "gender": "M", "date_of_birth": born,
            "document_number": "A0123456", "document_expiry": "2035-01-01"}


def asked(*people):
    return FlightBookingRequest(flight_segments=[FLIGHT], passengers=list(people) or [passenger()],
                                price_info={"total_fare": NET, "currency": "BDT"})


def sabre_pnr(number=435, date="2027-01-25", people=(("KARIM MR", "RAHMAN"),)):
    return {"bookingId": "FOUND1", "travelers": [{"givenName": g, "surname": s} for g, s in people],
            "flights": [{"flightNumber": number, "airlineCode": "BG", "fromAirportCode": "DAC", "toAirportCode": "CXB",
                         "departureDate": date, "departureTime": "10:00:00"}]}


def travelport_pnr():
    return {"ReservationResponse": {"Reservation": {
        "Receipt": [{"Confirmation": {"Locator": {"value": "FOUND1", "source": "1G"}}}],
        "Traveler": [{"PersonName": {"Given": "KARIM", "Surname": "RAHMAN"}}],
        "Offer": [{"Product": [{"FlightSegment": [{"Flight": {
            "number": "435", "carrier": "BG", "Departure": {"location": "DAC", "date": "2027-01-25"},
            "Arrival": {"location": "CXB"}}}]}]}]}}}


class LostBookingTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=DEPOSIT)
        self.supplier = SimpleNamespace(supplier_code="SABRE-BD", integration_provider="sabre", create_pnr=mock.Mock())
        for target, name, value in ((lost_bookings, "write_log", mock.Mock()), (outcomes, "write_log", mock.Mock()),
                                    (outcomes, "service_of", lambda row: self.supplier)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        redis = mock.patch("app.helpers.flight.booking_lock.redis_helper")
        redis.start().set_if_absent.return_value = True
        self.addCleanup(redis.stop)

    def book(self, error, request=None):
        """The whole booking workflow, with the supplier failing on the PNR call."""
        self.supplier.create_pnr.side_effect = error
        stubs = {"require_agency": self.agency_id, "resolve_request_service": self.supplier, "_refuse_unbookable_ndc": None,
                 "check_passengers": None, "refuse_closed_trip": None, "pricing_mode": "off", "_supplier_id": 1,
                 "_booking_hold": (NET, "BDT")}
        with mock.patch.multiple(operations, **{k: mock.Mock(return_value=v) for k, v in stubs.items()}), \
                mock.patch.object(operations, "local_now", lambda: self.now), \
                mock.patch.object(operations.Context, "from_caller", return_value=self.ctx):
            operations.book(request or asked(), None, SimpleNamespace(user_id="9"))

    def lose(self, request=None):
        with self.assertRaises(SupplierError):
            self.book(SupplierError("no answer", outcome_unknown=True), request)
        return self.query("SELECT * FROM at_flight_pending_outcomes ORDER BY id DESC")[0]

    def find(self, case, details, snapshots=(None, {"booking_id": 77, "pricing": None, "booked_fare_bdt": NET}), saved=True):
        self.supplier.get_pnr_details = mock.Mock(return_value=details)
        if saved and not self.query("SELECT id FROM at_bookings WHERE id = 77"):
            self.insert("at_bookings", id=77, agency_id=self.agency_id)
        with mock.patch.object(lost_bookings, "get_booking_snapshot", side_effect=list(snapshots)), \
                mock.patch.object(operations, "record_booking", return_value=({"verified": True}, saved)) as self.record:
            return lost_bookings.save_found(PNRDetailsRequest(pnr="FOUND1"), case["id"], "3")

    # ── The answer is lost ───────────────────────────────────────────────
    def test_the_hold_stays_and_the_case_says_who_flies_where(self):
        case = self.lose()
        details = json.loads(case["payload"])

        self.assertEqual(("book", "manual", "", self.agency_id),
                         (case["operation"], case["status"], case["pnr"], case["agency_id"]))
        self.assertEqual(["RAHMAN/KARIM"], details["passengers"])
        self.assertEqual([{"airline": "BG", "number": "435", "origin": "DAC", "destination": "CXB",
                           "departure": "2027-01-25 10:00"}], details["flights"])
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=NET)

    def test_a_clear_refusal_gives_the_hold_back_and_leaves_no_case(self):
        with self.assertRaises(SupplierError):
            self.book(SupplierError("seat sold out", outcome_unknown=False))
        self.assertEqual(0, self.count("at_flight_pending_outcomes"))
        self.assertWallet(self.agency_id, DEPOSIT)

    def test_the_hold_lasts_until_someone_has_looked(self):
        self.lose()
        for _ in range(12):                      # three days, the job runs every 6 hours or so
            self.now += datetime.timedelta(hours=7)
            outcomes.keep_manual_alive()
            money.expire_holds()
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=NET)

    def test_the_same_trip_is_not_booked_twice_meanwhile(self):
        self.lose()
        self.supplier.create_pnr.reset_mock()
        with self.assertRaises(BookingBusyError):
            self.book(None)
        self.supplier.create_pnr.assert_not_called()
        self.lose(asked(passenger("SALMA", "BEGUM")))       # someone else may still book
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=2 * NET)

    def test_a_live_booking_of_the_same_people_on_the_same_flights_is_not_made_again(self):
        booking_id = self.insert("at_bookings", agency_id=self.agency_id, pnr_code="LIVE01", status="CONFIRMED")
        self.insert("at_booking_passengers", booking_id=booking_id, first_name="Karim", last_name="Rahman")
        self.insert("at_booking_segments", booking_id=booking_id, departure_datetime="2027-01-25 10:00:00", airline_code="BG",
                    flight_number="0435", origin="DAC", destination="CXB")
        refuse = lambda request, agency_id=self.agency_id: lost_bookings.refuse_second_booking(request, agency_id)

        with self.assertRaisesRegex(BookingBusyError, "LIVE01"):
            refuse(asked())
        refuse(asked(passenger("SALMA", "BEGUM")))                    # someone else
        refuse(asked(passenger(), passenger("SALMA", "BEGUM")))       # with someone else
        refuse(asked(), agency_id=self.agency())                      # another agency learns nothing
        self.execute("UPDATE at_bookings SET status = 'CANCELLED' WHERE id = :id", id=booking_id)
        refuse(asked())

    # ── Staff find the PNR ───────────────────────────────────────────────
    def test_the_found_pnr_becomes_the_booking_and_gets_the_hold(self):
        case = self.lose()
        done = self.find(case, sabre_pnr())
        closed = self.row("at_flight_pending_outcomes", case["id"])

        self.assertEqual(("booked", "FOUND1", 77), (done["status"], done["pnr"], done["booking_id"]))
        self.assertEqual(("booked", "FOUND1", 77), (closed["status"], closed["pnr"], closed["booking_id"]))
        self.assertEqual((self.agency_id, 9), self.record.call_args.args[3:])       # the agency's booking, by who asked
        self.assertEqual([77], [e["booking_id"] for e in self.query("SELECT booking_id FROM fin_booking_wallet_entries")])
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=NET)

    def test_documents_are_removed_when_the_case_closes(self):
        case = self.lose()
        self.assertIn("A0123456", case["payload"])
        self.find(case, sabre_pnr())
        self.assertNotIn("A0123456", self.row("at_flight_pending_outcomes", case["id"])["payload"])

    def test_travelport_pnrs_are_compared_too(self):
        self.supplier.integration_provider = "travelport"
        self.assertEqual("booked", self.find(self.lose(), travelport_pnr())["status"])

    def test_someone_elses_pnr_is_refused(self):
        case = self.lose()
        wrong = {"other flight": sabre_pnr(number=437), "other day": sabre_pnr(date="2027-01-26"),
                 "other passenger": sabre_pnr(people=(("SALMA", "BEGUM"),)),
                 "one more passenger": sabre_pnr(people=(("KARIM", "RAHMAN"), ("SALMA", "BEGUM"))),
                 "not found": {"errors": [{"description": "PNR not found"}]}}
        for name, details in wrong.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.find(case, details)
        with self.assertRaises(ValueError):
            self.find(case, sabre_pnr(), snapshots=[{"booking_id": 5}])          # already in our system
        with self.assertRaises(ValueError):
            self.find(case, sabre_pnr(), saved=False)
        self.assertEqual("manual", self.row("at_flight_pending_outcomes", case["id"])["status"])

    def test_an_infant_may_be_missing_from_the_travellers(self):
        case = self.lose(asked(passenger(), passenger("BABY", "RAHMAN", "INF", "2026-06-01")))
        self.assertEqual("booked", self.find(case, sabre_pnr())["status"])

    # ── There is no PNR ──────────────────────────────────────────────────
    def test_no_booking_gives_the_hold_back_once(self):
        case = self.lose()
        with self.assertRaises(ValueError):
            lost_bookings.not_made(case["id"], " ", "3")
        lost_bookings.not_made(case["id"], "Asked the airline desk", "3")

        self.assertWallet(self.agency_id, DEPOSIT)
        self.assertEqual("released", self.row("at_flight_pending_outcomes", case["id"])["status"])
        with self.assertRaises(ValueError):
            lost_bookings.not_made(case["id"], "Again", "3")
        self.lose()                              # and the agency may book again

    def test_the_ticket_buttons_do_not_work_on_it(self):
        case = self.lose()
        for action in (lambda: outcomes.check_one(case["id"]), lambda: outcomes.mark_resolved(case["id"], "done")):
            with self.assertRaises(ValueError):
                action()
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=NET)
