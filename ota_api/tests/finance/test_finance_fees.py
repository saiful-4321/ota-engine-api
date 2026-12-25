"""Which fee schedule applies, how it is calculated, and the fees on issue, void, refund and reissue."""

import datetime

from app.helpers.finance import booking, fees
from app.helpers.finance.money import D
from app.helpers.finance.store import finance_transaction

from tests.finance.finance_db import GROSS, NET, FinanceTestCase

DEPOSIT = 200000


class FeeScheduleTest(FinanceTestCase):
    def amount(self, event="issue", agency_id=1, base=10000, tickets=1, cap=None):
        with finance_transaction() as s:
            return fees.compute(s, event, agency_id, base, tickets, cap).amount

    def test_no_schedule_means_no_fee(self):
        self.assertEqual(self.amount(), 0)

    def test_the_agency_row_wins_then_the_newest(self):
        self.fee("issue", 300, agency_id=1)
        self.fee("issue", 100)
        self.fee("issue", 200)
        self.assertEqual((self.amount(), self.amount(agency_id=2)), (D(300), D(200)))

    def test_inactive_deleted_and_out_of_date_rows_are_ignored(self):
        day = datetime.timedelta(days=1)
        self.fee("issue", 1, is_active=0)
        self.fee("issue", 2, deleted_at=self.now)
        self.fee("issue", 3, valid_from=self.now.date() + day)
        self.fee("issue", 4, valid_to=self.now.date() - day)
        self.assertEqual(self.amount(), 0)

    def test_flat_fees_are_per_ticket_or_per_booking(self):
        self.fee("issue", 100)
        self.fee("reissue", 100, basis="per_booking")
        self.assertEqual((self.amount(tickets=3), self.amount("reissue", tickets=3)), (D(300), D(100)))

    def test_percent_fees_respect_minimum_maximum_and_cap(self):
        self.fee("refund", 2, fee_type="percent", min_amount=50, max_amount=500)
        self.assertEqual([self.amount("refund", base=b) for b in (1000, 10000, 100000)], [D(50), D(200), D(500)])
        self.assertEqual(self.amount("refund", base=1000, cap=D(30)), D(30))


class FeeMoneyTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=DEPOSIT)
        self.supplier_account("bsp")
        self.fee("issue", 100)
        self.booking_id = self.booking(self.agency_id)
        booking.prepare_issue(self.booking_id, self.agency_id, NET, "BDT", self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=NET + 100)
        booking.settle_issue(self.booking_id, self.agency_id, NET, "BDT", self.ctx)

    def test_the_issue_fee_is_income_and_is_on_the_invoice(self):
        self.assertWallet(self.agency_id, DEPOSIT - NET - 100)
        self.assertEqual(self.accounts()["4300"], D(-100))
        invoice = self.query("SELECT total FROM fin_documents WHERE doc_type = 'invoice'")[0]
        self.assertEqual(D(invoice["total"]), D(NET + 100))
        entry = self.query("SELECT policy_version FROM fin_journal_entries WHERE event_type = 'issue_fee'")[0]
        self.assertEqual(entry["policy_version"], "fee_schedule:1:v1")

    def test_a_void_returns_the_issue_fee_and_takes_the_void_fee(self):
        self.fee("void", 250)
        booking.reverse_tickets(self.booking_id, self.tickets(self.booking_id), True, self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT - 250)

    def test_a_refund_keeps_the_issue_fee_and_takes_the_refund_fee(self):
        self.fee("refund", 400)
        booking.refund_tickets(self.booking_id, self.tickets(self.booking_id), GROSS, "BDT", self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT - NET - 100 + 38000 - 400)

    def test_a_refund_fee_never_exceeds_the_refund(self):
        self.fee("refund", 400)
        booking.refund_tickets(self.booking_id, self.tickets(self.booking_id), 200, "BDT", self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT - NET - 100)

    def test_a_reissue_takes_its_fee_and_records_it_on_the_reissue(self):
        self.fee("reissue", 600)
        old = self.query("SELECT * FROM at_flight_tickets")[0]
        new = self.ticket(self.booking_id, "NEW", old["passenger_id"], 45000, replaces=old["id"])
        record = self.insert("at_flight_reissues", new_ticket_id=new)

        booking.charge_extra(self.booking_id, 5000, "BDT", [old["ticket_number"]], "R1", self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT - NET - 100 - 5000 - 600)
        self.assertEqual(D(self.row("at_flight_reissues", record)["service_fee"]), D(600))
