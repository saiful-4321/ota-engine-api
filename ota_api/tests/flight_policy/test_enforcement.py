"""Where the engine asks the sales policies: search, booking, ticket issue and exchange."""

import datetime
import unittest
from types import SimpleNamespace
from unittest import mock

from app.helpers.flight import operations
from app.helpers.flight.responses import error_response
from app.helpers.flight.search import _hide_closed_flights, _tag_segments
from app.helpers.flight_policy import service
from app.helpers.flight_policy.store import PoliciesUnavailable, PolicyStore
from app.utils.flight.errors import PolicyBlockedError

COUNTRIES = {"DAC": "BD", "JED": "SA", "DXB": "AE", "LHR": "GB"}
SAUDIA = {"id": 1, "name": "Saudia only from Bangladesh", "firewall_action": "block", "priority": 100, "conditions": [
    {"type": "airline", "operator": "is_in", "value": ["SV"]},
    {"type": "trip_group", "operator": "is_in", "value": ["to_bd", "soto"]}]}


def found(origin, destination, airline="SV", date="2027-01-10"):
    """A segment as a search returns it and /book sends it back."""
    return {"airline": {"code": airline}, "operatingAirline": {"code": airline}, "flightNumber": "803", "stops": [],
            "departure": {"code": origin, "date": date, "time": "10:00"},
            "arrival": {"code": destination, "date": date, "time": "16:00"}}


def booked(origin, destination, day, airline="SV"):
    """A segment as our booking record keeps it."""
    return {"origin": origin, "destination": destination, "marketing_carrier": airline, "operating_carrier": None,
            "flight_number": "803", "booking_class": "W", "cabin_class": "Y",
            "departure_at": datetime.datetime(2027, 1, day, 10), "arrival_at": datetime.datetime(2027, 1, day, 16)}


def booking(*segments):
    return {"segments": list(segments), "airline_code": "SV", "supplier_id": 1, "agency_id": 5}


class PolicyTestCase(unittest.TestCase):
    rows = [SAUDIA]

    def setUp(self):
        for target, name, value in (
            (service, "policy_store", PolicyStore(lambda: self.rows)),
            (service, "airport_countries", SimpleNamespace(country_of=COUNTRIES.get)),
            (service, "write_log", mock.Mock()),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class SearchTest(PolicyTestCase):
    def result(self, *flights):
        return {"status": "success", "message": "Flights found", "flights": list(flights), "filters": {},
                "metadata": {"total_results": len(flights)}}

    def test_a_closed_flight_is_not_shown(self):
        result = self.result({"supplier_id": 1, "legs": [{"segments": [found("JED", "DAC")]}]},
                             {"supplier_id": 1, "legs": [{"segments": [found("JED", "DAC", "EK")]}]})
        _hide_closed_flights(result, 5)
        self.assertEqual(["EK"], [f["legs"][0]["segments"][0]["airline"]["code"] for f in result["flights"]])
        self.assertEqual(1, result["metadata"]["total_results"])
        self.assertEqual(1, result["metadata"]["hidden_by_policy"])

    def test_all_flights_closed_is_no_results(self):
        result = self.result({"supplier_id": 1, "legs": [{"segments": [found("JED", "DAC")]}]})
        _hide_closed_flights(result, 5)
        self.assertEqual("no_results", result["status"])

    def test_segments_carry_their_leg_to_the_booking(self):
        flight = {"legs": [{"segments": [found("DAC", "JED")]}, {"segments": [found("JED", "DAC")]}]}
        _tag_segments(flight, "sabre")
        self.assertEqual([0, 1], [leg["segments"][0]["leg"] for leg in flight["legs"]])


class BookingTest(PolicyTestCase):
    def book(self, *segments):
        svc = mock.Mock(config=SimpleNamespace(supplier_id=1))
        request = SimpleNamespace(flight_segments=list(segments), validating_carrier="SV", passengers=[1], price_info={})
        with mock.patch.object(operations, "require_agency", return_value=5), \
                mock.patch.object(operations, "resolve_request_service", return_value=svc), \
                mock.patch.object(operations, "_refuse_unbookable_ndc"), \
                mock.patch.object(operations, "check_passengers"), \
                mock.patch.object(operations, "lost_bookings"), \
                mock.patch.object(operations.Context, "from_caller", return_value=None), \
                mock.patch.object(operations, "_booking_hold", side_effect=RuntimeError("reached the wallet")) as hold:
            try:
                operations.book(request, None, SimpleNamespace(user_id="1"))
            finally:
                svc.create_pnr.assert_not_called()
                self.hold = hold

    def test_a_closed_flight_is_refused_before_the_wallet_and_the_airline(self):
        with self.assertRaises(PolicyBlockedError):
            self.book(found("JED", "DAC"))
        self.hold.assert_not_called()

    def test_an_open_flight_goes_on(self):
        with self.assertRaisesRegex(RuntimeError, "reached the wallet"):
            self.book(found("DAC", "JED"), found("JED", "DAC", date="2027-01-20"))


def sabre_booked(airline, origin="JED", destination="DAC"):
    """One flight as Sabre's PNR answer lists it."""
    return {"flightNumber": "803", "airline": {"marketing": airline, "marketingFlightNumber": "803"},
            "origin": {"code": origin}, "destination": {"code": destination}}


class BookedPnrTest(PolicyTestCase):
    """The client names EK where the policies read and SV where Sabre books from."""

    def book(self, booked_airline):
        svc = mock.Mock(config=SimpleNamespace(supplier_id=1))
        segment = {**found("JED", "DAC", "EK"), "carrier_code": "SV"}
        request = SimpleNamespace(flight_segments=[segment], validating_carrier="EK", passengers=[1], price_info={})
        formatted = {"status": "success", "pnr": "ABC123", "booking": {"itinerary": [sabre_booked(booked_airline)]}}
        with mock.patch.object(operations, "require_agency", return_value=5), \
                mock.patch.object(operations, "resolve_request_service", return_value=svc), \
                mock.patch.object(operations, "_refuse_unbookable_ndc"), \
                mock.patch.object(operations, "check_passengers"), \
                mock.patch.object(operations, "lost_bookings"), \
                mock.patch.object(operations.Context, "from_caller", return_value=None), \
                mock.patch.object(operations, "pricing_mode", return_value="off"), \
                mock.patch.object(operations, "_booking_hold", return_value=(100, "BDT")), \
                mock.patch.object(operations.money, "reserve", return_value="hold-1"), \
                mock.patch.object(operations.money_hooks, "safely") as safely, \
                mock.patch.object(operations, "format_pnr_response", return_value=formatted), \
                mock.patch.object(operations, "_verified_booking_price", side_effect=RuntimeError("went on")):
            self.svc, self.safely = svc, safely
            operations.book(request, None, SimpleNamespace(user_id="1"))

    def test_the_airline_the_supplier_booked_is_checked(self):
        with self.assertRaises(PolicyBlockedError):
            self.book("SV")
        self.assertEqual("ABC123", self.svc.cancel_itinerary.call_args[0][0].pnr)
        self.assertEqual("hold-1", self.safely.call_args[0][2])

    def test_a_booking_the_policies_allow_is_kept(self):
        with self.assertRaisesRegex(RuntimeError, "went on"):
            self.book("EK")
        self.svc.cancel_itinerary.assert_not_called()

    def test_the_hold_is_given_back_even_when_the_cancel_fails(self):
        with mock.patch.object(operations, "write_log") as log, self.assertRaises(PolicyBlockedError):
            with mock.patch.object(operations, "CancelItineraryRequest", side_effect=RuntimeError("supplier down")):
                self.book("SV")
        self.assertIn("NOT cancelled", log.call_args[0][0])
        self.assertEqual("hold-1", self.safely.call_args[0][2])

    def test_an_answer_that_does_not_match_is_logged_not_refused(self):
        with mock.patch.object(operations, "_as_booked", return_value=None), \
                mock.patch.object(operations, "write_log") as log, \
                self.assertRaisesRegex(RuntimeError, "went on"):
            self.book("SV")
        self.assertIn("could not be matched", log.call_args[0][0])


class IssueTest(PolicyTestCase):
    def issue(self, snapshot):
        svc = mock.Mock()
        svc.quote_issue.side_effect = RuntimeError("reached the airline")
        with mock.patch.object(operations, "_booking", return_value=snapshot), \
                mock.patch.object(operations, "resolve_request_service", return_value=svc), \
                mock.patch.object(operations, "_live_tickets", return_value=[]):
            operations.issue_ticket(SimpleNamespace(pnr="ABC123", validating_carrier=None), None, SimpleNamespace(user_id="1"))

    def test_a_flight_closed_after_booking_gets_no_ticket(self):
        with self.assertRaises(PolicyBlockedError):
            self.issue(booking(booked("JED", "DAC", 10)) | {"passenger_types": []})

    def test_an_open_return_is_issued(self):
        with self.assertRaisesRegex(RuntimeError, "reached the airline"):
            self.issue(booking(booked("DAC", "JED", 10), booked("JED", "DAC", 20)) | {"passenger_types": []})


class ExchangeTest(PolicyTestCase):
    trip = booking(booked("DAC", "JED", 10), booked("JED", "DAC", 20))

    def test_a_new_return_flight_is_read_with_the_outbound_that_stays(self):
        service.refuse_closed_exchange(
            self.trip, [{"origin": "JED", "destination": "DAC", "departure_date": "2027-01-20"}],
            [found("JED", "DAC", date="2027-01-25")])

    def test_a_new_trip_that_is_closed_is_refused(self):
        with self.assertRaises(PolicyBlockedError):
            service.refuse_closed_exchange(self.trip, None, [found("JED", "DAC", date="2027-01-25")])

    def test_a_pnr_without_a_record_is_not_checked(self):
        service.refuse_closed_exchange(None, None, [found("JED", "DAC")])


class AnswerTest(PolicyTestCase):
    rows = [{**SAUDIA, "firewall_action": "substitute", "substitute_airlines": ["BG", "EK"]}]

    def test_the_agency_reads_why_and_what_to_try(self):
        with self.assertRaises(PolicyBlockedError) as caught:
            service.refuse_closed_trip("Booking", [found("JED", "DAC")], "SV", 1, 5)
        response = error_response(caught.exception, "book")
        self.assertEqual(403, response.status_code)
        self.assertIn(b"POLICY_BLOCKED", response.body)
        self.assertIn(b"Please try BG, EK instead", response.body)
        self.assertNotIn(b"Saudia only", response.body)   # the policy's name is for staff


class StoreTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("app.helpers.flight_policy.store.write_log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_search_reuses_the_copy_and_a_booking_reads_again(self):
        read = mock.Mock(return_value=[SAUDIA])
        store = PolicyStore(read)
        store.get(), store.get()
        self.assertEqual(1, read.call_count)
        store.get(fresh=True)
        self.assertEqual(2, read.call_count)

    def test_the_last_copy_is_used_when_the_table_cannot_be_read(self):
        store = PolicyStore(mock.Mock(side_effect=[[SAUDIA], OSError("down")]))
        store.get()
        self.assertEqual(1, len(store.get(fresh=True)))

    def test_nothing_is_sold_without_knowing_the_policies(self):
        with self.assertRaises(PoliciesUnavailable):
            PolicyStore(mock.Mock(side_effect=OSError("down"))).get()


if __name__ == "__main__":
    unittest.main()
