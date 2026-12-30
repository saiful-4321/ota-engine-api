"""A refund pays the wallet once, and only when the airline really refunded."""

from types import SimpleNamespace
from unittest import mock

from app.helpers.finance import booking, hooks, offline
from app.helpers.finance.store import finance_transaction
from app.helpers.flight import operations, outcomes
from app.models.flight_schemas import RefundTicketRequest
from app.services.sabre_service import SabreFlightService
from app.utils.flight.errors import BookingBusyError, SupplierError

from tests.finance.finance_db import GROSS, NET, FinanceTestCase

LOST = SupplierError("HTTP 502", outcome_unknown=True)


class RefundTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=200000)
        self.supplier_account("bsp")
        self.booking_id = self.booking(self.agency_id, tickets=2)
        self.numbers = list(self.tickets(self.booking_id))
        booking.settle_issue(self.booking_id, self.agency_id, NET * 2, "BDT", self.ctx)
        self.paid = 200000 - NET * 2
        self.snapshot = {"booking_id": self.booking_id, "agency_id": self.agency_id, "status": "TICKETED",
                         "issued_tickets": self.numbers, "ticket_statuses": {n: "ISSUED" for n in self.numbers}}
        self.assertWallet(self.agency_id, self.paid)
        self.saved = mock.Mock(return_value=True)
        self.log_status = mock.Mock(return_value=True)
        self.svc = mock.Mock(supplier_code="SABRE", integration_provider="sabre", TICKET_LIST_LAGS=False)
        self.svc.issued_tickets.return_value = []
        self.svc.refund_ticket.return_value = {}
        self.svc.quote_refund.return_value = {"refundable": True, "amount": GROSS * 2, "penalty": 0, "currency": "BDT"}
        for name, value in (("log_refund", self.saved), ("log_ticket_status_change", self.log_status),
                            ("_booking", lambda *_: self.snapshot), ("resolve_request_service", mock.Mock(return_value=self.svc)),
                            ("supplier_tolerance", lambda *_: 0),
                            ("format_cancel_response", lambda *_: {"status": "success"})):
            patcher = mock.patch.object(operations, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def request(self, numbers, **more):
        amount = GROSS * len(numbers)
        self.svc.quote_refund.return_value["amount"] = amount
        return SimpleNamespace(**{"pnr": "AAAAAA", "ticket_numbers": numbers, "waiver_code": None, "reason": "Asked",
                                  "confirmed_refund_amount": amount, "confirmed_currency": "BDT", "cancel_itinerary": True, "airline_cancelled": False, **more})

    def refund(self, *numbers, **more):
        with mock.patch.object(operations.Context, "from_caller", return_value=self.ctx):
            return operations.refund_ticket.__wrapped__(self.request(list(numbers) or self.numbers, **more), None,
                                                        SimpleNamespace(user_id="1"))

    def quote(self, *numbers):
        with mock.patch.object(operations.Context, "from_caller", return_value=self.ctx):
            return operations.quote_refund(self.request(list(numbers) or self.numbers), None, SimpleNamespace(user_id="1"))

    def lose_the_answer(self, *numbers):
        self.svc.refund_ticket.side_effect = LOST
        with self.assertRaises(SupplierError):
            self.refund(*numbers)

    def check(self, *live, minutes_ago=60, status=None):
        """live: per ticket True / False as the airline lists it, None when it isn't listed."""
        self.svc.ticket_status.return_value = {"tickets": [
            {"ticket_number": n, "live": is_live, "status": status} for n, is_live in zip(self.numbers, live) if is_live is not None]}
        with mock.patch.object(outcomes, "_age_minutes", return_value=minutes_ago), \
                mock.patch("app.helpers.flight.logger.get_booking_snapshot", return_value=self.snapshot):
            stats = outcomes.resolve_pending(service_for=lambda row: self.svc)
        return [k for k, n in stats.items() if n and k != "kept_alive"]

    # ── Quote and refund ─────────────────────────────────────────────────
    def test_the_quote_shows_what_reaches_the_wallet_and_saves_nothing(self):
        self.fee("refund", 500)
        preview = self.quote()["wallet_preview"]
        self.assertWallet(self.agency_id, self.paid)
        self.refund()
        self.assertWallet(self.agency_id, self.paid + float(preview["to_wallet"]))
        self.assertEqual(float(preview["fee"]), 1000)
        self.assertGreater(float(preview["commission_taken_back"]), 0)

    def test_a_failed_preview_does_not_stop_the_quote(self):
        with mock.patch.object(hooks.booking, "refund_tickets", side_effect=RuntimeError("x")):
            self.assertIsNone(self.quote()["wallet_preview"])

    def test_the_last_ticket_releases_the_seats_and_the_booking_stays_refunded(self):
        body = self.refund()
        self.assertTrue(body["itinerary_cancelled"])
        self.assertIsNone(self.log_status.call_args.kwargs["booking_status"])

    def test_one_passenger_of_two_keeps_the_flights(self):
        self.refund(self.numbers[0])
        self.assertFalse(self.svc.cancel_itinerary.called)

    def test_seats_that_stay_booked_are_told(self):
        self.svc.cancel_itinerary.side_effect = SupplierError("HTTP 500")
        self.assertIn("The seats are still booked", self.refund()["warning"])

    def test_flown_flights_are_not_cancelled(self):
        self.snapshot["unflown_segments"] = 0
        self.refund()
        self.assertFalse(self.svc.cancel_itinerary.called)

    def test_a_waiver_is_left_to_the_ticketing_desk(self):
        with self.assertRaisesRegex(ValueError, "waiver"):
            self.refund(waiver_code="W1")
        self.assertFalse(self.svc.refund_ticket.called)

    def test_a_refused_refund_is_not_watched(self):
        self.svc.refund_ticket.side_effect = SupplierError("HTTP 400")
        with self.assertRaises(SupplierError):
            self.refund()
        self.assertFalse(outcomes.is_open(self.booking_id))
        self.assertWallet(self.agency_id, self.paid)

    # ── The answer was lost ──────────────────────────────────────────────
    def test_nothing_is_paid_or_repeated_until_the_airline_answers(self):
        self.lose_the_answer(self.numbers[0])
        self.assertWallet(self.agency_id, self.paid)
        for again in (self.refund, self.quote):
            with self.assertRaises(BookingBusyError):
                again(self.numbers[0])
        self.assertFalse(outcomes.return_is_open(self.booking_id, self.numbers[1]))

    def test_a_confirmed_refund_is_paid_once(self):
        expected = float(self.quote()["wallet_preview"]["to_wallet"])
        self.lose_the_answer()
        self.assertEqual(self.check(False, False, minutes_ago=1), ["refunded"])
        self.assertWallet(self.agency_id, self.paid + expected)
        self.assertTrue(self.svc.cancel_itinerary.called)
        self.assertEqual(self.check(False, False), [])
        self.assertWallet(self.agency_id, self.paid + expected)

    def test_a_record_that_could_not_be_saved_is_tried_again_without_paying_twice(self):
        expected = float(self.quote()["wallet_preview"]["to_wallet"])
        self.lose_the_answer()
        self.saved.return_value = False
        self.assertEqual(self.check(False, False), ["unknown"])
        self.saved.return_value = True
        self.assertEqual(self.check(False, False), ["refunded"])
        self.assertWallet(self.agency_id, self.paid + expected)

    def test_a_ticket_closed_for_another_reason_is_left_to_a_person(self):
        self.lose_the_answer()
        for status in ("USED", "FLOWN", "EXCHANGED"):
            self.check(False, False, status=status)
            self.assertWallet(self.agency_id, self.paid)

    def test_live_tickets_were_not_refunded(self):
        self.lose_the_answer()
        self.assertEqual(self.check(True, True, minutes_ago=5), ["unknown"])
        self.assertEqual(self.check(True, True), ["released"])
        self.assertWallet(self.agency_id, self.paid)
        self.assertFalse(outcomes.is_open(self.booking_id))

    def test_a_doubtful_refund_waits_for_a_person(self):
        for live, status in (((False, True), None), ((None, None), None), ((False, False), "Voided")):
            with self.subTest(live=live, status=status):
                self.execute("DELETE FROM at_flight_pending_outcomes")
                self.lose_the_answer()
                self.assertEqual(self.check(*live, status=status), ["manual"])
                self.assertWallet(self.agency_id, self.paid)

    # ── Offline entry of the same refund ─────────────────────────────────
    def offline_refund(self):
        with finance_transaction() as s:
            return offline._refund(s, {"booking_id": self.booking_id, "reference": "RF-9"},
                                   {"tickets": self.numbers, "amount": GROSS * 2}, self.ctx)

    def test_an_offline_entry_waits_while_the_system_is_asking(self):
        self.lose_the_answer()
        self.assertRefused("being_checked", self.offline_refund)

    def test_after_an_offline_entry_the_case_closes_without_paying_again(self):
        self.lose_the_answer()
        self.check(None, None)
        self.offline_refund()
        balance = float(self.wallet(self.agency_id)["balance"])
        self.snapshot["ticket_statuses"] = {n: "REFUNDED" for n in self.numbers}
        case = self.query("SELECT id FROM at_flight_pending_outcomes")[0]
        with mock.patch("app.helpers.flight.logger.get_booking_snapshot", return_value=self.snapshot):
            self.assertEqual(outcomes.check_one(case["id"], lambda row: self.svc)["status"], "refunded")
        self.assertWallet(self.agency_id, balance)


class SabreRefundAnswerTest(FinanceTestCase):
    """Sabre can answer HTTP 200 and still have refused the refund."""
    def refund(self, answer):
        service = SabreFlightService.__new__(SabreFlightService)
        request = RefundTicketRequest(pnr="ABC123", ticket_numbers=["1571234567890", "1571234567891"], confirmed_refund_amount=1)
        with mock.patch.object(SabreFlightService, "_post", return_value=answer):
            return service.refund_ticket(request, {})

    def outcome(self, answer):
        with self.assertRaises(SupplierError) as caught:
            self.refund(answer)
        return caught.exception.outcome_unknown

    def test_errors_are_a_refusal_unless_some_tickets_were_refunded(self):
        error = {"errors": [{"type": "NO_TICKETS_REFUNDED", "category": "WARNING", "description": "No tickets were refunded."}]}
        self.assertIs(self.outcome(error), False)
        self.assertIs(self.outcome({**error, "refundedTickets": ["1571234567890"]}), True)

    def test_an_answer_that_does_not_say_what_happened_is_unknown(self):
        for answer in ({}, {"errors": [{"category": "INTERNAL_SERVER_ERROR", "type": "UNKNOWN_ERROR"}]},
                       {"errors": [{"category": "WARNING", "type": "REFUND_TICKET_PROBLEM"}]},
                       {"errors": [{"category": "BAD_REQUEST"}, {"category": "INTERNAL_SERVER_ERROR"}]}):
            with self.subTest(answer):
                self.assertIs(self.outcome(answer), True)

    def test_automated_refunds_switched_off_is_a_refusal(self):
        self.assertIs(self.outcome({"errors": [{"category": "UNAUTHORIZED", "type": "AUTOMATED_REFUNDS_INACTIVE"}]}), False)

    def test_a_warning_next_to_all_tickets_is_a_refund(self):
        self.refund({"errors": [{"description": "note"}], "refundedTickets": ["1571234567890", "1571234567891"]})

