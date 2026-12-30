"""Issuing from the agent portal: who may, what it costs, and that nothing is issued twice or above the agreed price."""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from app.helpers.agency import bookings, issuing
from app.helpers.finance import booking as money
from app.helpers.finance.wallets import WalletError
from app.helpers.flight import access, booking_lock, operations, outcomes
from app.helpers.flight.responses import error_response
from app.utils.flight.errors import BookingBusyError, PriceChangedError, SupplierError
from tests.agency.test_portal import PortalTestCase
from tests.finance.finance_db import GROSS, NET
from tests.flight.test_booking_lock import FakeRedis

PRICING = {"charged": "net", "currency": "INR", "amounts": {"net_fare": "27583.33"},
           "amounts_bdt": {"total_gross": str(GROSS), "net_fare": str(NET)}, "commission_rates": {}}


class IssuingTest(PortalTestCase):
    def setUp(self):
        super().setUp()
        self.execute("UPDATE agencies SET can_self_issue = 1")
        self.supplier_account("bsp")
        self.deposit(self.global_travel, 50000)
        self.pnr = self.held_booking(self.global_travel)
        self.live_fare, self.answer = GROSS, {"status": "success"}
        self.can_issue = True
        redis = FakeRedis()
        redis.get_data = redis.keys.get
        for patch in (mock.patch.object(booking_lock, "redis_helper", redis),
                      mock.patch.object(access.Directory, "has_permission", lambda *_: self.can_issue),
                      mock.patch.object(issuing, "get_booking_snapshot", self.snapshot),
                      mock.patch.object(operations, "get_booking_snapshot", self.snapshot),
                      mock.patch("app.helpers.flight.access.get_ota_db_session", lambda: iter([self.session()])),
                      mock.patch.object(operations, "resolve_request_service", return_value=self.airline()),
                      mock.patch.object(operations, "refuse_closed_issue"),
                      mock.patch.object(operations, "assert_has_rate"),
                      mock.patch.object(operations, "to_bdt", lambda amount, currency: Decimal(str(amount))),
                      mock.patch.object(operations, "passenger_fares", return_value=None),
                      mock.patch.object(operations, "format_ticketing_response", lambda provider, response: dict(response)),
                      mock.patch.object(operations, "log_ticket", self.save_tickets)):
            patch.start()
            self.addCleanup(patch.stop)

    def session(self):
        from app.helpers.finance import store
        return store.SESSION_FACTORY()

    def deposit(self, agency, amount):
        from app.helpers.finance import postings
        postings.wallet_movement(self.wallet(agency)["id"], amount, "Deposit", "Deposit", "1100", f"money-{agency}-{amount}", self.ctx)

    def held_booking(self, agency):
        self.held = self.hold(agency)
        self.passenger = self.insert("at_booking_passengers", booking_id=self.held)
        self.execute("UPDATE at_bookings SET pnr_code = :p WHERE id = :id", p=f"HELD{self.held:02d}", id=self.held)
        return f"HELD{self.held:02d}"

    def airline(self):
        self.svc = SimpleNamespace(
            supplier_code="VT", integration_provider="verteil", config=None, issued_tickets=lambda pnr: [],
            quote_issue=lambda *a, **k: {"amount": self.live_fare, "currency": "INR"},
            release_quote=mock.Mock(), issue_ticket=mock.Mock(side_effect=self.answer_of_the_airline))
        return self.svc

    def answer_of_the_airline(self, request, quote):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def snapshot(self, pnr):
        booking = self.query("SELECT * FROM at_bookings WHERE pnr_code = :p", p=pnr)[0]
        tickets = [t["ticket_number"] for t in self.query(
            "SELECT ticket_number FROM at_flight_tickets WHERE booking_id = :b AND status = 'ISSUED'", b=booking["id"])]
        return {"booking_id": booking["id"], "agency_id": booking["agency_id"], "supplier_id": 1, "pricing": PRICING,
                "booked_fare_bdt": Decimal(GROSS), "issued_tickets": tickets, "inactive_tickets": []}

    def save_tickets(self, **kwargs):
        self.ticket(self.held, f"T{self.held}-1", self.passenger)
        self.execute("UPDATE at_flight_tickets SET issue_date = '2026-12-16 10:00:00' WHERE booking_id = :b", b=self.held)
        self.execute("UPDATE at_bookings SET status = 'TICKETED' WHERE id = :id", id=self.held)
        return True

    def issue(self, agreed=NET, caller=None):
        return issuing.issue(caller or self.me, self.held, Decimal(str(agreed)))

    def shown(self, caller=None):
        return bookings.details(caller or self.me, self.held)["may_issue"]

    def assertNothingIssued(self, balance=50000):
        self.svc.issue_ticket.assert_not_called()
        self.assertWallet(self.global_travel, balance)

    # ── Who may ──────────────────────────────────────────────────────────
    def test_both_the_agency_and_the_user_need_the_right(self):
        self.assertTrue(self.shown()["allowed"])
        for agency_right, user_right in ((0, True), (1, False), (0, False)):
            self.execute("UPDATE agencies SET can_self_issue = :r", r=agency_right)
            self.can_issue = user_right
            self.assertEqual({"self_service": False, "allowed": False, "reason": None, "price": None}, self.shown())
            with self.assertRaises(PermissionError) as refused:
                self.issue()
            self.assertEqual(403, error_response(refused.exception).status_code)
        self.assertNothingIssued()

    def test_another_agencys_booking_is_out_of_reach(self):
        with self.assertRaises(PermissionError):
            self.issue(caller=self.caller(self.other))
        self.assertNothingIssued()

    # ── What it costs ────────────────────────────────────────────────────
    def test_the_page_shows_the_price_the_fee_and_the_wallet_before_and_after(self):
        self.fee("issue", 200)
        price = self.shown()["price"]
        self.assertEqual(("38620.00", "200.00", "38820.00", "50000.00", "11180.00"),
                         tuple(price[k] for k in ("ticket", "fee", "total", "wallet_before", "wallet_after")))
        self.issue(price["total"])
        self.assertWallet(self.global_travel, 11180)

    def test_the_charge_is_what_was_shown_and_the_audit_log_names_the_user(self):
        done = self.issue()
        self.assertEqual({"pnr": self.pnr, "tickets": [f"T{self.held}-1"], "unfinished": False}, done)
        self.assertWallet(self.global_travel, 50000 - NET)
        log = self.query("SELECT * FROM activity_log WHERE description LIKE 'The agency issued%'")[0]
        self.assertEqual((9, self.held), (log["causer_id"], log["subject_id"]))
        self.assertEqual("agent_portal", json.loads(log["properties"])["agent"]["channel"])

    def test_the_airline_never_gets_our_bdt_amount(self):
        self.issue()
        sent = self.svc.issue_ticket.call_args.args[0]
        self.assertIsNone(sent.confirmed_total)
        self.assertIsNone(sent.confirmed_currency)
        self.assertFalse(sent.pay_later)

    def test_a_higher_fare_issues_nothing_until_the_new_price_is_agreed(self):
        self.live_fare = GROSS + 1500
        with self.assertRaises(PriceChangedError) as refused:
            self.issue()
        self.assertEqual({"price": "40120.00", "currency": "BDT"}, refused.exception.quote)
        self.assertIn("BDT 40,120.00", str(refused.exception))
        self.assertEqual(409, error_response(refused.exception).status_code)
        self.assertNothingIssued()
        self.svc.release_quote.assert_called_once()
        self.issue(40120)
        self.assertWallet(self.global_travel, 50000 - 40120)

    def test_a_lower_fare_is_charged_as_it_is(self):
        self.live_fare = GROSS - 1000
        self.issue()
        self.assertWallet(self.global_travel, 50000 - NET + 1000)

    def test_too_little_money_issues_nothing_and_says_how_much_is_missing(self):
        self.deposit(self.global_travel, -30000)
        price = self.shown()
        self.assertFalse(price["allowed"])
        self.assertEqual("18620.00", price["price"]["short"])
        with self.assertRaises(WalletError) as refused:
            self.issue()
        self.assertEqual(402, refused.exception.http_status)
        self.assertIn("BDT 18,620.00", str(refused.exception))
        self.assertNothingIssued(20000)

    def test_money_already_on_hold_for_the_booking_counts(self):
        self.deposit(self.global_travel, NET - 50000)
        money.prepare_issue(self.held, self.global_travel, NET, "BDT", self.ctx)
        self.assertTrue(self.shown()["allowed"])
        self.issue()
        self.assertWallet(self.global_travel, 0)

    def test_a_sub_agent_never_reads_how_much_its_main_agency_has(self):
        self.deposit(self.sub_agent, 90000)
        self.deposit(self.global_travel, -49000)
        self.held_booking(self.sub_agent)
        sub = self.caller(self.sub_agent)
        shown = self.shown(sub)
        self.assertEqual("90000.00", shown["price"]["wallet_before"])
        self.assertIn("The other agency", shown["reason"])
        with self.assertRaises(WalletError) as refused:
            self.issue(caller=sub)
        body = error_response(refused.exception).body.decode()
        for secret in ("1000", "Global Travel"):
            self.assertNotIn(secret, body)

    # ── Never twice ──────────────────────────────────────────────────────
    def test_a_second_click_issues_nothing_and_charges_nothing(self):
        self.issue()
        with self.assertRaises(ValueError):
            self.issue()
        self.svc.issue_ticket.assert_called_once()
        self.assertWallet(self.global_travel, 50000 - NET)

    def test_two_people_at_the_same_moment_make_one_ticket(self):
        def second_person(request, quote):
            self.assertEqual(issuing.BUSY, self.shown()["reason"])
            with self.assertRaises(BookingBusyError):
                self.issue()
            return {"status": "success"}
        self.svc.issue_ticket.side_effect = second_person
        self.issue()
        self.svc.issue_ticket.assert_called_once()
        self.assertWallet(self.global_travel, 50000 - NET)

    def test_no_clear_answer_keeps_the_money_and_blocks_the_button(self):
        self.answer = SupplierError("read timed out")
        self.answer.outcome_unknown = True
        with self.assertRaises(BookingBusyError) as refused:
            self.issue()
        self.assertEqual(issuing.CHECKING, str(refused.exception))
        self.assertTrue(outcomes.is_open(self.held))
        self.assertWallet(self.global_travel, 50000, on_hold=NET)
        self.assertEqual((False, issuing.CHECKING), (self.shown()["allowed"], self.shown()["reason"]))
        with self.assertRaises(BookingBusyError):
            self.issue()
        self.svc.issue_ticket.assert_called_once()

    def test_a_refusal_of_the_airline_gives_the_money_back(self):
        self.answer = {"status": "error", "errors": ["QUEUE 9 PCC 1ABC"]}
        with self.assertRaises(ValueError) as refused:
            self.issue()
        self.assertEqual(issuing.NOT_ISSUED, str(refused.exception))
        self.assertWallet(self.global_travel, 50000)

    def test_the_words_of_the_supplier_are_not_told(self):
        self.answer = SupplierError("Ticketing refused by Galileo: invalid plating carrier on PCC 1ABC")
        with self.assertRaises(ValueError) as refused:
            self.issue()
        self.assertEqual(issuing.NOT_ISSUED, str(refused.exception))
        self.assertWallet(self.global_travel, 50000)

    def test_our_account_with_the_supplier_is_not_told(self):
        short = WalletError("The BSP deposit has 5 BDT left", code="supplier_deposit_short", http_status=409)
        with mock.patch.object(money, "prepare_issue", side_effect=short), self.assertRaises(ValueError) as refused:
            self.issue()
        self.assertNotIn("deposit", str(refused.exception))
        self.assertNothingIssued()

    # ── Requests and the time limit ──────────────────────────────────────
    def test_an_open_request_is_closed_by_the_issue(self):
        made = self.ask("issue", [], self.held)
        self.issue()
        row = self.row("at_after_sales_requests", made["id"])
        self.assertEqual(("done", 0), (row["status"], row["tell_staff"]))

    def test_not_while_our_team_is_issuing_it(self):
        self.ask("issue", [], self.held)
        self.execute("UPDATE at_after_sales_requests SET status = 'in_progress'")
        self.assertEqual(issuing.STAFF_AT_WORK, self.shown()["reason"])
        with self.assertRaises(BookingBusyError):
            self.issue()
        self.assertNothingIssued()

    def test_not_after_the_time_limit(self):
        self.execute("UPDATE at_bookings SET ticketing_time_limit = '2026-12-16 09:59:00' WHERE id = :id", id=self.held)
        self.assertEqual((False, issuing.TOO_LATE), (self.shown()["allowed"], self.shown()["reason"]))
        with self.assertRaisesRegex(ValueError, "time to issue"):
            self.issue()
        self.assertNothingIssued()
