"""The agency's sales report: what the customer pays, what the agency paid us and what is left, for its own sales only."""

import datetime
from decimal import Decimal

from app.helpers.agency import bookings, sales, selling_price, wallet
from app.helpers.finance import booking as money
from tests.agency.test_portal import PortalTestCase
from tests.finance.finance_db import NET


class SalesTest(PortalTestCase):
    def setUp(self):
        super().setUp()
        self.today = self.now.date()
        self.sell(self.booked)

    def sell(self, booking, agency=None, price=None):
        money.settle_issue(booking, agency or self.global_travel, NET, "BDT", self.ctx)
        if price is not None:
            selling_price.save_booked(booking, price)

    def report(self, caller=None, first=None, last=None, **page):
        return sales.report(caller or self.me, first or self.today, last or self.today, **page)

    def only(self):
        found = self.report()["sales"]
        self.assertEqual(1, len(found))
        return found[0]

    def test_the_profit_is_the_customer_price_less_what_we_charged(self):
        selling_price.save_booked(self.booked, NET + 1500)
        sale = self.only()
        self.assertEqual((f"{NET + 1500:.2f}", f"{NET:.2f}", "1500.00", "sold"),
                         (sale["customer_price"], sale["paid"], sale["profit"], sale["state"]))
        self.assertEqual(self.numbers(), sale["tickets"])

    def test_without_a_customer_price_the_profit_is_not_known(self):
        other = self.booking(self.global_travel)
        self.execute("UPDATE at_flight_tickets SET original_ticket_id = NULL")
        self.sell(other, price=NET + 200)
        self.assertEqual({"bookings": 2, "tickets": 3, "paid": f"{2 * NET:.2f}", "profit": "200.00", "profit_known_for": 1},
                         self.report()["totals"])

    def test_a_returned_ticket_has_no_profit_but_counts_what_came_back(self):
        selling_price.save_booked(self.booked, NET + 1500)
        money.reverse_tickets(self.booked, self.numbers()[:1], False, self.ctx)
        self.execute("UPDATE at_flight_tickets SET status = 'VOIDED' WHERE ticket_number = :n", n=self.numbers()[0])
        sale = self.only()
        self.assertEqual(("partly_returned", None, f"{Decimal(NET) / 2:.2f}"), (sale["state"], sale["profit"], sale["paid"]))

        money.reverse_tickets(self.booked, self.numbers()[1:], False, self.ctx)
        self.execute("UPDATE at_flight_tickets SET status = 'VOIDED'")
        self.assertEqual(("voided", "0.00"), (self.only()["state"], self.only()["paid"]))

    def test_it_agrees_with_the_wallet_statement(self):
        self.sell(self.booking(self.global_travel))
        taken = sum(Decimal(line["taken"]) - Decimal(line["added"]) for line in wallet.statement(self.me, size=100)["lines"])
        self.assertEqual(f"{taken:.2f}", self.report()["totals"]["paid"])

    def test_only_the_dates_of_the_sale_count(self):
        yesterday = self.today - datetime.timedelta(days=1)
        self.assertEqual(0, self.report(first=yesterday, last=yesterday)["total"])
        self.assertEqual(1, self.report(first=yesterday)["total"])

    def test_a_booking_on_hold_is_not_a_sale(self):
        self.hold()
        self.assertEqual(1, self.report()["total"])

    def test_nobody_sees_the_sales_of_another_agency(self):
        sub = self.booking(self.sub_agent)
        self.sell(sub, self.sub_agent)
        self.assertEqual([self.booked], [s["booking_id"] for s in self.report()["sales"]])
        self.assertEqual([sub], [s["booking_id"] for s in self.report(self.caller(self.sub_agent))["sales"]])
        self.assertEqual(0, self.report(self.caller(self.other))["total"])

    def test_pages_keep_the_totals_of_all_the_dates(self):
        self.sell(self.booking(self.global_travel))
        second = self.report(number=2, size=1)
        self.assertEqual((1, 2, 2), (len(second["sales"]), second["total"], second["totals"]["bookings"]))

    def test_an_airport_is_named_once_when_the_next_flight_starts_there(self):
        flights = [{"origin": "DAC", "destination": "DOH"}, {"origin": "DOH", "destination": "LHR"}, {"origin": "LGW", "destination": "DAC"}]
        self.assertEqual(["DAC", "DOH", "LHR", "LGW", "DAC"], bookings.route(flights))

    def test_the_airline_comes_from_the_first_flight_when_the_booking_has_none(self):
        self.execute("UPDATE at_bookings SET airline_code = NULL")
        self.execute("UPDATE at_booking_segments SET airline_code = 'BG'")
        self.assertEqual("BG", self.only()["airline"])

    def test_wrong_dates_are_refused(self):
        with self.assertRaises(ValueError):
            self.report(first=self.today, last=self.today - datetime.timedelta(days=1))
        with self.assertRaises(ValueError):
            self.report(first=self.today - datetime.timedelta(days=366))
