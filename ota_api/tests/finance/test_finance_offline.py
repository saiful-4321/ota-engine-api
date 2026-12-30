"""Offline entries: a ticket, refund or reissue done outside the system posts like an online one."""

import json

from app.helpers.finance import booking, offline, postings
from app.helpers.finance.money import D

from tests.finance.finance_db import NET, FinanceTestCase

DEPOSIT = 200000

# The finance document's example ticket, typed by hand: 35,000 + 5,000 tax, the agency pays 38,620
TICKET = {"ticket_number": "157-1111111111", "passenger": "Rahim Uddin", "base_fare": 35000, "tax": 5000}
EARNINGS = {"supplier_commission": 2800, "agent_commission": 2000, "markup": 500, "ait": 120}


class OfflineEntryTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=DEPOSIT)
        self.bsp = self.supplier_account("bsp")

    def entry(self, kind, data, approved=True, **row) -> int:
        entry_id = self.insert("fin_offline_entries", uuid=f"offline-{self.count('fin_offline_entries')}", kind=kind,
                               agency_id=self.agency_id, supplier_id=1, data=json.dumps(data), **row)
        self.approval_id = self.approval(offline.EVENT, "approved" if approved else "rejected",
                                         target=(offline.MODEL, entry_id))
        return entry_id

    def post(self, entry_id):
        return postings.post_event(offline.EVENT, {"offline_entry_id": entry_id,
                                                   "approval_request_id": self.approval_id}, self.ctx)

    def issued(self) -> int:
        result = self.post(self.entry("issue", {"tickets": [TICKET], "airline_code": "QR", **EARNINGS}, pnr="OFF123"))
        return int(result["booking_id"])

    def ticket(self, number):
        return self.query("SELECT * FROM at_flight_tickets WHERE ticket_number = :n", n=number)[0]

    # ── Issue ────────────────────────────────────────────────────────────
    def test_an_offline_ticket_posts_like_an_online_one(self):
        booking_id = self.issued()

        self.assertWallet(self.agency_id, DEPOSIT - NET)
        self.assertSupplierBalance(self.bsp, 37200)
        self.assertAccounts({"1100": DEPOSIT, "2100": -(DEPOSIT - NET), "2200": -37200, "4100": -2800, "4200": -500,
                             "2400": -120, "5100": 2000})
        made = self.row("at_bookings", booking_id)
        self.assertEqual((made["pnr_code"], made["gds_source"], made["status"]), ("OFF123", "OFFLINE", "TICKETED"))
        self.assertEqual(D(self.ticket("1571111111111")["total_amount"]), D(40000))

    def test_a_domestic_ticket_is_kept_as_domestic(self):
        entry = self.entry("issue", {"tickets": [TICKET], "is_domestic": True, **EARNINGS}, pnr="OFF124")
        booking_id = int(self.post(entry)["booking_id"])
        self.assertEqual(self.row("at_bookings", booking_id)["is_domestic"], 1)

    def test_an_entry_posts_once(self):
        entry_id = self.entry("issue", {"tickets": [TICKET], **EARNINGS}, pnr="OFF123")
        self.post(entry_id)
        self.assertEqual(self.post(entry_id)["status"], "already_posted")
        self.assertWallet(self.agency_id, DEPOSIT - NET)

    def test_it_needs_its_own_approval(self):
        entry_id = self.entry("issue", {"tickets": [TICKET], **EARNINGS}, approved=False, pnr="OFF123")
        self.assertRefused("no_approval", self.post, entry_id)
        self.assertEqual(self.count("at_bookings"), 0)

    def test_a_ticket_already_in_the_system_is_refused(self):
        self.issued()
        entry_id = self.entry("issue", {"tickets": [TICKET], **EARNINGS}, pnr="OFF124")
        self.assertRefused("ticket_exists", self.post, entry_id)
        self.assertEqual(self.count("at_bookings"), 1)

    def test_a_commission_above_the_fare_is_refused(self):
        entry_id = self.entry("issue", {"tickets": [TICKET], **EARNINGS, "agent_commission": 50000}, pnr="OFF123")
        self.assertRefused("commission_too_high", self.post, entry_id)
        self.assertEqual(self.count("at_bookings"), 0)

    # ── Refund and reissue ───────────────────────────────────────────────
    def test_an_offline_refund_takes_the_commission_back(self):
        booking_id = self.issued()
        result = self.post(self.entry("refund", {"tickets": ["157-1111111111"], "amount": 40000},
                                      booking_id=booking_id, reference="RF-1"))["tiers"][0]

        self.assertEqual((D(result["amount"]), D(result["commission_recalled"])), (D(38000), D(2000)))
        self.assertWallet(self.agency_id, DEPOSIT - NET + 38000)
        self.assertEqual(self.ticket("1571111111111")["status"], "REFUNDED")

    def test_the_same_airline_refund_is_refused_the_second_time(self):
        booking_id = self.issued()
        self.post(self.entry("refund", {"tickets": ["157-1111111111"], "amount": 40000},
                             booking_id=booking_id, reference="RF-1"))
        again = self.entry("refund", {"tickets": ["157-1111111111"], "amount": 40000},
                           booking_id=booking_id, reference="RF-1")
        self.assertRefused("already_posted", self.post, again)
        self.assertWallet(self.agency_id, DEPOSIT - NET + 38000)

    def test_a_reissue_needs_an_issued_ticket(self):
        booking_id = self.issued()
        self.post(self.entry("refund", {"tickets": ["157-1111111111"], "amount": 40000},
                             booking_id=booking_id, reference="RF-1"))
        swap = self.entry("reissue", {"tickets": [{"old": "157-1111111111", "new": "157-3333333333", "total": 1}],
                                      "amount": 0}, booking_id=booking_id, reference="RI-1")
        self.assertRefused("wrong_ticket", self.post, swap)

    def test_an_offline_reissue_swaps_the_ticket_and_charges_the_difference(self):
        booking_id = self.issued()
        result = self.post(self.entry("reissue", {"tickets": [{"old": "157-1111111111", "new": "157-2222222222",
                                                               "total": 43000}], "amount": 3000},
                                      booking_id=booking_id, reference="RI-1"))

        self.assertEqual(result["status"], "charged")
        self.assertWallet(self.agency_id, DEPOSIT - NET - 3000)
        self.assertEqual(self.ticket("1571111111111")["status"], "EXCHANGED")
        new = self.ticket("1572222222222")
        self.assertEqual((new["status"], new["original_ticket_id"]), ("ISSUED", self.ticket("1571111111111")["id"]))

    # ── Ticket numbers ───────────────────────────────────────────────────
    def test_a_dash_does_not_make_another_ticket(self):
        self.issued()
        for typed in ("1571111111111", "157-1111111111", "157 1111 111111", "157\u20131111111111"):
            entry_id = self.entry("issue", {"tickets": [{**TICKET, "ticket_number": typed}], **EARNINGS}, pnr="OFF124")
            self.assertRefused("ticket_exists", self.post, entry_id)
        self.assertWallet(self.agency_id, DEPOSIT - NET)

    def test_an_online_refund_finds_a_ticket_typed_with_a_dash(self):
        booking.refund_tickets(self.issued(), ["1571111111111"], 40000, "BDT", self.ctx, reference="RF-1")
        self.assertWallet(self.agency_id, DEPOSIT - NET + 38000)

    def test_a_ticket_typed_twice_is_refused(self):
        twice = [TICKET, {**TICKET, "ticket_number": "1571111111111"}]
        self.assertRefused("ticket_twice", self.post, self.entry("issue", {"tickets": twice, **EARNINGS}, pnr="OFF123"))
        self.assertEqual(self.count("at_bookings"), 0)

    def test_anything_but_13_digits_is_refused(self):
        for typed in ("157-111111111", "157-1111111111-12", "15711111111114", "QR1-1111111111", None):
            entry_id = self.entry("issue", {"tickets": [{**TICKET, "ticket_number": typed}], **EARNINGS}, pnr="OFF123")
            self.assertRefused("bad_ticket_number", self.post, entry_id)
        self.assertEqual(self.count("at_bookings"), 0)
