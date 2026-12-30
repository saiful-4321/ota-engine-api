"""Journal rules, and the money of a ticket: hold, issue, void, refund, reissue, and the sub agent's books."""

import datetime
import unittest
from unittest import mock

from app.helpers.finance import booking, journal, postings
from app.helpers.finance.journal import Entry, Line
from app.helpers.finance.money import D
from app.helpers.finance.store import finance_transaction
from app.helpers.finance.wallets import InsufficientFundsError

from tests.finance.finance_db import GROSS, NET, FinanceTestCase, money

DEPOSIT = 200000


class JournalRulesTest(FinanceTestCase):
    def post(self, key, lines):
        with finance_transaction() as s:
            return journal.post(s, Entry(event_type="test", idempotency_key=key, lines=lines))

    def test_an_unbalanced_entry_is_refused(self):
        with self.assertRaises(journal.UnbalancedEntryError):
            self.post("k", [Line("1100", debit=D(100)), Line("2900", credit=D(99))])
        self.assertEqual(self.count("fin_journal_entries"), 0)

    def test_a_line_needs_exactly_one_positive_side(self):
        for line in (Line("1100"), Line("1100", debit=D(5), credit=D(5)), Line("1100", debit=D(-5))):
            with self.assertRaises(journal.UnbalancedEntryError):
                self.post("k", [line])

    def test_the_same_key_posts_once_and_leaves_no_gap_in_the_numbers(self):
        lines = [Line("1100", debit=D(100)), Line("2900", credit=D(100))]
        first, again, second = self.post("a", lines), self.post("a", lines), self.post("b", lines)

        self.assertEqual((first.entry_no, again.entry_no, second.entry_no),
                         ("JE-2026-000001", "JE-2026-000001", "JE-2026-000002"))
        self.assertFalse(again.created)


class TicketMoneyTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=DEPOSIT)
        self.bsp = self.supplier_account("bsp")

    def issued(self, **options) -> int:
        booking_id = self.booking(self.agency_id, **options)
        booking.settle_issue(booking_id, self.agency_id, NET, "BDT", self.ctx)
        return booking_id

    # ── Hold and issue ───────────────────────────────────────────────────
    def test_a_hold_lasts_until_the_time_limit_but_never_gets_shorter(self):
        key = booking.reserve(self.agency_id, NET, "BDT", 1, None, self.ctx)
        booking_id = self.booking(self.agency_id)
        hours = lambda n: self.now + datetime.timedelta(hours=n)
        booking.attach(key, booking_id, "PNR", hours(8))
        ends = lambda: str(self.query("SELECT expires_at FROM fin_wallet_holds")[0]["expires_at"])[:19]

        self.assertEqual(booking.keep_holds_until(booking_id, hours(5)), 0)
        self.assertEqual(ends(), str(hours(8))[:19])
        self.assertEqual(booking.keep_holds_until(booking_id, hours(30)), 1)
        self.assertEqual(ends(), str(hours(30))[:19])
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=NET)

    def test_a_booking_only_holds_money(self):
        key = booking.reserve(self.agency_id, NET, "BDT", 1, None, self.ctx)

        self.assertWallet(self.agency_id, DEPOSIT, on_hold=NET)
        self.assertAccounts({"1100": DEPOSIT, "2100": -DEPOSIT})

        booking.cancel_reservation(key, "Cancelled", self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT)

    def test_the_hold_becomes_the_price_the_airline_booked_at(self):
        for booked in (NET - 16.15, NET + 16.15):
            with self.subTest(booked):
                agency_id = self.agency(deposit=DEPOSIT)
                key = booking.reserve(agency_id, NET, "BDT", 1, None, self.ctx)
                booking_id = self.booking(agency_id, tickets=0)
                booking.attach(key, booking_id, "PNR", None, booked=(booked, "BDT"), ctx=self.ctx)
                self.assertWallet(agency_id, DEPOSIT, on_hold=booked)
                self.assertEqual(booking.held_for(booking_id, agency_id), money(booked))
                booking.release_holds(booking_id, "cancel", None, self.ctx)
                self.assertWallet(agency_id, DEPOSIT)

    def test_a_price_the_wallet_cannot_hold_leaves_the_first_hold(self):
        agency_id = self.agency(deposit=NET)
        key = booking.reserve(agency_id, NET, "BDT", 1, None, self.ctx)
        booking_id = self.booking(agency_id, tickets=0)
        booking.attach(key, booking_id, "PNR", None, booked=(NET + 100, "BDT"), ctx=self.ctx)
        self.assertWallet(agency_id, NET, on_hold=NET)
        self.assertEqual(booking.held_for(booking_id, agency_id), money(NET))

    def test_a_correction_that_fails_still_links_the_hold(self):
        key = booking.reserve(self.agency_id, NET, "BDT", 1, None, self.ctx)
        booking_id = self.booking(self.agency_id, tickets=0)
        booking.attach(key, booking_id, "PNR", None, booked=(NET, "XYZ"), ctx=self.ctx)
        self.assertEqual(booking.held_for(booking_id, self.agency_id), money(NET))

    def test_both_tiers_get_the_booked_price(self):
        sub = self.agency(deposit=DEPOSIT, parent=self.agency_id)
        self.insert("sub_agency_pricing_rules", parent_agency_id=self.agency_id, sub_agency_id=sub, adjustment="markup",
                    amount_type="percentage", value=5, flat_basis="per_booking", is_active=1)
        key = booking.reserve(sub, 1000, "BDT", 1, None, self.ctx)
        booking.attach(key, self.booking(sub, tickets=0), "PNR", None, booked=(900, "BDT"), ctx=self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=900)
        self.assertWallet(sub, DEPOSIT, on_hold=945)

    def test_a_booking_needs_enough_available_money(self):
        poor = self.agency(deposit=10000, credit_limit=28619)
        self.assertRefused("insufficient_funds", booking.reserve, poor, NET, "BDT", 1, None, self.ctx)

        self.execute("UPDATE fin_wallets SET credit_limit = 28620 WHERE payable_id = :a", a=poor)
        booking.reserve(poor, NET, "BDT", 1, None, self.ctx)
        self.assertWallet(poor, 10000, on_hold=NET)

    def _refusal_read_by(self, reader, payer):
        with self.assertRaises(InsufficientFundsError) as caught:
            booking.reserve(payer, 1000, "BDT", 1, None, self.ctx)
        return caught.exception.for_agency(reader, "book the flight again")

    def test_an_agency_reads_what_is_missing_in_its_own_wallet(self):
        poor = self.agency(deposit=900)
        refusal = self._refusal_read_by(poor, poor)
        self.assertEqual(str(refusal), "Your wallet is short by BDT 100.00. Report a deposit, then book the flight again.")
        self.assertEqual((refusal.http_status, refusal.details), (402, {"short": "100.00"}))

    def test_a_sub_agency_never_reads_the_balance_of_its_main_agency(self):
        main = self.agency(deposit=321)
        sub = self.agency(deposit=DEPOSIT, parent=main)
        refusal = self._refusal_read_by(sub, sub)
        self.assertNotIn("321", str(refusal))
        self.assertIn("other agency", str(refusal))
        self.assertEqual(refusal.details, {})

    def test_held_money_cannot_be_used_for_another_booking(self):
        agency_id = self.agency(deposit=NET * 2 - 1)
        booking.reserve(agency_id, NET, "BDT", 1, None, self.ctx)
        self.assertRefused("insufficient_funds", booking.reserve, agency_id, NET, "BDT", 1, None, self.ctx)
        self.assertWallet(agency_id, NET * 2 - 1, on_hold=NET)

    def test_a_frozen_wallet_cannot_book(self):
        self.execute("UPDATE fin_wallets SET is_frozen = 1")
        self.assertRefused("wallet_frozen", booking.reserve, self.agency_id, NET, "BDT", 1, None, self.ctx)

    def test_an_expired_hold_is_released(self):
        booking.reserve(self.agency_id, NET, "BDT", 1, self.now + datetime.timedelta(hours=1), self.ctx)
        self.assertEqual(booking.expire_holds(), 0)

        self.now += datetime.timedelta(hours=2)
        self.assertEqual(booking.expire_holds(), 1)
        self.assertWallet(self.agency_id, DEPOSIT)

    def test_issue_releases_the_hold_and_splits_the_price(self):
        booking_id = self.booking(self.agency_id)
        booking.attach(booking.reserve(self.agency_id, NET, "BDT", 1, None, self.ctx), booking_id, "PNR", None)

        result = booking.settle_issue(booking_id, self.agency_id, NET, "BDT", self.ctx)

        self.assertEqual(result["tiers"][0]["invoice"], "INV-2026-00001")
        self.assertWallet(self.agency_id, DEPOSIT - NET)
        self.assertSupplierBalance(self.bsp, 37200)
        self.assertAccounts({"1100": DEPOSIT, "2100": -(DEPOSIT - NET), "2200": -37200, "4100": -2800, "4200": -500,
                             "2400": -120, "5100": 2000})

    def test_issue_charges_once(self):
        booking_id = self.issued()
        self.assertEqual(booking.settle_issue(booking_id, self.agency_id, NET, "BDT", self.ctx)["status"], "already_charged")
        self.assertWallet(self.agency_id, DEPOSIT - NET)

    def test_issue_holds_only_what_the_booking_did_not(self):
        booking_id = self.booking(self.agency_id)
        booking.attach(booking.reserve(self.agency_id, NET, "BDT", 1, None, self.ctx), booking_id, "PNR", None)

        booking.prepare_issue(booking_id, self.agency_id, NET + 380, "BDT", self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=NET + 380)

        booking.release_issue_holds(booking_id, self.ctx)   # the airline refused: the booking hold stays
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=NET)

    def test_an_unknown_issue_outcome_keeps_the_money_held(self):
        booking_id = self.booking(self.agency_id)
        booking.prepare_issue(booking_id, self.agency_id, NET, "BDT", self.ctx)
        booking.mark_issue_unknown(booking_id)

        self.now += datetime.timedelta(hours=1)   # an ordinary issue hold lasts 30 minutes
        self.assertEqual(booking.expire_holds(), 0)
        self.assertWallet(self.agency_id, DEPOSIT, on_hold=NET)

    def test_a_foreign_fare_is_charged_in_taka(self):
        self.insert("currencies", code="BDT", exchange_rate=1)
        self.insert("currencies", code="USD", exchange_rate="0.008")
        booking_id = self.booking(self.agency_id, net=False)
        booking.settle_issue(booking_id, self.agency_id, 300, "USD", self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT - 37500)

    # ── Void ─────────────────────────────────────────────────────────────
    def test_a_frozen_wallet_still_pays_for_a_ticket_the_airline_issued(self):
        booking_id = self.booking(self.agency_id)
        self.execute("UPDATE fin_wallets SET is_frozen = 1")

        booking.settle_issue(booking_id, self.agency_id, NET, "BDT", self.ctx)

        self.assertWallet(self.agency_id, DEPOSIT - NET)

    def test_void_puts_every_account_back(self):
        before = self.accounts()
        booking_id = self.issued(tickets=2)

        for _ in range(2):   # a repeat credits nothing more
            booking.reverse_tickets(booking_id, self.tickets(booking_id), True, self.ctx)

        self.assertEqual(self.accounts(), before)
        self.assertWallet(self.agency_id, DEPOSIT)
        self.assertSupplierBalance(self.bsp, 0)

    def test_voiding_one_of_two_tickets_returns_its_half(self):
        booking_id = self.issued(tickets=2)
        booking.reverse_tickets(booking_id, self.tickets(booking_id)[:1], False, self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT - NET / 2)

    def test_a_void_after_a_refund_pays_nothing_more(self):
        booking_id = self.issued()
        booking.refund_tickets(booking_id, self.tickets(booking_id), GROSS, "BDT", self.ctx)

        result = booking.reverse_tickets(booking_id, self.tickets(booking_id), True, self.ctx)

        self.assertEqual(result["status"], "already_refunded")
        self.assertWallet(self.agency_id, DEPOSIT - NET + 38000)

    def test_a_void_after_one_ticket_is_refunded_returns_only_the_other(self):
        booking_id = self.issued(tickets=2)
        first, second = self.tickets(booking_id)
        booking.refund_tickets(booking_id, [first], GROSS / 2, "BDT", self.ctx)
        after_refund = D(self.wallet(self.agency_id)["balance"])

        booking.reverse_tickets(booking_id, [first, second], False, self.ctx)

        self.assertWallet(self.agency_id, after_refund + D(NET) / 2)

    # ── Refund ───────────────────────────────────────────────────────────
    def refund(self, amount, **options):
        booking_id = self.issued(**options)
        return booking.refund_tickets(booking_id, self.tickets(booking_id), amount, "BDT", self.ctx)["tiers"][0]

    def test_a_full_refund_takes_the_agent_commission_back(self):
        result = self.refund(GROSS)

        self.assertEqual((D(result["amount"]), D(result["commission_recalled"])), (D(38000), D(2000)))
        self.assertWallet(self.agency_id, DEPOSIT - NET + 38000)
        self.assertNotIn("5100", self.accounts())

    def test_a_partial_refund_takes_commission_back_in_proportion(self):
        result = self.refund(20000)
        self.assertEqual((D(result["amount"]), D(result["commission_recalled"])), (D(19000), D(1000)))

    def test_full_mode_takes_all_the_commission_back_on_a_partial_refund(self):
        self.assertEqual(D(self.refund(20000, refund_mode="full")["amount"]), D(18000))

    def test_a_refund_never_exceeds_what_was_charged(self):
        self.refund(GROSS, refund_mode="none")
        self.assertWallet(self.agency_id, DEPOSIT)

    def test_a_refund_is_credited_once(self):
        booking_id = self.issued()
        for _ in range(2):
            booking.refund_tickets(booking_id, self.tickets(booking_id), GROSS, "BDT", self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT - NET + 38000)

    def test_taxes_refunded_weeks_later_reach_the_agency(self):
        booking_id = self.issued()
        booking.refund_tickets(booking_id, self.tickets(booking_id), 20000, "BDT", self.ctx)
        after_fare = D(self.wallet(self.agency_id)["balance"])

        for _ in range(2):   # the same refund number posts once
            booking.refund_tickets(booking_id, self.tickets(booking_id), 5000, "BDT", self.ctx, reference="RF-2")

        self.assertGreater(D(self.wallet(self.agency_id)["balance"]), after_fare)
        self.assertWallet(self.agency_id, DEPOSIT - NET + 19000 + 4750)

    def test_after_a_full_refund_nothing_is_owed_and_no_commission_is_left(self):
        for mode in ("proportional", "full", "none"):
            with self.subTest(mode=mode):
                self.refund(GROSS, refund_mode=mode)
                accounts = self.accounts()
                self.assertNotIn("4100", accounts)
                self.assertNotIn("2200", accounts)
                self.assertSupplierBalance(self.bsp, 0)

    def test_a_partial_refund_gives_the_airline_s_commission_back_in_proportion(self):
        self.refund(20000)
        self.assertEqual(self.accounts()["4100"], -1400)
        self.assertSupplierBalance(self.bsp, 37200 - 20000 + 1400)

    def test_refunding_one_of_two_tickets_leaves_the_other_s_commission(self):
        booking_id = self.issued(tickets=2)
        first, second = self.tickets(booking_id)
        booking.refund_tickets(booking_id, [first], GROSS / 2, "BDT", self.ctx)
        self.assertEqual(self.accounts()["4100"], -1400)
        self.assertSupplierBalance(self.bsp, 18600)

        booking.refund_tickets(booking_id, [second], GROSS / 2, "BDT", self.ctx)
        self.assertNotIn("4100", self.accounts())
        self.assertSupplierBalance(self.bsp, 0)

    def test_a_prepaid_supplier_owes_back_exactly_what_the_ticket_cost(self):
        self.execute("DELETE FROM fin_supplier_accounts")
        self.supplier_account("prepaid", deposit=50000)
        self.refund(GROSS)
        accounts = self.accounts()
        self.assertEqual((accounts["1300"], accounts["1310"]), (50000 - 37200, 37200))
        self.assertNotIn("4100", accounts)

    def test_a_gross_booking_has_no_commission_to_give_back(self):
        booking_id = self.booking(self.agency_id, net=False)
        booking.settle_issue(booking_id, self.agency_id, GROSS, "BDT", self.ctx)
        booking.refund_tickets(booking_id, self.tickets(booking_id), GROSS, "BDT", self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT)
        self.assertNotIn("4100", self.accounts())
        self.assertSupplierBalance(self.bsp, 0)

    # ── Reissue ──────────────────────────────────────────────────────────
    def reissue(self, amount, fare_difference=0, **options) -> int:
        booking_id = self.issued(**options)
        old = self.query("SELECT * FROM at_flight_tickets WHERE booking_id = :b", b=booking_id)[0]
        self.ticket(booking_id, "NEW", old["passenger_id"], GROSS + amount, replaces=old["id"])
        for _ in range(2):   # a repeat charges nothing more
            booking.charge_extra(booking_id, amount, "BDT", [old["ticket_number"]], "R1", self.ctx,
                                 fare_difference=fare_difference)
        return booking_id

    def test_a_reissue_charges_the_difference_and_a_later_void_returns_everything(self):
        booking_id = self.reissue(5000)
        self.assertWallet(self.agency_id, DEPOSIT - NET - 5000)
        self.assertSupplierBalance(self.bsp, 37200 + 5000)

        booking.reverse_tickets(booking_id, ["NEW"], False, self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT)

    def test_a_reissue_pays_no_commission_while_the_airline_pays_us_none(self):
        self.reissue(5000, fare_difference=4000, reissue_rate="0.05")
        self.assertWallet(self.agency_id, DEPOSIT - NET - 5000)

    def test_a_reissue_pays_commission_up_to_what_the_airline_pays_us(self):
        with mock.patch.object(booking, "SUPPLIER_REISSUE_COMMISSION_RATE", D("0.03")):
            self.reissue(5000, fare_difference=4000, reissue_rate="0.05")
        self.assertWallet(self.agency_id, DEPOSIT - NET - 4880)

    def test_a_reissue_is_held_before_the_airline_is_asked(self):
        booking_id = self.issued()
        booking.prepare_extra(booking_id, 5000, "BDT", self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT - NET, on_hold=5000)
        booking.release_extra_holds(booking_id, self.ctx)
        self.assertWallet(self.agency_id, DEPOSIT - NET)


class SubAgentTest(FinanceTestCase):
    def test_the_sub_agent_pays_its_main_agency_in_a_separate_ledger(self):
        main = self.agency("Main", deposit=100000)
        sub = self.agency("Sub", deposit=100000, parent=main)
        self.insert("sub_agency_pricing_rules", parent_agency_id=main, sub_agency_id=sub, adjustment="markup",
                    amount_type="flat", value=1000, flat_basis="per_booking", is_active=1)
        booking_id = self.booking(sub, net=False)

        booking.settle_issue(booking_id, sub, GROSS, "BDT", self.ctx)
        self.assertWallet(main, 60000)
        self.assertWallet(sub, 59000)
        self.assertAccounts({"2100": 41000, "4900": -41000}, ledger="sub")

        booking.refund_tickets(booking_id, self.tickets(booking_id), GROSS, "BDT", self.ctx)
        self.assertWallet(main, 100000)
        self.assertWallet(sub, 99000)   # the main agency keeps its markup

        self.assertEqual(self.accounts("sub"), {"2100": D("1000.0000"), "4900": D("-1000.0000")})


    def test_a_sub_agent_also_gets_our_markup_back_when_the_airline_cancelled(self):
        main = self.agency("Main", deposit=100000)
        sub = self.agency("Sub", deposit=100000, parent=main)
        booking_id = self.booking(sub)
        booking.settle_issue(booking_id, sub, NET, "BDT", self.ctx)
        booking.refund_tickets(booking_id, self.tickets(booking_id), GROSS, "BDT", self.ctx, airline_cancelled=True)
        self.assertWallet(main, 100000 - 120)       # only the AIT stays
        self.assertWallet(sub, 100000 - 120)

    def test_a_sub_agent_with_a_full_discount_pays_nothing_and_the_main_agency_is_charged(self):
        main = self.agency("Main", deposit=100000)
        sub = self.agency("Sub", deposit=100000, parent=main)
        self.insert("sub_agency_pricing_rules", parent_agency_id=main, sub_agency_id=sub, adjustment="discount",
                    amount_type="percentage", value=100, flat_basis="per_booking", is_active=1)
        booking_id = self.booking(sub, net=False)

        booking.settle_issue(booking_id, sub, GROSS, "BDT", self.ctx)

        self.assertWallet(main, 60000)
        self.assertWallet(sub, 100000)


    def test_a_sub_agent_of_a_suspended_or_deleted_main_agency_cannot_issue(self):
        for change in ("UPDATE agencies SET status = 'suspended' WHERE id = :m",
                       "UPDATE agencies SET deleted_at = '2026-12-01' WHERE id = :m"):
            with self.subTest(change=change):
                main = self.agency("Main", deposit=100000)
                sub = self.agency("Sub", deposit=100000, parent=main)
                booking_id = self.booking(sub, net=False)
                self.execute(change, m=main)

                self.assertRefused("agency_inactive", booking.prepare_issue, booking_id, sub, GROSS, "BDT", self.ctx)
                self.assertWallet(sub, 100000)

    def test_a_suspended_main_agency_still_pays_for_a_ticket_already_issued(self):
        main = self.agency("Main", deposit=100000)
        sub = self.agency("Sub", deposit=100000, parent=main)
        booking_id = self.booking(sub, net=False)
        self.execute("UPDATE agencies SET status = 'suspended' WHERE id = :m", m=main)

        booking.settle_issue(booking_id, sub, GROSS, "BDT", self.ctx)

        self.assertWallet(main, 60000)


class WalletRequestTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=1000)

    def request(self, tx_type, amount, maker=1) -> int:
        return self.insert("fin_transactions", uuid=f"tx-{tx_type}-{amount}", wallet_id=self.wallet(self.agency_id)["id"],
                           type=tx_type, status="pending", amount=amount, balance_after=0, maker_id=maker,
                           description=tx_type)

    def test_approval_moves_the_money_once(self):
        request = self.request("Deposit", 500)
        self.assertWallet(self.agency_id, 1000)

        for _ in range(2):
            result = postings.approve_transaction(request, 2, None, self.ctx)

        self.assertEqual(result["status"], "already_approved")
        self.assertWallet(self.agency_id, 1500)
        self.assertAccounts({"1100": 1500, "2100": -1500})

    def test_an_adjustment_goes_to_suspense(self):
        postings.approve_transaction(self.request("Adjustment", -300), 2, None, self.ctx)
        self.assertAccounts({"1100": 1000, "2100": -700, "2900": -300})

    def test_a_maker_cannot_approve_their_own_request_but_a_super_admin_can(self):
        request = self.request("Deposit", 500)
        self.assertRefused("maker_checker", postings.approve_transaction, request, 1, None, self.ctx)

        with mock.patch.object(postings, "_is_super_admin", return_value=True):
            postings.approve_transaction(request, 1, None, self.ctx)
        self.assertWallet(self.agency_id, 1500)

    def test_a_large_amount_needs_a_second_person_even_for_a_super_admin(self):
        at_limit, below = self.request("Deposit", 500000), self.request("Deposit", 499999)
        with mock.patch.object(postings, "_is_super_admin", return_value=True):
            self.assertRefused("maker_checker", postings.approve_transaction, at_limit, 1, None, self.ctx)
            postings.approve_transaction(below, 1, None, self.ctx)
            postings.approve_transaction(at_limit, 2, None, self.ctx)

            self.insert("fin_settings", key=postings.SETTING_SECOND_APPROVER, value="1000")
            withdrawal = self.request("Withdrawal", -1000)
            self.assertRefused("maker_checker", postings.approve_transaction, withdrawal, 1, None, self.ctx)
            self.execute("UPDATE fin_settings SET value = '0'")
            postings.approve_transaction(withdrawal, 1, None, self.ctx)

    def test_a_withdrawal_needs_the_money(self):
        self.assertRefused("insufficient_funds", postings.approve_transaction, self.request("Withdrawal", -1001), 2, None, self.ctx)
        self.assertWallet(self.agency_id, 1000)

    def test_a_withdrawal_never_takes_the_credit_limit(self):
        agency_id = self.agency("Credit", deposit=1000, credit_limit=50000)
        wallet_id = self.wallet(agency_id)["id"]
        request = self.insert("fin_transactions", uuid="tx-credit", wallet_id=wallet_id, type="Withdrawal",
                              status="pending", amount=-40000, balance_after=0, maker_id=1, description="Out")

        self.assertRefused("insufficient_funds", postings.approve_transaction, request, 2, None, self.ctx)
        self.assertWallet(agency_id, 1000)

    def test_a_deposit_with_a_minus_amount_is_refused(self):
        self.assertRefused("wrong_sign", postings.approve_transaction, self.request("Deposit", -500), 2, None, self.ctx)
        self.assertWallet(self.agency_id, 1000)

    def test_an_approval_without_a_checker_is_refused(self):
        self.assertRefused("no_checker", postings.approve_transaction, self.request("Deposit", 500), None, None, self.ctx)
        self.assertWallet(self.agency_id, 1000)

    def test_a_withdrawal_with_a_plus_amount_is_refused(self):
        self.assertRefused("insufficient_funds", postings.approve_transaction, self.request("Withdrawal", 500), 2, None, self.ctx)
        self.assertWallet(self.agency_id, 1000)

    def test_a_hold_past_its_time_limit_is_released_not_captured(self):
        wallet_id = self.wallet(self.agency_id)["id"]
        a_minute_ago = (self.now - datetime.timedelta(minutes=1)).isoformat()
        hold = postings.hold_place(wallet_id, 400, "Check", a_minute_ago, self.ctx)["hold_id"]

        self.assertRefused("hold_expired", postings.hold_release, hold, True, self.ctx)
        self.assertWallet(self.agency_id, 1000, on_hold=400)
        postings.hold_release(hold, False, self.ctx)
        self.assertWallet(self.agency_id, 1000)

    def test_a_hold_is_released_or_captured(self):
        wallet_id = self.wallet(self.agency_id)["id"]
        first, second = (postings.hold_place(wallet_id, 400, "Check", None, self.ctx)["hold_id"] for _ in range(2))
        self.assertWallet(self.agency_id, 1000, on_hold=800)

        postings.hold_release(first, False, self.ctx)
        postings.hold_release(second, True, self.ctx)
        self.assertWallet(self.agency_id, 600)
        self.assertRefused("hold_cleared", postings.hold_release, first, False, self.ctx)
