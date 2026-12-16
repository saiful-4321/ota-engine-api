"""Reissue residuals: what is left when the new fare is lower is kept aside, then split with an approval."""

from unittest import mock

from app.helpers.finance import booking, hooks, queue, residuals
from app.helpers.finance.money import D
from app.helpers.finance.store import finance_transaction

from tests.finance.finance_db import NET, FinanceTestCase


class ResidualTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=100000)

    def residual(self, settlement_type="bsp", **changes):
        self.account_id = self.supplier_account(settlement_type, deposit=50000 if settlement_type == "prepaid" else 0)
        self.booking_id = self.booking(self.agency_id)
        booking.settle_issue(self.booking_id, self.agency_id, NET, "BDT", self.ctx)
        self.details = {"booking_id": self.booking_id, "agency_id": self.agency_id, "quote_id": "Q1",
                        "old_ticket_number": self.tickets(self.booking_id)[0], "new_ticket_number": "NEW",
                        "amount": -3000, "currency": "BDT", "refundable": True, **changes}
        return residuals.record_residual(None, **self.details)

    def settle(self, residual_id, to_agent):
        return residuals.settle(residual_id, to_agent, self.approval("residual_settlement"), self.ctx)

    def test_a_returned_residual_is_held_once(self):
        first = self.residual()
        again = residuals.record_residual(None, **self.details)

        self.assertEqual((first["status"], again["id"], D(first["amount_base"])), ("held", first["id"], D(3000)))
        self.assertEqual(self.accounts()["2150"], D(-3000))
        self.assertSupplierBalance(self.account_id, 37200 - 3000)
        self.assertWallet(self.agency_id, 100000 - NET)

    def test_a_prepaid_supplier_owes_it_as_a_refund(self):
        self.residual("prepaid")
        self.assertEqual(self.accounts()["1310"], D(3000))

    def test_a_foreign_residual_is_kept_in_taka(self):
        self.insert("currencies", code="BDT", exchange_rate=1)
        self.insert("currencies", code="USD", exchange_rate="0.008")
        self.assertEqual(D(self.residual(amount=20, currency="USD")["amount_base"]), D(2500))

    def test_one_the_airline_keeps_has_no_entry(self):
        self.assertEqual(self.residual(refundable=False)["status"], "forfeited")
        self.assertNotIn("2150", self.accounts())

    def test_an_assumed_one_waits_for_a_person(self):
        waiting = self.residual(refundable_source="assumed")
        self.assertEqual(waiting["status"], "awaiting_confirmation")
        self.assertNotIn("2150", self.accounts())

        residuals.confirm(waiting["id"], "returned", self.ctx)
        self.assertEqual(self.accounts()["2150"], D(-3000))
        self.assertRefused("not_awaiting", residuals.confirm, waiting["id"], "kept", self.ctx)

    def test_it_is_split_between_the_agency_and_us(self):
        held = self.residual()
        self.assertRefused("bad_amount", self.settle, held["id"], 3001)
        self.assertRefused("no_approval", residuals.settle, held["id"], 1000,
                           self.approval("residual_settlement", status="rejected"), self.ctx)

        self.settle(held["id"], 1000)
        self.assertWallet(self.agency_id, 100000 - NET + 1000)
        self.assertEqual((self.accounts()["4310"], self.accounts().get("2150")), (D(-2000), None))
        self.assertRefused("already_settled", self.settle, held["id"], 1000)

    def test_all_of_it_can_go_to_either_side(self):
        self.settle(self.residual()["id"], 0)
        self.assertWallet(self.agency_id, 100000 - NET)
        self.assertEqual(self.accounts()["4310"], D(-3000))

    def test_a_held_one_can_be_reversed_with_a_reason(self):
        held = self.residual()
        self.assertRefused("reason_required", residuals.reverse, held["id"], " ", self.ctx)
        residuals.reverse(held["id"], "The airline kept it", self.ctx)
        self.assertNotIn("2150", self.accounts())
        self.assertRefused("not_held", self.settle, held["id"], 0)

    def test_a_failed_posting_is_queued_and_retried(self):
        with mock.patch.object(residuals, "_record", side_effect=RuntimeError("database is busy")):
            self.assertEqual(self.residual()["status"], "queued")
        self.assertEqual(queue.run_due(hooks.QUEUE_HANDLERS)["posted"], 1)
        self.assertEqual(self.accounts()["2150"], D(-3000))

    def test_the_agent_sees_the_frozen_amount_unless_the_setting_is_off(self):
        self.residual()

        def view():
            with finance_transaction() as s:
                return residuals.agent_wallet_view(s, self.agency_id)

        self.assertEqual((view()["show"], D(view()["frozen"])), (True, D(3000)))
        self.insert("fin_settings", key="show_frozen_residual_to_agent", value="0")
        self.assertFalse(view()["show"])
