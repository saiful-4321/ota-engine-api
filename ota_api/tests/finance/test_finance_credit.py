"""Ways to buy without enough deposit: pay later, loans and deposits in clearing. And opening balances."""

import datetime

from app.helpers.finance import booking, limits, paylater, postings
from app.helpers.finance.money import D

from tests.finance.finance_db import GROSS, NET, FinanceTestCase


class PayLaterRulesTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=100000)
        self.booking_id = self.booking(self.agency_id)

    def plan(self, upfront=None, mode=None, booking_id=None, agency_id=None):
        return paylater.plan_for(booking_id or self.booking_id, agency_id or self.agency_id, GROSS, "BDT", upfront, mode)

    def test_it_is_off_until_the_credit_rules_allow_it(self):
        self.assertRefused("pay_later_not_allowed", self.plan)
        self.credit_rules(pay_later_refund_mode=0)
        self.assertRefused("pay_later_not_allowed", self.plan, mode="refund")
        sub = self.agency(parent=self.agency_id)
        self.assertRefused("pay_later_not_allowed", self.plan, agency_id=sub)

    def test_the_deadline_leaves_time_to_cancel(self):
        self.credit_rules(pay_later_void_buffer_hours=3, pay_later_refund_deadline_days=7)
        self.assertEqual(self.plan()["deadline_at"], datetime.datetime(2026, 12, 16, 20, 59))
        self.assertEqual(self.plan(mode="refund")["deadline_at"], self.now + datetime.timedelta(days=23))

    def test_refund_mode_needs_the_upfront_and_its_buffer(self):
        self.credit_rules(pay_later_refund_upfront_percent=25, pay_later_upfront_buffer_percent=10)
        self.assertEqual(self.plan(mode="refund")["upfront"], D(11000))
        self.assertRefused("pay_later_upfront_low", self.plan, 10999, "refund")

    def test_it_is_refused_close_to_departure_or_late_in_the_day(self):
        self.credit_rules(pay_later_min_days_before_departure=3, pay_later_void_buffer_hours=3)
        soon = self.booking(self.agency_id, departure_days=2)
        self.assertRefused("pay_later_too_close", self.plan, booking_id=soon)
        self.now = self.now.replace(hour=20, minute=45)
        self.assertRefused("pay_later_too_late", self.plan)

    def unpaid(self, status, outstanding=0):
        booking_id = self.booking(self.agency_id)
        self.insert("fin_pay_later", booking_id=booking_id, agency_id=self.agency_id, mode="void", price=GROSS,
                    upfront=0, outstanding=outstanding, status=status, deadline_at=self.now, updated_at=self.now)

    def test_it_stops_after_too_many_defaults(self):
        self.credit_rules(pay_later_max_defaults=2)
        self.unpaid("voided")
        self.plan()
        self.unpaid("refunded")
        self.assertRefused("pay_later_blocked", self.plan)
        self.execute("UPDATE fin_pay_later SET updated_at = :old", old=self.now - datetime.timedelta(days=31))
        self.plan()   # old defaults are forgotten after 30 days

    def test_the_unpaid_total_and_the_whole_exposure_are_limited(self):
        self.credit_rules(pay_later_limit=50000)
        self.unpaid("open", 10000)
        self.plan()
        self.unpaid("open", 1)
        self.assertRefused("pay_later_limit", self.plan)

        self.execute("UPDATE fin_credit_tiers SET pay_later_limit = 0, exposure_cap = 60000")
        self.plan()
        self.execute("UPDATE fin_wallets SET credit_limit = 10000")
        self.assertRefused("exposure_cap", self.plan)


class PayLaterMoneyTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=50000)
        self.supplier_account("bsp")
        self.booking_id = self.booking(self.agency_id)
        self.later = {"mode": "void", "upfront": D(8620), "deadline_at": self.now + datetime.timedelta(hours=5),
                      "departure_at": self.now + datetime.timedelta(days=30)}
        booking.settle_issue(self.booking_id, self.agency_id, NET, "BDT", self.ctx, pay_later=self.later)

    def status(self):
        return self.query("SELECT status FROM fin_pay_later")[0]["status"]

    def cancel(self, row):
        booking.reverse_tickets(row["booking_id"], self.tickets(row["booking_id"]), True, self.ctx)

    def test_only_the_upfront_is_taken_and_the_rest_is_receivable(self):
        self.assertWallet(self.agency_id, 50000 - 8620)
        self.assertEqual(self.accounts()["1210"], D(30000))

    def test_the_rest_is_collected_once(self):
        self.assertEqual([paylater.collect(self.booking_id, self.ctx)["status"] for _ in range(2)], ["paid", "already_paid"])
        self.assertWallet(self.agency_id, 50000 - NET)
        self.assertNotIn("1210", self.accounts())

    def test_a_void_returns_the_upfront_and_clears_the_receivable(self):
        self.cancel({"booking_id": self.booking_id})
        self.assertWallet(self.agency_id, 50000)
        self.assertEqual((self.status(), self.accounts().get("1210")), ("voided", None))

    def test_a_refund_settles_the_receivable_before_the_wallet(self):
        result = booking.refund_tickets(self.booking_id, self.tickets(self.booking_id), GROSS, "BDT", self.ctx)
        self.assertEqual(D(result["tiers"][0]["to_wallet"]), D(8000))   # 38,000 − 30,000 still owed
        self.assertWallet(self.agency_id, 50000 - 8620 + 8000)
        self.assertEqual(self.status(), "refunded")

    def test_the_deadline_job_waits_then_collects(self):
        self.assertEqual(paylater.run_deadlines(self.cancel), {"collected": 0, "cancelled": 0, "escalated": 0})
        self.now += datetime.timedelta(hours=6)
        self.assertEqual(paylater.run_deadlines(self.cancel)["collected"], 1)
        self.assertWallet(self.agency_id, 50000 - NET)

    def test_the_deadline_job_cancels_without_money_and_escalates_a_failure(self):
        postings.wallet_movement(self.wallet(self.agency_id)["id"], -40000, "Withdrawal", "Out", "1100", "out", self.ctx)
        self.now += datetime.timedelta(hours=6)

        def airline_is_down(row):
            raise RuntimeError("down")

        self.assertEqual(paylater.run_deadlines(airline_is_down)["escalated"], 1)
        self.assertEqual(self.status(), "escalated")
        self.assertEqual(paylater.run_deadlines(self.cancel)["cancelled"], 1)   # tried again on the next run
        self.assertEqual(self.status(), "voided")
        self.assertWallet(self.agency_id, 10000)


class LimitRequestTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=1000)

    def request(self, request_type, amount, **more) -> int:
        return self.insert("fin_limit_requests", uuid=f"{request_type}-{amount}", number="LR-1", agency_id=self.agency_id,
                           wallet_id=self.wallet(self.agency_id)["id"], type=request_type, requested_amount=amount,
                           status="submitted", **more)

    def loan(self) -> int:
        request = self.request("loan", 100000, tenure_days=15)
        limits.loan_disburse(request, self.approval("loan_request", target=(limits.REQUEST_MODEL, request)), 100000, 15, 1,
                             self.ctx)
        return request

    def test_a_loan_needs_its_approval_and_at_most_the_requested_amount(self):
        request = self.request("loan", 100000, tenure_days=15)
        self.assertRefused("no_approval", limits.loan_disburse, request, None, 100000, 15, 1, self.ctx)
        self.assertRefused("bad_amount", limits.loan_disburse, request,
                           self.approval("loan_request", target=(limits.REQUEST_MODEL, request)), 100001, 15, 1, self.ctx)
        self.assertWallet(self.agency_id, 1000)

    def test_a_loan_is_credited_less_its_fee(self):
        request = self.loan()
        self.assertWallet(self.agency_id, 1000 + 100000 - 1000)
        self.assertEqual((self.accounts()["1200"], self.accounts()["4300"]), (D(100000), D(-1000)))
        self.assertEqual(str(self.row("fin_limit_requests", request)["due_date"]), "2026-12-31")

    def test_a_loan_is_recovered_on_its_due_date_even_below_zero(self):
        request = self.loan()
        postings.wallet_movement(self.wallet(self.agency_id)["id"], -40000, "Withdrawal", "Out", "1100", "out", self.ctx)
        self.assertEqual(limits.recover_loans(datetime.date(2026, 12, 30))["recovered"], 0)

        self.assertEqual(limits.recover_loans(datetime.date(2026, 12, 31)), {"recovered": 1, "negative_wallets": 1})
        self.assertEqual(limits.recover_loans(datetime.date(2026, 12, 31))["recovered"], 0)
        self.assertWallet(self.agency_id, -40000)
        self.assertEqual(self.row("fin_limit_requests", request)["status"], "repaid")

    def cheque(self) -> int:
        request = self.request("deposit_in_clearing", 50000, method="cheque", reference="C1")
        limits.deposit_clearing_credit(request, self.approval("deposit_clearing_request", target=(limits.REQUEST_MODEL, request)),
                                       40000, self.ctx)
        self.assertWallet(self.agency_id, 41000)
        self.assertEqual(self.accounts()["1105"], D(40000))
        return request

    def test_one_loan_approval_cannot_pay_another_loan(self):
        first = self.loan()
        second = self.insert("fin_limit_requests", uuid="loan-2", number="LR-2", agency_id=self.agency_id,
                             wallet_id=self.wallet(self.agency_id)["id"], type="loan", requested_amount=100000,
                             status="submitted", tenure_days=15)
        approval_of_first = self.approval("loan_request", target=(limits.REQUEST_MODEL, first))

        self.assertRefused("no_approval", limits.loan_disburse, second, approval_of_first, 100000, 15, 1, self.ctx)
        self.assertWallet(self.agency_id, 1000 + 100000 - 1000)

    def withdraw(self, amount) -> int:
        return self.insert("fin_transactions", uuid=f"tx-out-{amount}", wallet_id=self.wallet(self.agency_id)["id"],
                           type="Withdrawal", status="pending", amount=-amount, balance_after=0, maker_id=1,
                           description="Out")

    def test_loan_money_cannot_be_withdrawn(self):
        self.loan()   # 1,000 own money, less the 1,000 loan fee: nothing of its own is left
        self.assertRefused("insufficient_funds", postings.approve_transaction, self.withdraw(500), 2, None, self.ctx)

    def test_uncleared_cheque_credit_cannot_be_withdrawn(self):
        self.cheque()
        self.assertRefused("insufficient_funds", postings.approve_transaction, self.withdraw(1001), 2, None, self.ctx)
        postings.approve_transaction(self.withdraw(1000), 2, None, self.ctx)
        self.assertWallet(self.agency_id, 40000)

    def test_a_cleared_cheque_adds_the_rest(self):
        request = self.cheque()
        limits.deposit_cleared(request, self.ctx)
        self.assertWallet(self.agency_id, 51000)
        self.assertAccounts({"1100": 51000, "2100": -51000})
        self.assertRefused("not_credited", limits.deposit_bounced, request, 500, self.ctx)

    def test_a_bounced_cheque_takes_the_credit_back_with_a_fee(self):
        limits.deposit_bounced(self.cheque(), 500, self.ctx)
        self.assertWallet(self.agency_id, 500)
        self.assertAccounts({"1100": 1000, "2100": -500, "4300": -500})


class OpeningBalanceTest(FinanceTestCase):
    def post(self, agency_id, amount, approval=True):
        wallet_id = self.wallet(agency_id)["id"]
        return postings.opening_balance(wallet_id, amount, None,
                                        self.approval("opening_balance", target=("wallet", wallet_id)) if approval else None,
                                        self.ctx)

    def test_it_is_posted_once_against_opening_balances(self):
        agency_id = self.agency()
        self.assertRefused("no_approval", self.post, agency_id, 7000, approval=False)
        self.post(agency_id, 7000)
        self.assertEqual(self.post(agency_id, 9000)["status"], "already_posted")
        self.assertAccounts({"2100": -7000, "3000": 7000})

    def test_an_agency_may_start_in_debt(self):
        agency_id = self.agency()
        self.post(agency_id, -2500)
        self.assertWallet(agency_id, -2500)

    def test_sub_agents_have_none(self):
        self.assertRefused("not_main_agency", self.post, self.agency(parent=self.agency()), 100)
