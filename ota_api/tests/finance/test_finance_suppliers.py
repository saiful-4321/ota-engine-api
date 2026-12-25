"""Supplier accounts (BSP, prepaid, credit), their payments, and ADM / ACM memos."""

import unittest

from app.helpers.finance import booking, memos, postings
from app.helpers.finance.money import D

from tests.finance.finance_db import GROSS, NET, FinanceTestCase


class SupplierAccountTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=200000)

    def issue(self, **options) -> int:
        booking_id = self.booking(self.agency_id, **options)
        booking.settle_issue(booking_id, self.agency_id, NET, "BDT", self.ctx)
        return booking_id

    def test_a_prepaid_ticket_draws_the_deposit_and_its_refund_is_receivable(self):
        prepaid = self.supplier_account("prepaid", deposit=50000)
        booking_id = self.issue()
        self.assertSupplierBalance(prepaid, 50000 - 37200)

        booking.refund_tickets(booking_id, self.tickets(booking_id), GROSS, "BDT", self.ctx)
        self.assertEqual(self.accounts()["1310"], D(37200))   # the fare less the commission the airline takes back

        postings.supplier_event("supplier_refund_received", prepaid, 37200, self.approval("supplier_refund_received"), None, self.ctx)
        self.assertNotIn("1310", self.accounts())
        self.assertSupplierBalance(prepaid, 50000)

    def test_a_short_prepaid_deposit_stops_the_issue(self):
        self.supplier_account("prepaid", deposit=NET - 1)
        booking_id = self.booking(self.agency_id)
        self.assertRefused("supplier_deposit_short", booking.prepare_issue, booking_id, self.agency_id, NET, "BDT", self.ctx)
        self.assertWallet(self.agency_id, 200000)

    def test_a_full_credit_line_stops_the_issue(self):
        self.supplier_account("credit", credit_limit=70000)
        self.issue()
        self.assertRefused("supplier_credit_exceeded", booking.prepare_issue, self.booking(self.agency_id), self.agency_id,
                           NET, "BDT", self.ctx)

    def test_the_account_of_the_ticketing_pcc_is_used_before_the_default(self):
        default = self.supplier_account("bsp")
        other = self.supplier_account("bsp", pcc="X1Y2", is_default=0)
        booking_id = self.booking(self.agency_id)
        self.execute("UPDATE at_bookings SET pcc = 'X1Y2' WHERE id = :b", b=booking_id)

        booking.settle_issue(booking_id, self.agency_id, NET, "BDT", self.ctx)
        self.assertSupplierBalance(default, 0)
        self.assertSupplierBalance(other, 37200)

    def test_a_payment_needs_its_approval_and_posts_once(self):
        bsp = self.supplier_account("bsp")
        self.issue()
        pay = lambda approval: postings.supplier_event("supplier_remittance", bsp, 37200, approval, "BSP-1", self.ctx)

        self.assertRefused("no_approval", pay, None)
        self.assertRefused("no_approval", pay, self.approval("supplier_remittance", status="rejected"))
        self.assertRefused("no_approval", pay, self.approval("supplier_topup"))

        approval = self.approval("supplier_remittance")
        self.assertEqual([pay(approval)["status"], pay(approval)["status"]], ["posted", "already_posted"])
        self.assertSupplierBalance(bsp, 0)

    def test_a_payment_must_suit_the_account_type(self):
        self.assertRefused("wrong_settlement_type", postings.supplier_event, "supplier_topup", self.supplier_account("bsp"), 100,
                           self.approval("supplier_topup"), None, self.ctx)

    def test_an_incentive_is_income_when_earned_and_cash_when_received(self):
        bsp = self.supplier_account("bsp")
        for event in ("incentive_accrual", "incentive_received"):
            postings.supplier_event(event, bsp, 900, self.approval(event), None, self.ctx)
        self.assertAccounts({"1100": 200900, "2100": -200000, "4110": -900})
        self.assertSupplierBalance(bsp, 0)

    def test_a_ticket_without_a_supplier_account_is_refused(self):
        booking_id = self.booking(self.agency_id)
        self.assertRefused("no_supplier_account", booking.prepare_issue, booking_id, self.agency_id, NET, "BDT", self.ctx)
        self.assertWallet(self.agency_id, 200000)

    def test_an_inactive_account_does_not_count(self):
        self.supplier_account("bsp", is_active=0)
        booking_id = self.booking(self.agency_id)
        self.assertRefused("no_supplier_account", booking.prepare_issue, booking_id, self.agency_id, NET, "BDT", self.ctx)


class MemoTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=10000)
        self.bsp = self.supplier_account("bsp")

    def memo(self, memo_type, account=None) -> int:
        memo_id = self.insert("fin_memos", uuid=f"{memo_type}-{account}", memo_type=memo_type, memo_no="M1", reason="Wrong fare",
                              supplier_account_id=account or self.bsp, amount=5000, agency_id=self.agency_id, status="recorded")
        memos.record(memo_id, self.ctx)
        memos.record(memo_id, self.ctx)   # a repeat posts nothing more
        return memo_id

    def test_an_adm_is_our_loss_until_the_agency_is_charged(self):
        memo = self.memo("adm")
        self.assertSupplierBalance(self.bsp, 5000)
        self.assertEqual(self.accounts()["5200"], D(5000))

        self.assertRefused("no_approval", memos.settle, memo, "recover", None, self.ctx)
        memos.settle(memo, "recover", self.approval("memo_settlement"), self.ctx)
        self.assertWallet(self.agency_id, 5000)
        self.assertNotIn("5200", self.accounts())
        self.assertEqual(memos.settle(memo, "absorb", None, self.ctx)["status"], "already_settled")

    def test_an_absorbed_adm_stays_our_loss(self):
        memos.settle(self.memo("adm"), "absorb", None, self.ctx)
        self.assertEqual(self.accounts()["5200"], D(5000))
        self.assertWallet(self.agency_id, 10000)

    def test_an_acm_can_be_passed_on_to_the_agency(self):
        memo = self.memo("acm")
        self.assertSupplierBalance(self.bsp, -5000)
        self.assertRefused("bad_decision", memos.settle, memo, "recover", None, self.ctx)

        memos.settle(memo, "pass_on", self.approval("memo_settlement"), self.ctx)
        self.assertWallet(self.agency_id, 15000)
        self.assertNotIn("4110", self.accounts())

    def test_an_adm_on_a_prepaid_account_lowers_the_deposit(self):
        prepaid = self.supplier_account("prepaid", supplier_id=2, deposit=20000)
        self.memo("adm", prepaid)
        self.assertSupplierBalance(prepaid, 15000)
        self.assertEqual(self.accounts()["1300"], D(15000))
        self.assertNotIn("2200", self.accounts())

    def test_an_acm_on_a_prepaid_account_raises_the_deposit(self):
        prepaid = self.supplier_account("prepaid", supplier_id=2, deposit=20000)
        self.memo("acm", prepaid)
        self.assertSupplierBalance(prepaid, 25000)

    def test_after_an_adm_the_smaller_deposit_stops_the_issue(self):
        prepaid = self.supplier_account("prepaid", supplier_id=2, deposit=40000)
        self.memo("adm", prepaid)
        agency_id = self.agency(deposit=200000)
        self.assertRefused("supplier_deposit_short", booking.prepare_issue, self.booking(agency_id, supplier_id=2), agency_id,
                           NET, "BDT", self.ctx)
