"""Only a live ticket of this booking is voided, refunded or reissued: anything else is refused before the airline is asked."""

import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from app.helpers.flight import operations
from app.models.flight_schemas import (
    ExchangeQuoteRequest, ExchangeTicketRequest, RefundQuoteRequest, RefundTicketRequest, VoidTicketRequest,
)
from tests.pricing.test_full_breakdown import caller

STAFF = caller(11, 1)
LIVE, SECOND, OTHER_BOOKING = "1571234567890", "1571234567891", "9979999999999"
NOT_LIVE = ("VOIDED", "REFUNDED", "EXCHANGED", "REISSUE_PENDING")


def snapshot(statuses, reissued=()):
    live = [n for n, status in statuses.items() if status in ("ISSUED", "REISSUE_PENDING")]
    return {"booking_id": 5, "agency_id": 1, "status": "TICKETED", "supplier_id": 1, "ticket_statuses": statuses,
            "issued_tickets": live, "inactive_tickets": [n for n in statuses if n not in live],
            "reissued_tickets": list(reissued)}


class TicketRulesTest(unittest.TestCase):
    def setUp(self):
        self.airline = mock.Mock(integration_provider="sabre", supplier_code="S1", EXCHANGES_ALL_TRAVELLERS=False,
                                 config=SimpleNamespace(supplier_id=1, raw_config={}))
        self.airline.void_ticket.return_value = {}
        self.airline.issued_tickets.return_value = [OTHER_BOOKING]     # the airline's own list never makes a ticket ours
        self.airline.quote_refund.return_value = {"refundable": True, "amount": 9000, "penalty": 0, "currency": "BDT"}
        self.booking = snapshot({LIVE: "ISSUED"})
        self.hooks = self.patch("money_hooks")
        self.log_status = self.patch("log_ticket_status_change", return_value=True)
        self.log_refund = self.patch("log_refund", return_value=True)
        self.patch("get_booking_snapshot", side_effect=lambda pnr: self.booking)
        self.patch("resolve_request_service", return_value=self.airline)
        self.patch("format_refund_response", side_effect=lambda *a: {"status": "success"})
        self.patch("authorize_job")

    def patch(self, name, **kwargs):
        patcher = mock.patch.object(operations, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def void(self, number=LIVE, who=STAFF):
        return operations.void_ticket(VoidTicketRequest(pnr="ABC123", ticket_number=number, cancel_itinerary=False), None, who)

    def refund(self, *numbers):
        return operations.refund_ticket(RefundTicketRequest(pnr="ABC123", ticket_numbers=numbers or [LIVE],
                                                            confirmed_refund_amount=9000), None, STAFF)

    def quote_refund(self, number=LIVE):
        return operations.quote_refund(RefundQuoteRequest(pnr="ABC123", ticket_numbers=[number]), None, STAFF)

    def quote_reissue(self, number=LIVE):
        return operations.quote_exchange(ExchangeQuoteRequest(pnr="ABC123", original_ticket_number=number,
                                                              new_flight_segments=[{}]), None, STAFF)

    def assertRefused(self, words, action, *args):
        self.airline.reset_mock()
        with self.assertRaisesRegex(ValueError, words):
            action(*args)
        self.assertEqual(self.airline.method_calls, [])
        self.assertEqual(self.hooks.method_calls, [])

    def test_a_live_ticket_is_voided_and_refunded(self):
        self.assertEqual(self.void()["status"], "success")
        self.assertEqual(self.refund()["status"], "success")

    def test_only_our_staff_say_that_the_airline_cancelled(self):
        cancelled = RefundTicketRequest(pnr="ABC123", ticket_numbers=[LIVE], confirmed_refund_amount=9000, airline_cancelled=True)
        agency_user = replace(STAFF, is_our_staff=False)
        for action in (operations.refund_ticket, operations.quote_refund):
            with self.assertRaisesRegex(PermissionError, "Only our staff"):
                action(cancelled, None, agency_user)
        self.assertEqual(self.airline.method_calls, [])

        operations.refund_ticket(cancelled, None, replace(STAFF, is_our_staff=True))
        self.assertTrue(self.hooks.refunded.call_args.kwargs["airline_cancelled"])
        self.assertTrue(self.log_refund.call_args.kwargs["airline_cancelled"])

    def test_a_ticket_of_another_booking_is_refused(self):
        for action in (self.void, self.refund, self.quote_refund, self.quote_reissue):
            with self.subTest(action=action.__name__):
                self.assertRefused("not on this booking", action, OTHER_BOOKING)
        self.assertRefused("not on this booking", self.refund, LIVE, OTHER_BOOKING)

    def test_a_ticket_that_is_not_live_is_refused(self):
        for status in NOT_LIVE:
            self.booking = snapshot({LIVE: status})
            for action in (self.void, self.refund, self.quote_refund, self.quote_reissue):
                with self.subTest(status=status, action=action.__name__):
                    self.assertRefused("Retry reissue" if status == "REISSUE_PENDING" else status.lower(), action)

    def test_a_background_job_cannot_void_on_a_pnr_we_do_not_know(self):
        self.booking = None
        self.assertRefused("not on this booking", self.void, LIVE, operations.BACKGROUND)

    def test_a_number_typed_with_a_dash_still_counts_as_the_voided_ticket(self):
        self.airline.issued_tickets.return_value = []
        self.assertEqual(self.void("157-1234567890")["remaining_tickets"], [])

    def test_a_number_kept_with_a_dash_is_found_and_updated_as_it_is_kept(self):
        kept = "157-1234567890"
        self.booking = snapshot({kept: "ISSUED"})
        self.airline.issued_tickets.return_value = []

        self.assertEqual(self.void()["remaining_tickets"], [])
        self.assertEqual(self.log_status.call_args.args[1], [kept])
        self.assertEqual(self.hooks.voided.call_args.args[1], [kept])
        self.refund()
        self.assertEqual(self.log_refund.call_args.args[1], [kept])
        self.assertEqual(self.hooks.refunded.call_args.args[1], [kept])

    # ── Reissue ──────────────────────────────────────────────────────────
    def test_only_its_own_retry_may_reissue_a_pending_ticket(self):
        pending = snapshot({LIVE: "REISSUE_PENDING"})
        self.assertEqual(operations.assert_reissuable(pending, LIVE, allow_pending=True), LIVE)
        with self.assertRaisesRegex(ValueError, "Retry reissue"):
            operations.assert_reissuable(pending, LIVE)

    def test_a_retry_of_the_stored_reissue_reaches_the_airline(self):
        self.booking = snapshot({LIVE: "REISSUE_PENDING"})
        saved = {"original_ticket_number": LIVE, "supplier_code": "S1", "pqr_number": 3, "amount": 100, "currency": "BDT",
                 "hold_placed": True, "new_flight_segments": []}
        self.airline.exchange_ticket.side_effect = RuntimeError("reached")
        self.hooks.is_unknown_outcome.return_value = False
        for name in ("lock_quote", "unlock_quote"):
            self.patch(name)
        self.patch("load_quote_result", return_value=None)
        self.patch("load_quote", return_value=saved)
        self.patch("resolve_booking_supplier", return_value=self.airline)

        with self.assertRaisesRegex(RuntimeError, "reached"):
            operations.exchange_ticket(ExchangeTicketRequest(pnr="ABC123", original_ticket_number=LIVE, quote_id="Q",
                                                             confirmed_amount=100), STAFF)

    def test_one_of_two_tickets_on_the_same_flights_is_not_reissued(self):
        out, back = {"id": 1, "origin": "DAC", "destination": "DXB"}, {"id": 2, "origin": "DXB", "destination": "DAC"}
        self.booking = snapshot({LIVE: "ISSUED", SECOND: "ISSUED"})
        for flights in ({}, {LIVE: [out, back], SECOND: [back]}):      # no coupon records: any flight may be shared
            self.booking["open_flights"] = flights
            self.assertRefused("split the PNR first", self.quote_reissue)
        self.airline.quote_exchange.assert_not_called()

        self.booking["open_flights"] = {LIVE: [out], SECOND: [back]}
        operations.refuse_shared_flights(self.airline, self.booking, LIVE, None)
        self.airline.EXCHANGES_ALL_TRAVELLERS = True
        self.booking["open_flights"] = {}
        operations.refuse_shared_flights(self.airline, self.booking, LIVE, None)

    # ── Void of a reissued ticket ────────────────────────────────────────
    def test_a_reissued_ticket_is_refunded_but_never_voided(self):
        self.booking = snapshot({LIVE: "EXCHANGED", SECOND: "ISSUED"}, reissued=[SECOND])
        for who in (STAFF, operations.BACKGROUND):
            self.assertRefused("was reissued, so it can't be voided here", self.void, SECOND, who)
        self.assertEqual(self.refund(SECOND)["status"], "success")

    def test_the_other_ticket_of_that_booking_is_still_voided(self):
        self.booking = snapshot({LIVE: "ISSUED", SECOND: "ISSUED"}, reissued=[SECOND])
        self.assertEqual(self.void(LIVE)["status"], "success")

    # ── Unpaid pay-later tickets ─────────────────────────────────────────
    def cancel_unpaid(self, mode):
        return operations.cancel_unpaid({"pnr_code": "ABC123", "mode": mode})

    def test_the_deadline_job_leaves_a_booking_with_a_reissued_ticket_to_our_staff(self):
        self.booking = snapshot({LIVE: "ISSUED", SECOND: "ISSUED"}, reissued=[SECOND])
        self.assertRefused("was reissued", self.cancel_unpaid, "void")      # the first ticket isn't voided either
        self.assertEqual(self.cancel_unpaid("refund")["status"], "refunded")

    def test_the_deadline_job_leaves_a_pending_reissue_to_our_staff(self):
        self.booking = snapshot({LIVE: "ISSUED", SECOND: "REISSUE_PENDING"})
        for mode in ("void", "refund"):
            self.assertRefused("Retry reissue", self.cancel_unpaid, mode)

    def test_the_deadline_job_voids_every_live_ticket(self):
        self.booking = snapshot({LIVE: "ISSUED", SECOND: "ISSUED"})
        self.assertEqual(self.cancel_unpaid("void"), {"status": "voided", "tickets": [LIVE, SECOND]})


if __name__ == "__main__":
    unittest.main()
