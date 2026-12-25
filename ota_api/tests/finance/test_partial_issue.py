"""Only some passengers got a ticket: those are charged, the price of the others stays on hold until it is settled."""

import datetime
import json
from types import SimpleNamespace
from unittest import mock

from app.helpers.finance import booking
from app.helpers.flight import outcomes

from tests.finance.finance_db import FinanceTestCase, money

PRICE = 80001      # odd on purpose: nothing may be lost in rounding


class PartialIssueTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=200000)
        self.supplier_account("bsp")
        self.booking_id = self.booking(self.agency_id, tickets=2)
        self.first, self.second = self.tickets(self.booking_id)
        self.set_status(self.second, "PENDING")
        booking.prepare_issue(self.booking_id, self.agency_id, PRICE, "BDT", self.ctx)

    def set_status(self, number, status):
        self.execute("UPDATE at_flight_tickets SET status = :s WHERE ticket_number = :n", s=status, n=number)

    def settle(self, **more):
        return booking.settle_issue(self.booking_id, self.agency_id, PRICE, "BDT", self.ctx, **more)

    def hold_the_rest(self, **more):
        booking.hold_missing_tickets(self.booking_id, self.agency_id, PRICE, "BDT", self.ctx, **more)

    def earned(self, code):
        return money(self.query("SELECT SUM(l.credit) - SUM(l.debit) AS n FROM fin_journal_lines l "
                                "JOIN fin_accounts a ON a.id = l.account_id WHERE a.code = :c", c=code)[0]["n"])

    def test_only_the_issued_ticket_is_charged(self):
        self.assertEqual(booking.passengers_without_ticket(self.booking_id), 1)
        result = self.settle()
        self.hold_the_rest()

        self.assertEqual(money(result["tiers"][0]["amount"]), money(40000.5))
        self.assertWallet(self.agency_id, money(200000 - 40000.5), on_hold=money(40000.5))
        self.assertEqual(self.earned("4100"), money(1400))      # half of the airline's 2,800

    def test_the_second_ticket_pays_exactly_the_rest(self):
        self.settle()
        self.hold_the_rest()
        self.set_status(self.second, "ISSUED")

        self.assertEqual(booking.passengers_without_ticket(self.booking_id), 0)
        self.settle()
        self.assertEqual(self.settle()["status"], "already_charged")
        self.assertWallet(self.agency_id, 200000 - PRICE)
        self.assertEqual((self.earned("4100"), self.earned("4200"), self.earned("2400")),
                         (money(2800), money(500), money(120)))

    def test_the_ticket_of_the_second_passenger_alone_pays_the_second_share(self):
        self.set_status(self.first, "PENDING")
        self.set_status(self.second, "ISSUED")
        self.settle()
        self.set_status(self.first, "ISSUED")
        self.settle()
        self.assertWallet(self.agency_id, 200000 - PRICE)

    def test_pay_later_amounts_add_up(self):
        later = {"mode": "void", "upfront": 20000, "deadline_at": self.now + datetime.timedelta(days=1), "departure_at": None}
        booking.release_issue_holds(self.booking_id, self.ctx)
        self.settle(pay_later=later)
        self.hold_the_rest(upfront=20000)
        self.assertWallet(self.agency_id, 190000, on_hold=10000)

        self.set_status(self.second, "ISSUED")
        self.settle(pay_later=later)
        row = self.query("SELECT * FROM fin_pay_later")[0]
        self.assertEqual([money(row[k]) for k in ("price", "upfront", "outstanding")],
                         [money(PRICE), money(20000), money(PRICE - 20000)])
        self.assertWallet(self.agency_id, 180000)

    # ── The resolver ─────────────────────────────────────────────────────
    def resolve(self, live, minutes_ago=60):
        """The airline lists `live`; log_ticket is played by marking those tickets issued."""
        def save(request, response, **_):
            for t in response["TicketDetails"]:
                self.set_status(t["TicketNumber"], "ISSUED")
            return True
        row = {"id": 1, "operation": "issue", "pnr": "AAAAAA", "status": outcomes.UNKNOWN, "attempts": 0,
               "supplier_code": "SABRE", "booking_id": self.booking_id, "agency_id": self.agency_id}
        payload = json.loads(json.dumps({"ctx": self.ctx.to_dict(), "amount": str(PRICE), "currency": "BDT"}))
        svc = SimpleNamespace(issued_tickets=lambda pnr: live, ticket_holders=lambda pnr: {})
        with mock.patch.object(outcomes, "_age_minutes", return_value=minutes_ago), \
                mock.patch("app.helpers.flight.logger.log_ticket", side_effect=save):
            return outcomes._resolve_issue(row, payload, svc)

    def test_a_person_decides_when_the_rest_does_not_come(self):
        self.settle()
        self.hold_the_rest()
        found = self.resolve([self.first])
        self.assertEqual(found["status"], outcomes.MANUAL)
        self.assertIn("1 passenger(s) have no ticket", found["reason"])
        self.assertWallet(self.agency_id, money(200000 - 40000.5), on_hold=money(40000.5))

        # Staff issued the other one at the desk and check again
        self.assertEqual(self.resolve([self.first, self.second])["status"], outcomes.TICKETED)
        self.assertWallet(self.agency_id, 200000 - PRICE)

    def test_a_part_found_after_a_timeout_keeps_the_rest_on_hold(self):
        self.set_status(self.first, "PENDING")
        for _ in range(2):      # a second look changes nothing
            self.assertEqual(self.resolve([self.first])["status"], outcomes.MANUAL)
            self.assertWallet(self.agency_id, money(200000 - 40000.5), on_hold=money(40000.5))

    def test_the_other_ticket_gets_time_to_appear(self):
        self.settle()
        self.hold_the_rest()
        with self.assertRaisesRegex(RuntimeError, "have no ticket"):
            self.resolve([self.first], minutes_ago=5)

    def test_the_hold_is_released_when_the_issued_ticket_was_voided(self):
        self.settle()
        self.hold_the_rest()
        self.set_status(self.first, "VOIDED")
        booking.reverse_tickets(self.booking_id, [self.first], False, self.ctx)
        self.assertEqual(self.resolve([])["status"], outcomes.RELEASED)
        self.assertWallet(self.agency_id, 200000)
