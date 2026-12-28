"""A void whose answer never came: the money goes back only when the airline shows the ticket as voided."""

from types import SimpleNamespace
from unittest import mock

from app.helpers.finance import booking
from app.helpers.flight import operations, outcomes
from app.utils.flight.errors import BookingBusyError, SupplierError

from tests.finance.finance_db import NET, FinanceTestCase


class UnknownVoidTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=200000)
        self.supplier_account("bsp")
        self.booking_id = self.booking(self.agency_id)
        self.number = self.tickets(self.booking_id)[0]
        booking.settle_issue(self.booking_id, self.agency_id, NET, "BDT", self.ctx)
        self.snapshot = {"booking_id": self.booking_id, "agency_id": self.agency_id, "issued_tickets": [self.number],
                         "ticket_statuses": {self.number: "ISSUED"}}
        self.saved = mock.Mock(return_value=True)
        self.svc = mock.Mock(supplier_code="SABRE", integration_provider="sabre", TICKET_LIST_LAGS=False)
        self.svc.issued_tickets.return_value = []
        for target, name, value in (
                (operations, "log_ticket_status_change", self.saved), (operations, "_booking", lambda *_: self.snapshot),
                (operations, "resolve_request_service", mock.Mock(return_value=self.svc)),
                (operations, "format_cancel_response", lambda *_: {"status": "success"})):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def void(self):
        with mock.patch.object(operations.Context, "from_caller", return_value=self.ctx):
            return operations.void_ticket.__wrapped__(
                SimpleNamespace(pnr="AAAAAA", ticket_number=self.number, cancel_itinerary=True, also_voiding=[]), None, SimpleNamespace(user_id="1"))

    def lost_void(self):
        self.svc.void_ticket.side_effect = SupplierError("HTTP 502", outcome_unknown=True)
        with self.assertRaises(SupplierError):
            self.void()

    def check(self, live, minutes_ago=60):
        """live: True / False as the airline lists the ticket, None when it isn't listed at all."""
        listed = [] if live is None else [{"ticket_number": self.number, "live": live}]
        self.svc.ticket_status.return_value = {"tickets": listed}
        with mock.patch.object(outcomes, "_age_minutes", return_value=minutes_ago), \
                mock.patch("app.helpers.flight.logger.get_booking_snapshot", return_value=self.snapshot):
            return outcomes.resolve_pending(service_for=lambda row: self.svc)

    def test_nothing_is_paid_back_until_the_airline_answers(self):
        self.lost_void()
        self.assertWallet(self.agency_id, 200000 - NET)
        self.assertTrue(outcomes.is_open(self.booking_id))
        with self.assertRaises(BookingBusyError):
            self.void()
        self.assertFalse(outcomes.return_is_open(self.booking_id, "another passenger's ticket"))

    def test_a_voided_ticket_is_paid_back_and_its_seats_released(self):
        self.lost_void()
        self.assertEqual(self.check(live=False, minutes_ago=1)["voided"], 1)
        self.assertWallet(self.agency_id, 200000)
        self.assertTrue(self.svc.cancel_itinerary.called)
        self.assertFalse(outcomes.is_open(self.booking_id))

        self.assertEqual(self.check(live=False)["voided"], 0)
        self.assertWallet(self.agency_id, 200000)

    def test_a_ticket_that_is_still_live_keeps_its_charge(self):
        self.lost_void()
        self.assertEqual(self.check(live=True, minutes_ago=5)["unknown"], 1)      # the airline may still be working
        self.assertEqual(self.check(live=True)["released"], 1)
        self.assertWallet(self.agency_id, 200000 - NET)
        self.assertFalse(self.svc.cancel_itinerary.called)
        self.assertFalse(outcomes.return_is_open(self.booking_id, self.number))     # it can be voided again

    def test_a_ticket_the_airline_no_longer_lists_waits_for_a_person(self):
        self.lost_void()
        self.assertEqual(self.check(live=None)["manual"], 1)
        self.assertWallet(self.agency_id, 200000 - NET)

    def test_a_refused_void_is_not_watched(self):
        self.svc.void_ticket.side_effect = SupplierError("HTTP 400")
        with self.assertRaises(SupplierError):
            self.void()
        self.assertFalse(outcomes.is_open(self.booking_id))

    def test_seats_that_stay_booked_are_told(self):
        self.svc.cancel_itinerary.side_effect = SupplierError("HTTP 500")
        body = self.void()
        self.assertEqual((body["status"], body["itinerary_cancelled"]), ("success", False))
        self.assertIn("The seats are still booked", body["warning"])
        self.assertWallet(self.agency_id, 200000)
