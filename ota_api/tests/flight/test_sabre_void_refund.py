"""Sabre's real answers to a void and a refund quote (recorded in the sandbox)."""
import unittest
from types import SimpleNamespace
from unittest import mock

from app.utils.flight.errors import SupplierError
from app.helpers.flight.registry import SabreFlightService

TICKET = "9974883801755"
OTHER_TICKET = "9974883801756"


def penalty(applicability, amount):
    return {"applicability": applicability, "penalty": {"amount": amount, "currencyCode": "BDT"}, "source": "Category 33"}


class SabreVoidRefundTest(unittest.TestCase):
    def setUp(self):
        self.service = SabreFlightService.__new__(SabreFlightService)

    def answer(self, body):
        patcher = mock.patch.object(SabreFlightService, "_post", return_value=body)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def void(self):
        return self.service.void_ticket(SimpleNamespace(pnr="SBVVHW", ticket_number=TICKET))

    def quote(self, *tickets):
        self.answer({"tickets": list(tickets)})
        return self.service.quote_refund(SimpleNamespace(pnr="SBVVHW", ticket_numbers=[t["number"] for t in tickets]))

    def test_a_void_names_the_ticket_and_never_the_pnr(self):
        post = self.answer({"voidedTickets": [TICKET]})
        self.void()
        self.assertEqual(post.call_args.args[1], {"tickets": [TICKET]})

    def test_a_refused_void_is_an_error_with_the_reason(self):
        self.answer({"errors": [{"category": "WARNING", "type": "NO_TICKETS_VOIDED", "description": "No tickets voided"}]})
        with self.assertRaisesRegex(SupplierError, "No tickets voided") as caught:
            self.void()
        self.assertFalse(caught.exception.outcome_unknown)

    def test_a_warning_on_a_voided_ticket_is_no_failure(self):
        self.answer({"voidedTickets": [TICKET], "errors": [{"category": "WARNING", "description": "Late"}]})
        self.assertEqual(self.void()["errors"], [])

    def test_a_ticket_has_one_penalty_not_before_and_after_departure_together(self):
        quote = self.quote({"number": TICKET, "isRefundable": True, "refundPenalties": [
            penalty("AFTER_DEPARTURE", "40000.0"), penalty("BEFORE_DEPARTURE", "37485.0")]})
        self.assertEqual((quote["penalty"], quote["currency"]), (37485.0, "BDT"))

    def test_the_penalties_of_two_tickets_are_added(self):
        both = [penalty("BEFORE_DEPARTURE", "1000.0"), penalty("AFTER_DEPARTURE", "1500.0")]
        quote = self.quote({"number": TICKET, "isRefundable": True, "refundPenalties": both},
                           {"number": OTHER_TICKET, "isRefundable": True, "refundPenalties": both})
        self.assertEqual(quote["penalty"], 2000.0)
