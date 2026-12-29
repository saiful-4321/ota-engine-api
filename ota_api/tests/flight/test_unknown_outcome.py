"""A lost answer on a call that makes or changes a ticket is unknown (the money stays held), never a refusal."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

import requests

from app.helpers.flight import outcomes
from app.helpers.finance.hooks import is_unknown_outcome
from app.helpers.flight import operations
from app.helpers.flight.user_errors import describe
from app.models.flight_schemas import FlightBookingRequest
from app.services.sabre_service import SabreFlightService
from app.services.travelport_service import TravelportFlightService
from app.utils.flight.errors import PartialExchangeError, SupplierError

DROP = "drop"
# (status, body) of every way an answer can be lost after the request was sent
LOST = {"dropped connection": DROP, "500": (500, "oops"), "502": (502, "<html>Bad Gateway</html>"),
        "503": (503, "{}"), "504": (504, '{"errorCode": "TIMEOUT"}'), "200 without JSON": (200, "<html></html>")}
SABRE_REFUSAL = {"AirTicketRS": {"ApplicationResults": {"status": "NotProcessed", "Error": [{"type": "Application"}]}}}
SABRE_ISSUED = {"AirTicketRS": {"ApplicationResults": {"status": "Complete"},
                                "Summary": [{"DocumentNumber": "1571234567890"}]}}
TP_REFUSAL = {"ReservationResponse": {"Result": {"Error": [
    {"category": "VALIDATION", "SourceCode": "4228", "Message": "ELECTRONIC DOCUMENT ISSUANCE IS NOT AUTHORISED"}]}}}


class Supplier(BaseHTTPRequestHandler):
    """Answers each path with server.answers[path] (default: 200 and an empty object)."""

    def answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.split("?")[0]
        self.server.asked.append(f"{self.command} {path}")
        answer = self.server.answers.get(f"{self.command} {path}", (200, "{}"))
        if answer == DROP:
            self.close_connection = True
            return
        status, body = answer
        body = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = answer

    def log_message(self, *args):
        pass


def booking_request():
    return FlightBookingRequest(
        offer_id="o1", validating_carrier="BG", price_info={"total_fare": 100, "currency": "BDT"},
        flight_segments=[{"airline": "BG", "flightNumber": "435", "origin": "DAC", "destination": "CXB", "bookingClass": "Y",
                          "departureDate": "2027-01-25", "departureTime": "10:00", "arrivalDate": "2027-01-25",
                          "arrivalTime": "11:05"}],
        passengers=[{"first_name": "KARIM", "last_name": "RAHMAN", "passenger_type": "ADT", "gender": "M",
                     "date_of_birth": "1990-01-01", "phone": "01700000000", "email": "karim@example.test"}])


class SupplierTestCase(unittest.TestCase):
    service_class = None

    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Supplier)
        self.server.answers, self.server.asked = {}, []
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        self.service = self.service_class.__new__(self.service_class)
        self.service.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.service.session = requests.Session()
        self.service.config = SimpleNamespace(settings={}, country_code="BD", pcc="TEST", environment="test", station_code="DAC")
        self.service.pcc, self.service.lniata = "TEST", None
        self.service.get_headers = lambda *_: {}
        self.service._refresh_token = mock.Mock()
        self.service._invalidate_token = mock.Mock()
        for name in ("sabre_service", "travelport_auth_service"):
            patch = mock.patch(f"app.services.{name}.write_log")
            patch.start()
            self.addCleanup(patch.stop)

    def error(self, call, *args) -> Exception:
        with self.assertRaises(Exception) as caught:
            call(*args)
        return caught.exception

    def assertUnknown(self, call, *args):
        error = self.error(call, *args)
        self.assertTrue(is_unknown_outcome(error), error)
        return error

    def assertRefusal(self, call, *args):
        error = self.error(call, *args)
        self.assertFalse(is_unknown_outcome(error), error)
        return error

    def nobody_listens(self):
        self.server.shutdown()
        self.server.server_close()


class SabreTest(SupplierTestCase):
    service_class = SabreFlightService
    TICKET, EXCHANGE = "POST /v1.3.0/air/ticket", "POST /v1.1.0/exchange/booking"

    def issue(self):
        params = SimpleNamespace(pnr="ABC123", fop_type="CA", country_code="BD", printer_id=None)
        return self.service.issue_ticket(params, {"context": {"quote_numbers": [1]}})

    def reissue(self, pqr=3):
        params = SimpleNamespace(pnr="ABC123", original_ticket_number="1571234567890", confirmed_amount=100)
        return self.service.exchange_ticket(params, {"context": {
            "pqr_number": pqr, "new_flight_segments": [], "seated": 1, "segments": [1], "name_number": "1.1"}})

    def test_a_lost_answer_to_an_issue_is_unknown(self):
        for name, answer in {**LOST, "no result": (200, "{}"), "a list": (200, "[]")}.items():
            with self.subTest(name):
                self.server.answers[self.TICKET] = answer
                self.assertUnknown(self.issue)

    def test_a_clear_answer_stays_what_it_says(self):
        self.server.answers[self.TICKET] = (400, {"errorCode": "VALIDATION"})
        self.assertRefusal(self.issue)
        for answer in (SABRE_REFUSAL, SABRE_ISSUED):
            self.server.answers[self.TICKET] = (200, answer)
            self.assertEqual(self.issue(), answer)

    def test_an_answer_that_contradicts_itself_is_unknown(self):
        """"Failed" with a ticket number may be a partial issue; "Complete" without one doesn't say which tickets exist."""
        for status, summary in (("Incomplete", [{"DocumentNumber": "1571234567890"}]), ("Complete", [])):
            with self.subTest(status):
                self.server.answers[self.TICKET] = (200, {"AirTicketRS": {
                    "ApplicationResults": {"status": status}, "Summary": summary}})
                self.assertUnknown(self.issue)

    def test_a_request_that_was_never_sent_is_a_refusal(self):
        self.nobody_listens()
        self.assertRefusal(self.issue)
        self.service.session.post = mock.Mock(side_effect=requests.exceptions.ConnectTimeout("Connection timed out"))
        self.assertRefusal(self.issue)

    def test_a_failed_login_is_a_refusal(self):
        login = Exception("Sabre Auth Failed | Read timed out")
        self.server.answers[self.TICKET] = (401, "{}")
        self.service._refresh_token.side_effect = login
        self.assertRefusal(self.issue)
        self.service.get_headers = mock.Mock(side_effect=login)
        self.assertRefusal(self.issue)

    def test_a_lost_answer_to_a_reissue_keeps_the_stored_record(self):
        for name, answer in LOST.items():
            with self.subTest(name):
                self.server.answers[self.TICKET] = answer
                error = self.assertUnknown(self.reissue)
                self.assertIsInstance(error, PartialExchangeError)
                self.assertEqual(error.pqr_number, 3)

    def test_a_reissue_refused_or_never_sent_can_be_retried(self):
        self.server.answers[self.TICKET] = (200, SABRE_REFUSAL)
        self.assertIsInstance(self.assertRefusal(self.reissue), PartialExchangeError)
        self.service.get_headers = mock.Mock(side_effect=Exception("Sabre Auth Failed | Read timed out"))
        error = self.assertRefusal(self.reissue)
        self.assertEqual((type(error), error.pqr_number), (PartialExchangeError, 3))

    def test_the_exchange_commit_counts_but_its_quote_does_not(self):
        quote = SimpleNamespace(pnr="ABC123", original_ticket_number="1571234567890", new_flight_segments=[])
        self.service._exchange_context = mock.Mock(return_value={"seated": 1, "segments": [1], "name_number": "1.1"})
        for name, answer in LOST.items():
            with self.subTest(name):
                self.server.answers[self.EXCHANGE] = answer
                self.assertUnknown(self.reissue, None)
                self.assertRefusal(self.service.quote_exchange, quote)

    def test_void_and_refund_count_too(self):
        self.server.answers = {"POST /v1/trip/orders/voidFlightTickets": DROP,
                               "POST /v1/trip/orders/refundFlightTickets": (502, "")}
        self.assertUnknown(self.service.void_ticket, SimpleNamespace(pnr="ABC123", ticket_number="1571234567890"))
        self.assertUnknown(self.service.refund_ticket,
                           SimpleNamespace(ticket_numbers=["1571234567890"], waiver_code=None), {})

    def test_reading_is_never_unknown(self):
        self.server.answers["POST /v1/trip/orders/getBooking"] = (502, "")
        for read in (self.service.issued_tickets, self.service.ticket_status, self.service.quote_issue):
            self.assertRefusal(read, "ABC123")

    def test_a_lost_answer_to_a_booking_is_unknown(self):
        for name, answer in LOST.items():
            with self.subTest(name):
                self.server.answers["POST /v2.4.0/passenger/records"] = answer
                self.assertUnknown(self.service.create_pnr, booking_request())



class SettledReissueTest(unittest.TestCase):
    """A reissue without an answer that turns out to be done is recorded with the name on each new ticket."""

    @mock.patch("app.helpers.flight.operations.record_residuals", return_value=[])
    @mock.patch("app.helpers.finance.hooks.reissued", return_value={})
    @mock.patch("app.helpers.flight.logger.log_reissue", return_value=True)
    def test_every_new_ticket_keeps_its_passenger(self, log_reissue, *_):
        holders = {"1570000000011": "KHAN CHILD", "1570000000012": "KHAN RAHIM"}
        supplier = SimpleNamespace(issued_tickets=lambda pnr: list(holders), ticket_holders=lambda pnr: holders)
        row = {"pnr": "ABC123", "booking_id": 5, "quote_id": None}
        details = {"original_ticket_number": "1570000000001", "tickets_before": ["1570000000001", "1570000000002"],
                   "amount": 100, "currency": "BDT"}

        self.assertEqual(outcomes._resolve_reissue(row, details, supplier)["status"], outcomes.TICKETED)
        self.assertEqual({t["TicketNumber"]: t["PassengerName"] for t in log_reissue.call_args.args[2]}, holders)


class TravelportTest(SupplierTestCase):
    service_class = TravelportFlightService
    COMMIT = "POST /air/book/reservation/reservations/WB1"
    PAYMENT = "POST /air/paymentoffer/reservationworkbench/WB1/payments"
    ADD_OFFER = "POST /air/book/offer/reservationworkbench/WB1/offers/buildfromcatalogofferings"
    TICKETS = "GET /air/receipt/reservations/ABC123/receipts"

    def setUp(self):
        super().setUp()
        self.server.answers[self.ADD_OFFER] = (200, {"Offer": [{"id": "o1"}]})
        self.server.answers[self.TICKETS] = (200, {"Document": [{"Number": "1571234567890"}]})

    def quote(self):
        return {"amount": 100, "currency": "BDT", "context": {
            "workbench_id": "WB1", "headers": {}, "offers": [{"id": "o1"}],
            "catalog_offerings_identifier": "c1", "catalog_offering_id": "co1"}}

    def issue(self):
        return self.service.issue_ticket(SimpleNamespace(pnr="ABC123"), self.quote())

    def reissue(self):
        params = SimpleNamespace(pnr="ABC123", original_ticket_number="1571234567890")
        return self.service.exchange_ticket(params, self.quote())

    def test_a_booking_is_only_unknown_once_the_commit_was_sent(self):
        create = "POST /air/book/session/reservationworkbench"
        workbench = {"ReservationResponse": {"Reservation": {"Identifier": {"value": "WB1"}}}}
        for name, answer in LOST.items():
            with self.subTest(name):
                self.server.answers = {create: answer}
                self.assertRefusal(self.service.create_pnr, booking_request())
                self.server.answers = {create: (200, workbench), self.COMMIT: answer}
                self.assertUnknown(self.service.create_pnr, booking_request())
        self.server.answers[self.COMMIT] = (200, TP_REFUSAL)
        self.assertRefusal(self.service.create_pnr, booking_request())

    def test_a_lost_answer_to_the_commit_is_unknown(self):
        for name, answer in {**LOST, "500 naming a refusal": (500, TP_REFUSAL),
                             "502 naming a carrier": (502, "INVALID PLATING CARRIER")}.items():
            self.server.answers[self.COMMIT] = answer
            for call in (self.issue, self.reissue):
                with self.subTest(name, call=call.__name__):
                    self.assertUnknown(call)

    def test_a_clear_refusal_of_the_commit_stays_a_refusal(self):
        for answer in ((200, TP_REFUSAL), (400, TP_REFUSAL), (200, {"Result": {"Error": [
                {"Message": "INVALID PLATING CARRIER"}]}})):
            self.server.answers[self.COMMIT] = answer
            for call in (self.issue, self.reissue):
                with self.subTest(answer, call=call.__name__):
                    self.assertRefusal(call)

    def test_steps_before_the_commit_make_no_ticket(self):
        for step in (self.PAYMENT, self.ADD_OFFER):
            for name, answer in LOST.items():
                with self.subTest(name, step=step), mock.patch.dict(self.server.answers, {step: answer}):
                    self.assertRefusal(self.reissue)
        self.assertNotIn(self.COMMIT, self.server.asked)

    def test_a_payment_that_timed_out_is_a_refusal(self):
        self.service.session.request = mock.Mock(side_effect=requests.exceptions.ReadTimeout("Read timed out"))
        self.assertRefusal(self.issue)

    def test_a_failed_login_is_a_refusal(self):
        self.server.answers[self.COMMIT] = (401, "{}")
        self.service._refresh_token.side_effect = Exception("Travelport Auth Failed | Read timed out")
        self.assertRefusal(self.issue)

    def test_a_request_that_was_never_sent_is_a_refusal(self):
        self.nobody_listens()
        self.assertRefusal(self.service.void_ticket, SimpleNamespace(pnr="ABC123", ticket_number="1571234567890"))

    def test_void_counts_too(self):
        self.server.answers["POST /documents/void"] = DROP
        self.assertUnknown(self.service.void_ticket, SimpleNamespace(pnr="ABC123", ticket_number="1571234567890"))


class IssueFlowTest(unittest.TestCase):
    """What happens to the money: held and recorded for the resolver, or released."""

    def issue(self, error):
        svc = mock.Mock(config=None, supplier_code="TP")
        svc.quote_issue.return_value = {"amount": 40000, "currency": "BDT"}
        svc.issue_ticket.side_effect = error
        request = mock.Mock(pnr="ABC123", validating_carrier=None, pay_later=False)
        with mock.patch.multiple(operations, _booking=mock.Mock(return_value={"supplier_id": 1}),
                                 resolve_request_service=mock.Mock(return_value=svc),
                                 _live_tickets=mock.Mock(return_value=[]), _guard_issue_price=mock.Mock(),
                                 refuse_closed_issue=mock.Mock(), _payer=mock.Mock(return_value=(1, 1)),
                                 _issue_charge=mock.Mock(return_value=(40000, "BDT")), write_log=mock.Mock(),
                                 money=mock.DEFAULT, outcomes=mock.DEFAULT) as mocks, \
                mock.patch.object(operations.Context, "from_caller"):
            mocks["outcomes"].is_open.return_value = False
            with self.assertRaises(SupplierError):
                operations.issue_ticket(request, None, SimpleNamespace(user_id="1"))
        money = mocks["money"]
        return money.mark_issue_unknown.called, mocks["outcomes"].record_unknown.called, money.release_issue_holds.called

    def test_a_partly_issued_booking_is_watched(self):
        """One of two passengers got a ticket: the agent is told, the rest is held and recorded for the resolver."""
        svc = mock.Mock(config=None, supplier_code="TP")
        svc.quote_issue.return_value = {"amount": 80000, "currency": "BDT"}
        request = mock.Mock(pnr="ABC123", validating_carrier=None, pay_later=False)
        with mock.patch.multiple(operations, _booking=mock.Mock(return_value={"supplier_id": 1}),
                                 resolve_request_service=mock.Mock(return_value=svc),
                                 _live_tickets=mock.Mock(return_value=[]), _guard_issue_price=mock.Mock(),
                                 refuse_closed_issue=mock.Mock(), _payer=mock.Mock(return_value=(1, 1)),
                                 _issue_charge=mock.Mock(return_value=(80000, "BDT")),
                                 _public_quote=mock.Mock(return_value={}), log_ticket=mock.Mock(return_value=True),
                                 format_ticketing_response=mock.Mock(return_value={"status": "success"}),
                                 money=mock.DEFAULT, money_hooks=mock.DEFAULT, outcomes=mock.DEFAULT) as mocks, \
                mock.patch.object(operations.Context, "from_caller"):
            mocks["money"].passengers_without_ticket.return_value = 1
            mocks["money_hooks"].safely.side_effect = lambda label, job, *args: job(*args)
            body = operations.issue_ticket(request, None, SimpleNamespace(user_id="1"))
        self.assertEqual(body["passengers_without_ticket"], 1)
        self.assertIn("Do not issue again", body["warning"])
        self.assertTrue(mocks["money"].hold_missing_tickets.called)
        self.assertTrue(mocks["outcomes"].record_unknown.called)

    def test_an_unknown_issue_is_held_and_recorded(self):
        self.assertEqual(self.issue(SupplierError("HTTP 502", outcome_unknown=True)), (True, True, False))

    def test_a_refused_issue_is_released(self):
        self.assertEqual(self.issue(SupplierError("HTTP 400")), (False, False, True))


class MessageTest(unittest.TestCase):
    def test_the_agent_is_told_to_wait(self):
        for operation in ("issue", "exchange"):
            told = describe(SupplierError("HTTP 502", outcome_unknown=True), operation)
            self.assertEqual((told["outcome"], told["error_code"]), ("unknown", "OUTCOME_UNKNOWN"))
            self.assertIn("We are checking the result with the airline: do not try again", told["user_message"])

    def test_a_lost_void_is_checked_and_the_void_time_is_mentioned(self):
        told = describe(SupplierError("HTTP 502", outcome_unknown=True), "void")["user_message"]
        self.assertIn("We are checking the result with the airline", told)
        self.assertIn("If the void time is about to end", told)

    def test_a_lost_refund_is_checked_and_must_not_be_repeated(self):
        told = describe(SupplierError("HTTP 502", outcome_unknown=True), "refund")["user_message"]
        self.assertIn("We are checking the result with the airline: do not refund again", told)

    def test_a_cancellation_is_not_checked_by_us(self):
        told = describe(SupplierError("HTTP 502", outcome_unknown=True), "cancel")["user_message"]
        self.assertIn("Check the booking before trying again.", told)
        self.assertNotIn("We are checking", told)

    def test_the_mark_wins_over_the_text(self):
        self.assertFalse(is_unknown_outcome(SupplierError("Connection timed out", outcome_unknown=False)))
        self.assertTrue(is_unknown_outcome(SupplierError("Read timed out")))


if __name__ == "__main__":
    unittest.main()
