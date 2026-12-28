"""An airline that voids all tickets of a PNR at once: one request, every ticket recorded and paid back."""

import unittest
from unittest import mock

from app.helpers.flight import operations
from app.models.flight_schemas import VoidTicketRequest
from app.utils.flight.errors import SupplierError

TICKETS = ["1570000000001", "1570000000002", "1570000000003"]
SNAPSHOT = {"booking_id": 5, "agency_id": 2, "supplier_id": 3, "status": "TICKETED", "issued_tickets": TICKETS,
            "ticket_statuses": {t: "ISSUED" for t in TICKETS}}


class VoidTogetherTest(unittest.TestCase):
    def setUp(self):
        self.service = mock.Mock(supplier_code="VERTEIL-BD", integration_provider="verteil")
        self.service.issued_tickets.return_value = []
        patches = mock.patch.multiple(
            operations, _booking=mock.Mock(return_value=dict(SNAPSHOT)), _refuse_while_returning=mock.DEFAULT,
            get_booking_snapshot=mock.Mock(return_value=dict(SNAPSHOT)), Context=mock.DEFAULT,
            resolve_request_service=mock.Mock(return_value=self.service), log_ticket_status_change=mock.DEFAULT,
            money_hooks=mock.DEFAULT, outcomes=mock.DEFAULT, _release_seats=mock.DEFAULT)
        self.mocks = patches.start()
        self.addCleanup(patches.stop)

    def void(self, *others):
        request = VoidTicketRequest(pnr="DRAY7W", ticket_number=TICKETS[0], also_voiding=others)
        return operations.void_ticket.__wrapped__(request, None, mock.Mock())

    def test_all_are_recorded_and_paid_back_in_one_go(self):
        self.service.void_ticket.return_value = {"voided_tickets": TICKETS}
        body = self.void(*TICKETS[1:])
        self.assertEqual((body["voided_tickets"], body["remaining_tickets"]), (TICKETS, []))
        self.assertEqual(self.mocks["money_hooks"].voided.call_args.args[:3], (5, TICKETS, True))
        self.assertEqual(self.mocks["log_ticket_status_change"].call_args.args[1], TICKETS)

    def test_other_suppliers_still_void_one(self):
        self.service.void_ticket.return_value = {}
        body = self.void(*TICKETS[1:])
        self.assertEqual((body["voided_tickets"], body["remaining_tickets"]), ([TICKETS[0]], TICKETS[1:]))
        self.assertEqual(self.mocks["money_hooks"].voided.call_args.args[:3], (5, [TICKETS[0]], False))

    def test_no_answer_keeps_a_case_for_every_ticket(self):
        error = SupplierError("x", outcome_unknown=True)
        error.tickets = TICKETS
        self.service.void_ticket.side_effect = error
        self.mocks["money_hooks"].is_unknown_outcome.return_value = True
        with self.assertRaises(SupplierError):
            self.void(*TICKETS[1:])
        cases = self.mocks["outcomes"].record_unknown.call_args_list
        self.assertEqual([case.kwargs["payload"]["ticket_number"] for case in cases], TICKETS)
        self.mocks["money_hooks"].voided.assert_not_called()

    def test_the_pay_later_deadline_voids_the_rest_only_once(self):
        with mock.patch.object(operations, "void_ticket", return_value={"status": "success", "voided_tickets": TICKETS}) as void:
            done = operations.cancel_unpaid({"pnr_code": "DRAY7W", "mode": "void"})
        self.assertEqual((void.call_count, done["tickets"]), (1, TICKETS))


if __name__ == "__main__":
    unittest.main()
