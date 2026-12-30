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
            return fees.compute(s, event, agency_id, base, booking_id=1, tickets=tickets, cap=cap).amount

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


class RouteFeeTest(FinanceTestCase):
    """300 for a domestic refund, 1,000 for an international one."""

    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=DEPOSIT)
        self.supplier_account("bsp")
        for code, country in {"DAC": "BD", "CXB": "BD", "CCU": "IN", "DEL": "IN"}.items():
            known = self.query("SELECT id FROM countries WHERE iso2 = :c", c=country)
            country_id = known[0]["id"] if known else self.insert("countries", iso2=country)
            self.insert("airports", iata_code=code, country_id=country_id)
        self.fee("refund", 300, route_type="domestic")
        self.fee("refund", 1000, route_type="international")

    def flown(self, *airports) -> int:
        booking_id = self.booking(self.agency_id)
        self.execute("DELETE FROM at_booking_segments WHERE booking_id = :b", b=booking_id)
        for origin, destination in zip(airports, airports[1:]):
            self.insert("at_booking_segments", booking_id=booking_id, origin=origin, destination=destination,
                        departure_datetime=self.now + datetime.timedelta(days=30))
        return booking_id

    def fee_of(self, booking_id, **more):
        with finance_transaction() as s:
            return fees.compute(s, "refund", self.agency_id, 50000, booking_id, **more).amount

    def test_the_fee_follows_the_route(self):
        self.assertEqual(self.fee_of(self.flown("DAC", "CXB", "DAC")), D(300))
        self.assertEqual(self.fee_of(self.flown("DAC", "CXB", "DAC"), tickets=2), D(600))
        self.assertEqual(self.fee_of(self.flown("DAC", "CCU")), D(1000))
        self.assertEqual(self.fee_of(self.flown("CXB", "DAC", "CCU")), D(1000))     # one flight abroad is enough
        self.assertEqual(self.fee_of(self.flown("CCU", "DEL")), D(1000))            # domestic there, not here
        self.assertEqual(self.fee_of(self.flown("DAC", "XXX")), D(1000))            # an airport we don't know

    def test_an_offline_ticket_is_domestic_when_staff_ticked_it(self):
        booking_id = self.flown()
        self.assertEqual(self.fee_of(booking_id), D(1000))
        self.execute("UPDATE at_bookings SET is_domestic = 1 WHERE id = :b", b=booking_id)
        self.assertEqual(self.fee_of(booking_id), D(300))

    def test_the_route_wins_over_every_route_and_the_agency_over_both(self):
        domestic = self.flown("DAC", "CXB")
        self.fee("refund", 700)                                                     # newer, for every route
        self.assertEqual(self.fee_of(domestic), D(300))
        self.fee("refund", 50, agency_id=self.agency_id)
        self.assertEqual(self.fee_of(domestic), D(50))

    def test_the_wallet_gets_the_refund_less_the_fee_of_the_route(self):
        for airports, fee in ((("DAC", "CXB"), 300), (("DAC", "CCU"), 1000)):
            booking_id = self.flown(*airports)
            booking.settle_issue(booking_id, self.agency_id, NET, "BDT", self.ctx)
            before = self.wallet(self.agency_id)["balance"]
            booking.refund_tickets(booking_id, self.tickets(booking_id), GROSS, "BDT", self.ctx)
            self.assertEqual(D(self.wallet(self.agency_id)["balance"]) - D(before), D(38000 - fee))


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
