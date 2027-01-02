"""The agent portal's endpoints: whose bookings are shown, and which requests an agency may send."""

import base64
import datetime
import json
from decimal import Decimal
from unittest import mock

from sqlalchemy import text

from app.controllers.v1.AgencyController import TicketRequest
from app.helpers.agency import access, bookings, cancellation, contact, notices, profile, requests, wallet
from app.helpers.finance import booking as ticket_money, postings
from app.helpers.finance.store import finance_transaction
from app.helpers.flight.access import Caller
from tests.finance.finance_db import NET, FinanceTestCase

MORE = """
ALTER TABLE agencies ADD COLUMN can_self_issue INTEGER DEFAULT 0;
ALTER TABLE agencies ADD COLUMN can_self_void INTEGER DEFAULT 0;
ALTER TABLE agencies ADD COLUMN can_self_refund INTEGER DEFAULT 0;
ALTER TABLE agencies ADD COLUMN can_self_reissue INTEGER DEFAULT 0;
ALTER TABLE at_bookings ADD COLUMN airline_pnr TEXT;
ALTER TABLE at_bookings ADD COLUMN journey_type TEXT;
ALTER TABLE at_bookings ADD COLUMN base_fare NUMERIC DEFAULT 0;
ALTER TABLE at_bookings ADD COLUMN tax_amount NUMERIC DEFAULT 0;
ALTER TABLE at_bookings ADD COLUMN payment_status TEXT;
ALTER TABLE at_bookings ADD COLUMN is_refundable INTEGER;
ALTER TABLE at_bookings ADD COLUMN contact_email TEXT;
ALTER TABLE at_bookings ADD COLUMN contact_phone TEXT;
ALTER TABLE at_bookings ADD COLUMN deleted_at TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN type TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN is_lead INTEGER;
ALTER TABLE at_booking_passengers ADD COLUMN title TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN gender TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN dob TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN date_of_birth TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN nationality TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN passport_number TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN passport_expiry TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN email TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN phone TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN frequent_flyer_number TEXT;
ALTER TABLE at_booking_passengers ADD COLUMN deleted_at TEXT;
DROP TABLE at_booking_segments;
CREATE TABLE at_booking_segments (id INTEGER PRIMARY KEY, booking_id INTEGER, airline_code TEXT, flight_number TEXT,
  operating_carrier TEXT, aircraft_code TEXT, origin TEXT, destination TEXT, departure_datetime TEXT, arrival_datetime TEXT,
  terminal_departure TEXT, terminal_arrival TEXT, departure_city_name TEXT, arrival_city_name TEXT, cabin_class TEXT,
  booking_class TEXT, fare_basis TEXT, duration_minutes INTEGER, stop_quantity INTEGER, baggage_allowance TEXT, segment_status TEXT);
CREATE TABLE at_flight_changes (id INTEGER PRIMARY KEY, booking_id INTEGER, segment_id INTEGER, kind TEXT, old TEXT);
CREATE TABLE at_pricing_components (id INTEGER PRIMARY KEY, pricing_snapshot_id INTEGER, component_type TEXT, code TEXT, scope TEXT,
  direction TEXT, amount NUMERIC);
CREATE TABLE airlines (id INTEGER PRIMARY KEY, iata_code TEXT, name TEXT, deleted_at TEXT);
CREATE TABLE at_after_sales_requests (id INTEGER PRIMARY KEY, uuid TEXT, booking_id INTEGER, agency_id INTEGER, type TEXT,
  tickets TEXT, note TEXT, status TEXT, quote_amount NUMERIC, answer TEXT, requested_by INTEGER, handled_by INTEGER,
  handled_at TEXT, resolved_at TEXT, tell_staff INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE at_after_sales_request_events (id INTEGER PRIMARY KEY, request_id INTEGER, status TEXT, amount NUMERIC, created_at TEXT);
CREATE TABLE fin_portal_deposits (id INTEGER PRIMARY KEY, uuid TEXT, agency_id INTEGER, user_id INTEGER, requested_amount NUMERIC,
  method TEXT, bank_account TEXT, reference TEXT, deposit_date TEXT, depositor TEXT, purpose TEXT, slip_name TEXT, slip TEXT,
  status TEXT, answer TEXT, limit_request_id INTEGER, created_at TEXT, updated_at TEXT);
CREATE TABLE notifications (id INTEGER PRIMARY KEY, title TEXT, body TEXT, type TEXT, source TEXT, source_ref_type TEXT, source_ref_id INTEGER,
  publish_at TEXT, expired_at TEXT, deleted_at TEXT);
CREATE TABLE notification_recipients (id INTEGER PRIMARY KEY, notification_id INTEGER, user_id INTEGER, read_at TEXT);
"""


class PortalTestCase(FinanceTestCase):
    def setUp(self):
        super().setUp()
        raw = self.engine.raw_connection()
        if not raw.execute("SELECT name FROM sqlite_master WHERE name = 'users'").fetchone():
            raw.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, agency_id INTEGER)")
        raw.executescript(MORE)
        raw.close()
        self.insert("airlines", iata_code="BG", name="Biman Bangladesh Airlines")
        self.global_travel = self.agency("Global Travel")
        self.sub_agent = self.agency("Sub agent", parent=self.global_travel)
        self.other = self.agency("Other")
        self.booked = self.booking(self.global_travel, tickets=2)
        self.execute("UPDATE at_bookings SET status = 'TICKETED'")
        self.execute("UPDATE at_flight_tickets SET status = 'ISSUED', issue_date = '2026-12-16 08:00:00', original_ticket_id = NULL")
        self.me = self.caller(self.global_travel, self.sub_agent)

    def caller(self, agency, *subs):
        return Caller(user_id="9", ids=frozenset({"9"}), agency_id=agency, agency_active=True,
                      agency_ids=frozenset({agency, *subs}))

    def numbers(self):
        return [f"T{self.booked}-1", f"T{self.booked}-2"]

    def hold(self, agency=None):
        booking = self.booking(agency or self.global_travel, tickets=0)
        self.execute("UPDATE at_bookings SET status = 'CONFIRMED' WHERE id = :id", id=booking)
        return booking

    def ask(self, kind="void", tickets=None, booking=None, note=None):
        tickets = self.numbers()[:1] if tickets is None else tickets
        return requests.create(self.me, booking or self.booked, kind, tickets, note)


class BookingsTest(PortalTestCase):
    def test_an_agency_sees_its_own_and_its_sub_agents_bookings_only(self):
        sub, foreign = self.hold(self.sub_agent), self.hold(self.other)
        found = bookings.page(self.me)
        self.assertEqual([b["id"] for b in found["bookings"]], [sub, self.booked])
        self.assertEqual(found["counts"], {"total": 2, "on_hold": 1, "ticketed": 1, "closed": 0})
        self.assertEqual([b["id"] for b in bookings.page(self.caller(self.sub_agent))["bookings"]], [sub])
        with self.assertRaises(PermissionError):
            bookings.details(self.me, foreign)
        with self.assertRaises(PermissionError):
            bookings.details(self.me, 99999)

    def test_search_filters_and_pages(self):
        hold = self.hold()
        self.assertEqual([b["id"] for b in bookings.page(self.me, status="on_hold")["bookings"]], [hold])
        self.assertEqual([b["id"] for b in bookings.page(self.me, search=f"T{self.booked}-2")["bookings"]], [self.booked])
        self.assertEqual(bookings.page(self.me, search="' OR 1=1 --")["total"], 0)
        second = bookings.page(self.me, number=2, size=1)
        self.assertEqual(([b["id"] for b in second["bookings"]], second["total"]), ([self.booked], 2))

    def test_upcoming_means_ticketed_and_not_flown(self):
        self.hold()
        flown = self.booking(self.global_travel, departure_days=-2)
        self.execute("UPDATE at_bookings SET status = 'ticketed' WHERE id = :id", id=flown)
        self.assertEqual([b["id"] for b in bookings.page(self.me, upcoming=True)["bookings"]], [self.booked])

    def test_flights_the_reissue_replaced_are_left_out(self):
        self.insert("at_booking_segments", booking_id=self.booked, flight_number="101", airline_code="BG",
                    segment_status="EXCHANGED", departure_datetime="2027-01-01 10:00:00")
        self.insert("at_booking_segments", booking_id=self.booked, flight_number="102", airline_code="BG",
                    segment_status="CONFIRMED", departure_datetime="2027-01-02 10:00:00")
        flights = bookings.details(self.me, self.booked)["segments"]
        self.assertNotIn("101", [f["flight_number"] for f in flights])
        self.assertIn("Biman Bangladesh Airlines", [f["airline_name"] for f in flights])

    def test_the_first_time_limit_comes_first_on_hold(self):
        none, late, soon = self.hold(), self.hold(), self.hold()
        for booking, limit in ((late, "2026-12-20 10:00:00"), (soon, "2026-12-17 10:00:00")):
            self.execute("UPDATE at_bookings SET ticketing_time_limit = :l WHERE id = :id", l=limit, id=booking)
        self.assertEqual([b["id"] for b in bookings.page(self.me, status="on_hold")["bookings"]], [soon, late, none])

    def test_the_agency_sees_which_of_its_users_booked_but_not_our_staff(self):
        self.insert("users", id=501, name="Karim", agency_id=self.global_travel)
        self.insert("users", id=502, name="Our staff", agency_id=999)
        for user, name in ((501, "Karim"), (502, None)):
            self.execute("UPDATE at_bookings SET created_by = :u WHERE id = :id", u=user, id=self.booked)
            self.assertEqual(bookings.page(self.me)["bookings"][0]["booked_by"], name)

    def test_prices_are_in_bdt_even_when_the_supplier_sells_in_inr(self):
        self.execute("UPDATE at_bookings SET currency = 'INR' WHERE id = :id", id=self.booked)
        self.assertEqual(bookings.page(self.me)["bookings"][0]["currency"], "BDT")
        self.assertEqual(bookings.details(self.me, self.booked)["currency"], "BDT")

    def price_lines(self, total, *parts):
        self.execute("UPDATE at_bookings SET base_fare = 6024, tax_amount = 1225, total_amount = :t WHERE id = :id", t=total, id=self.booked)
        self.execute("DELETE FROM at_pricing_components")
        snapshot = self.query("SELECT id FROM at_pricing_snapshots WHERE booking_id = :b", b=self.booked)[0]["id"]
        for kind, code, scope, direction, amount in parts:
            self.insert("at_pricing_components", pricing_snapshot_id=snapshot, component_type=kind, code=code, scope=scope,
                        direction=direction, amount=amount)
        return [(x["label"], x["amount"]) for x in bookings.details(self.me, self.booked)["price_lines"]]

    def test_the_price_adds_up(self):
        ait = ("tax", "AIT", "customer", "debit", 21.75)
        ours = ("commission", None, "internal", "credit", 144.72)
        self.assertEqual(self.price_lines(7270.75, ait, ours), [("Advance income tax (AIT)", "21.75")])
        self.assertEqual(self.price_lines(7220.75, ait, ("commission", None, "customer", "credit", 50)),
                         [("Advance income tax (AIT)", "21.75"), ("Your commission", "-50.00")])
        self.assertEqual(self.price_lines(7300, ait), [("AIT and other charges", "51.00")])     # other parts than we know
        self.assertEqual(self.price_lines(7249), [])

    def test_a_sub_agency_sees_the_price_it_pays_and_not_its_main_agencys(self):
        booking = self.hold(self.sub_agent)
        self.execute("UPDATE at_bookings SET base_fare = 6000, tax_amount = 1000, total_amount = 7100 WHERE id = :id", id=booking)
        for agency, tier, amount in ((self.global_travel, "platform", 7100), (self.sub_agent, "sub", 7455)):
            self.insert("fin_booking_wallet_entries", booking_id=booking, agency_id=agency, wallet_id=self.wallet(agency)["id"],
                        tier=tier, action="hold", event="booking", amount=amount, wallet_currency="BDT")
        with mock.patch.object(bookings.issuing, "may_issue"), mock.patch.object(bookings.cancellation, "may_cancel"):
            sub, main = bookings.details(self.caller(self.sub_agent), booking), bookings.details(self.me, booking)
        self.assertEqual([str(b["total_amount"]) for b in (sub, main)], ["7455.00", "7100"])
        self.assertEqual(sub["price_lines"], [{"label": "AIT and other charges", "amount": "455.00"}])
        self.assertEqual(str(bookings.page(self.caller(self.sub_agent))["bookings"][0]["total_amount"]), "7455.00")

    def test_the_price_lines_add_up_to_the_last_paisa(self):
        lines = self.price_lines(7270.73, ("tax", "AIT", "customer", "debit", 1.75), ("markup", None, "customer", "debit", 20))
        self.assertEqual(lines, [("Advance income tax (AIT)", "1.75"), ("Service charge", "19.98")])

    def test_a_flight_the_airline_moved_shows_its_old_times(self):
        flight = self.query("SELECT id FROM at_booking_segments WHERE booking_id = :b", b=self.booked)[0]["id"]
        self.assertIsNone(bookings.details(self.me, self.booked)["segments"][0]["change"])
        for number, kind in (("101", "changed"), ("102", "cancelled")):
            old = {"carrier": "BG", "flight_number": number, "departure": "2027-01-10T10:00:00", "arrival": None}
            self.insert("at_flight_changes", booking_id=self.booked, segment_id=flight, kind=kind, old=json.dumps(old))
        self.assertEqual(bookings.details(self.me, self.booked)["segments"][0]["change"],
                         {"kind": "cancelled", "flight": "BG 102", "departure_at": "2027-01-10T10:00:00", "arrival_at": None})

    def test_nothing_about_what_we_earn_is_sent(self):
        sent = json.dumps(bookings.details(self.me, self.booked), default=str)
        for secret in ("commission", "markup", "pcc", "supplier", "gds_source", "profit"):
            self.assertNotIn(secret, sent)


class CancelTest(PortalTestCase):
    def setUp(self):
        super().setUp()
        self.held = self.hold()
        self.execute("UPDATE at_bookings SET pnr_code = 'HELD01' WHERE id = :id", id=self.held)

    def cancel(self, booking=None, caller=None, answer="success"):
        with mock.patch("app.helpers.flight.operations.cancel_pnr", return_value={"status": answer}) as asked:
            try:
                return cancellation.cancel(caller or self.me, booking or self.held)
            finally:
                self.asked = asked.call_count

    def test_a_booking_on_hold_is_cancelled_at_the_airline(self):
        self.assertEqual(("HELD01", 1), (self.cancel(), self.asked))
        with self.assertRaisesRegex(ValueError, "did not cancel"):
            self.cancel(answer="error")

    def test_a_ticketed_or_foreign_booking_never_reaches_the_airline(self):
        with self.assertRaisesRegex(ValueError, "without a ticket"):
            self.cancel(self.booked)
        self.assertEqual(0, self.asked)
        with self.assertRaises(PermissionError):
            self.cancel(caller=self.caller(self.other))
        self.assertEqual(0, self.asked)

    def test_not_while_our_team_is_issuing(self):
        self.ask("issue", [], self.held)
        self.cancel()
        self.execute("UPDATE at_after_sales_requests SET status = 'in_progress'")
        with self.assertRaisesRegex(ValueError, "issuing this ticket"):
            self.cancel()

    def test_the_page_says_who_may_cancel(self):
        for right in (True, False):
            with mock.patch.object(cancellation.Directory, "has_permission", return_value=right):
                self.assertEqual(right, bookings.details(self.me, self.held)["may_cancel"]["allowed"])


class RequestsTest(PortalTestCase):
    def test_a_request_reaches_the_staff_queue_and_only_once(self):
        made = self.ask(note="Passenger fell ill")
        row = self.row("at_after_sales_requests", made["id"])
        self.assertEqual((row["status"], row["tell_staff"], row["requested_by"], json.loads(row["tickets"])),
                         ("pending", 1, 9, self.numbers()[:1]))
        with self.assertRaisesRegex(ValueError, "already open"):
            self.ask()
        self.ask("refund", self.numbers()[1:])      # another kind of request is fine
        self.assertEqual(requests.page(self.me)["total"], 2)

    def test_another_agencys_booking_or_request_is_out_of_reach(self):
        made, stranger = self.ask("reissue"), self.caller(self.other)
        with self.assertRaises(PermissionError):
            requests.create(stranger, self.booked, "refund", self.numbers(), None)
        self.execute("UPDATE at_after_sales_requests SET status = 'quoted'")
        for act in (requests.accept, requests.cancel):
            with self.assertRaises(PermissionError):
                act(stranger, made["uuid"])
        self.assertEqual(requests.page(stranger)["total"], 0)

    def test_a_void_ends_at_the_cut_off_on_the_day_of_issue(self):
        self.now = datetime.datetime(2026, 12, 16, 21, 0, 0)
        self.assertEqual(bookings.details(self.me, self.booked)["may_ask"]["void"]["until"], self.now)
        self.ask()
        self.now = datetime.datetime(2026, 12, 16, 21, 0, 1)
        self.execute("DELETE FROM at_after_sales_requests")
        with self.assertRaisesRegex(ValueError, "refund instead"):
            self.ask()
        void = bookings.details(self.me, self.booked)["may_ask"]["void"]
        self.assertEqual((void["allowed"], void["tickets"]), (False, []))
        self.assertIn("has passed", void["reason"])

    def test_only_live_tickets_of_the_booking_and_no_reissued_one_for_a_void(self):
        for wrong in ([], ["T999"], self.numbers() + ["T999"]):
            with self.assertRaisesRegex(ValueError, "Choose tickets"):
                self.ask("refund", wrong)
        self.execute("UPDATE at_flight_tickets SET original_ticket_id = 1 WHERE ticket_number = :t", t=self.numbers()[0])
        with self.assertRaisesRegex(ValueError, "reissued"):
            self.ask()
        self.assertEqual(bookings.details(self.me, self.booked)["may_ask"]["void"]["tickets"], self.numbers()[1:])

    def test_an_issue_needs_a_held_booking_and_an_active_agency(self):
        with self.assertRaisesRegex(ValueError, "on hold"):
            self.ask("issue", [])
        hold = self.hold(self.sub_agent)
        self.execute("UPDATE agencies SET status = 'Blocked' WHERE id = :id", id=self.global_travel)
        with self.assertRaisesRegex(ValueError, "not active"):
            self.ask("issue", [], hold)
        self.execute("UPDATE agencies SET status = 'Active'")
        self.assertEqual(self.ask("issue", [], hold)["status"], "pending")

    def test_a_request_takes_full_ticket_numbers_and_at_most_nine(self):
        number = "1570032097634"
        self.assertEqual(TicketRequest(type="refund", tickets=[number]).tickets, [number])
        with self.assertRaises(ValueError):
            TicketRequest(type="refund", tickets=[number] * 10)

    def test_a_reissue_price_is_accepted_once_and_staff_are_told(self):
        made = self.ask("reissue")
        with self.assertRaisesRegex(ValueError, "is pending now"):
            requests.accept(self.me, made["uuid"])
        self.execute("UPDATE at_after_sales_requests SET status = 'quoted', quote_amount = 4500, tell_staff = 0")
        accepted = requests.accept(self.me, made["uuid"])
        self.assertEqual((accepted["status"], accepted["quote_amount"]), ("accepted", "4500.00"))
        self.assertEqual(self.row("at_after_sales_requests", made["id"])["tell_staff"], 1)
        for act in (requests.accept, requests.cancel):
            with self.assertRaisesRegex(ValueError, "is accepted now"):
                act(self.me, made["uuid"])
        logged = self.query("SELECT causer_id, properties FROM activity_log WHERE subject_type = :t ORDER BY id DESC",
                            t=requests.REQUEST_MODEL)[0]
        self.assertEqual(logged["causer_id"], 9)
        self.assertIn("4500", logged["properties"])

    def test_the_list_says_who_flies_and_puts_what_needs_an_answer_first(self):
        self.execute("UPDATE at_booking_passengers SET first_name = 'RAHIM', last_name = 'UDDIN'")
        self.execute("UPDATE at_booking_segments SET origin = 'DAC', destination = 'DOH'")
        waiting = self.ask("refund")
        self.execute("UPDATE at_after_sales_requests SET status = 'quoted', quote_amount = 4500, updated_at = '2026-01-01 00:00:00'")
        self.ask("reissue")
        listed = requests.page(self.me)
        self.assertEqual((waiting["id"], "RAHIM UDDIN", ["DAC", "DOH"]),
                         (listed["requests"][0]["id"], listed["requests"][0]["passengers"][0], listed["requests"][0]["route"]))
        self.assertEqual((2, 1), (listed["open"], listed["to_answer"]))
        self.assertEqual((1, 2), (requests.page(self.me, kind="refund")["total"], requests.page(self.me, "closed")["open"]))

    def test_the_agency_follows_every_step(self):
        made = self.ask("reissue")
        self.execute("UPDATE at_after_sales_requests SET status = 'quoted', quote_amount = 4500")
        self.insert("at_after_sales_request_events", request_id=made["id"], status="quoted", amount=4500, created_at=str(self.now))
        requests.accept(self.me, made["uuid"])
        request = requests.page(self.me)["requests"][0]
        self.assertEqual([("pending", None), ("quoted", "4500.00"), ("accepted", None)],
                         [(step["status"], step["amount"]) for step in request["steps"]])
        self.assertIsNone(request["returned"])

    def test_a_finished_refund_shows_what_came_back_to_the_wallet(self):
        ticket_money.settle_issue(self.booked, self.global_travel, NET, "BDT", self.ctx)
        made = self.ask("void", self.numbers())
        self.assertIsNone(requests.page(self.me)["requests"][0]["returned"])
        ticket_money.reverse_tickets(self.booked, self.numbers(), False, self.ctx)
        self.execute("UPDATE at_after_sales_requests SET status = 'done' WHERE id = :id", id=made["id"])
        self.assertEqual(f"{NET:.2f}", requests.page(self.me, "closed")["requests"][0]["returned"]["amount"])

    def test_a_cancelled_request_can_be_sent_again(self):
        self.assertEqual(requests.cancel(self.me, self.ask()["uuid"])["status"], "cancelled")
        self.assertEqual(self.ask()["status"], "pending")
        self.assertEqual(requests.page(self.me, "closed")["total"], 1)


class NoticesTest(PortalTestCase):
    def notice(self, title="Flight time changed", user=9, model=notices.BOOKING_MODEL, about=None, sent="2026-12-01 10:00:00", **more):
        made = self.insert("notifications", title=title, body="", type="info", source_ref_type=model, source_ref_id=about,
                           publish_at=sent, **more)
        return self.insert("notification_recipients", notification_id=made, user_id=user)

    def test_a_notice_opens_its_booking(self):
        self.notice(about=self.booked)
        self.notice("Reissue price", model=notices.REQUEST_MODEL, about=self.ask()["id"], sent="2026-12-02 10:00:00")
        self.notice("Loan due", model=None, sent="2026-12-03 10:00:00")
        shown = notices.page(self.me)
        self.assertEqual([("Loan due", None), ("Reissue price", self.booked), ("Flight time changed", self.booked)],
                         [(n["title"], n["booking_id"]) for n in shown["notices"]])
        self.assertEqual((3, 3), (shown["total"], shown["unread"]))

    def test_a_finance_notice_is_about_the_wallet(self):
        self.notice("Booked")
        self.notice("Deposit refused", model=None, source="finance", sent="2026-12-02 10:00:00")
        self.assertEqual([("Deposit refused", True), ("Booked", False)],
                         [(n["title"], n["about_wallet"]) for n in notices.page(self.me)["notices"]])

    def test_only_the_users_own_current_notices_are_shown(self):
        self.notice(user=10)
        self.notice(sent="2099-01-01 00:00:00")
        self.notice(expired_at="2026-12-01 11:00:00")
        self.notice(deleted_at="2026-12-01 11:00:00")
        self.assertEqual(0, notices.page(self.me)["total"])

    def test_read_ones_leave_the_unread_list(self):
        first, _ = self.notice("One"), self.notice("Two")
        notices.read(self.me, first)
        notices.read(self.me, first)
        self.assertEqual(["Two"], [n["title"] for n in notices.page(self.me, unread_only=True)["notices"]])
        notices.read_all(self.me)
        self.assertEqual((2, 0), (notices.page(self.me)["total"], notices.page(self.me)["unread"]))

    def test_nobody_reads_the_notice_of_another(self):
        other = self.notice(user=10)
        with self.assertRaises(PermissionError):
            notices.read(self.me, other)
        notices.read_all(self.me)
        self.assertIsNone(self.query("SELECT read_at FROM notification_recipients WHERE id = :id", id=other)[0]["read_at"])


class AccessTest(PortalTestCase):
    def as_caller(self, caller, permission=None, granted=True):
        with mock.patch.object(access, "get_caller", return_value=caller), \
                mock.patch.object(access, "has_permission", return_value=granted):
            return access.agency_user(None, permission)

    def test_only_agency_people_with_the_right_get_in(self):
        self.assertEqual(self.as_caller(self.me, access.BOOK), self.me)
        nobody = (Caller(user_id="1", ids=frozenset(), is_background=True),
                  Caller(user_id="1", ids=frozenset(), is_our_staff=True),
                  Caller(user_id="1", ids=frozenset(), agency_id=1, is_our_staff=True))
        for caller in nobody:
            with self.assertRaises(PermissionError):
                self.as_caller(caller)
        with self.assertRaisesRegex(PermissionError, "agency's admin"):
            self.as_caller(self.me, access.BOOK, granted=False)


class WalletTest(PortalTestCase):
    SLIP = b"%PDF-1.4 slip"

    def deposit(self, caller=None, slip=SLIP, **changes):
        values = {"requested_amount": Decimal("50000"), "method": "cheque", "bank_account": "DBBL 1234", "reference": "CHQ-1",
                  "deposit_date": datetime.date(2026, 12, 1), "depositor": None, "purpose": None, **changes}
        return wallet.report_deposit(caller or self.me, values, "slip.pdf", slip)

    def test_the_statement_has_the_balance_after_each_movement(self):
        agency = self.agency("Paid", deposit=1000)
        wallet_id = self.wallet(agency)["id"]
        postings.wallet_movement(wallet_id, 500, "Deposit", "Second deposit", "1100", "second", self.ctx)
        me = self.caller(agency)
        found = wallet.statement(me)
        self.assertEqual([(x["kind"], x["added"], x["balance"]) for x in found["lines"]],
                         [("Deposit", "500.00", "1500.00"), ("Deposit", "1000.00", "1000.00")])
        second = wallet.statement(me, number=2, size=1)
        self.assertEqual((second["lines"][0]["balance"], second["total"]), ("1000.00", 2))
        self.assertEqual(wallet.statement(me, last=datetime.date(2000, 1, 1))["total"], 0)

    def test_a_ticket_line_names_its_passenger_and_ticket(self):
        agency = self.agency("Names", deposit=200000)
        self.supplier_account("bsp")
        booked = self.booking(agency)
        self.execute("UPDATE at_booking_passengers SET first_name = 'RAHIM', last_name = 'UDDIN' WHERE booking_id = :b", b=booked)
        ticket_money.settle_issue(booked, agency, NET, "BDT", self.ctx)
        sale, deposit = wallet.statement(self.caller(agency))["lines"]
        self.assertEqual((sale["passenger"], sale["ticket_number"], sale["booking_id"]), ("RAHIM UDDIN", f"T{booked}-1", booked))
        self.assertEqual((deposit["passenger"], deposit["ticket_number"], deposit["booking_id"]), ("", None, None))

    def test_only_the_accounts_staff_chose_are_shown_without_the_notes(self):
        paid = dict(uuid="a", type="bank", bank_name="City Bank", account_name="Our Company", account_number="1401", routing_number="225", notes="secret")
        self.insert("fin_bank_accounts", name="City", show_to_agencies=1, **paid)
        self.insert("fin_bank_accounts", name="Hidden", **paid)
        self.insert("fin_bank_accounts", name="Closed", show_to_agencies=1, is_active=0, **paid)
        self.assertEqual(contact.bank_accounts(), [{key: paid[key] for key in ("type", "bank_name", "account_name", "account_number", "routing_number")}])

    def test_our_phone_is_what_staff_wrote_for_agencies(self):
        with finance_transaction() as store:
            self.assertEqual(contact.our_team(store), {"phone": None, "whatsapp": None, "email": None, "hours": None})
        self.insert("company_settings", phone="+1-555-0123", support_phone="+880 1700", support_whatsapp="")
        with finance_transaction() as store:
            self.assertEqual(contact.our_team(store), {"phone": "+880 1700", "whatsapp": None, "email": None, "hours": None})

    def test_nobody_sees_the_wallet_of_a_sub_agency(self):
        sub = self.agency("Rich sub agent", parent=self.global_travel, deposit=700)
        self.assertEqual(wallet.statement(self.caller(self.global_travel, sub))["total"], 0)

    def set_deposit_limit(self, value):
        self.execute("DELETE FROM fin_settings")
        self.insert("fin_settings", key=wallet.SETTING_DEPOSIT_LIMIT, value=value)

    def test_a_deposit_above_the_limit_is_refused(self):
        self.assertEqual(wallet.how_to_pay()["deposit_limit"], "5000000.00")
        self.set_deposit_limit("60000")
        self.assertEqual(wallet.how_to_pay()["deposit_limit"], "60000.00")
        with self.assertRaisesRegex(ValueError, "up to BDT 60,000.00"):
            self.deposit(requested_amount=Decimal("60000.01"))
        self.assertEqual(self.count("fin_portal_deposits"), 0)
        self.deposit(requested_amount=Decimal("60000"))
        self.assertEqual(self.count("fin_portal_deposits"), 1)

    def test_zero_removes_the_deposit_limit_and_a_wrong_value_keeps_the_default(self):
        self.set_deposit_limit("abc")
        self.assertEqual(wallet.how_to_pay()["deposit_limit"], "5000000.00")
        self.set_deposit_limit("0")
        self.assertIsNone(wallet.how_to_pay()["deposit_limit"])
        self.deposit(requested_amount=Decimal("90000000"))
        self.assertEqual(self.count("fin_portal_deposits"), 1)

    def test_a_deposit_waits_for_the_back_office_with_its_slip(self):
        self.deposit()
        row = self.row("fin_portal_deposits", 1)
        self.assertEqual((row["status"], row["agency_id"], base64.b64decode(row["slip"])), ("waiting", self.global_travel, self.SLIP))
        with self.assertRaisesRegex(ValueError, "already sent"):
            self.deposit()
        shown = wallet.deposits(self.me)["deposits"][0]
        self.assertEqual((shown["status"], shown["requested_amount"], "slip" in shown), ("waiting", "50000.00", False))
        self.assertEqual(wallet.deposits(self.caller(self.other))["total"], 0)

    def test_a_wrong_slip_date_or_reference_is_refused(self):
        for changes, reason in (({"slip": b"<html>"}, "JPG, PNG or PDF"), ({"slip": b"%PDF" + b"0" * wallet.MAX_SLIP_BYTES}, "5 MB"),
                                ({"deposit_date": datetime.date(2099, 1, 1)}, "future"), ({"reference": "--"}, "reference")):
            with self.assertRaisesRegex(ValueError, reason):
                self.deposit(**changes)
        self.execute("UPDATE fin_wallets SET is_frozen = 1")
        with self.assertRaisesRegex(ValueError, "contact us"):
            self.deposit()
        self.assertEqual(self.count("fin_portal_deposits"), 0)

    def test_a_request_shows_once_and_a_rejected_one_says_why(self):
        self.deposit()
        request = self.insert("fin_limit_requests", uuid="r1", number="LR-2026-00001", agency_id=self.global_travel,
                              wallet_id=self.wallet(self.global_travel)["id"], type="deposit_in_clearing", requested_amount=50000,
                              status="rejected", created_at="2026-12-02 10:00:00")
        self.execute("UPDATE fin_portal_deposits SET status = 'taken', limit_request_id = :id", id=request)
        self.insert("fin_limit_request_events", limit_request_id=request, to_status="rejected", remark="Slip not readable", created_at="2026-12-02")
        found = wallet.deposits(self.me)
        self.assertEqual([(d["number"], d["answer"]) for d in found["deposits"]], [("LR-2026-00001", "Slip not readable")])

