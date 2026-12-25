"""An adult (40,000) and an infant (4,000) on one booking: each ticket is charged, voided and refunded with its own price."""

import json

from app.helpers.finance import booking
from app.helpers.finance.money import split

from tests.finance.finance_db import FinanceTestCase, money

GROSS = 44000
EARNINGS = {"total_gross": "44000", "supplier_commission": "3080", "agent_commission": "2200", "agent_markup": "600", "total_ait": "132"}
ADULT, INFANT = 38620, 3912      # 40,000 − 2,000 + 500 + 120 and 4,000 − 200 + 100 + 12
NET = ADULT + INFANT
FARES = {"adult": {"base": "35000", "tax": "5000"}, "infant": {"base": "3500", "tax": "500"}}
BREAKDOWN = {
    "passengers": [{"type": "adult", "commission": {"base": 2000}, "markup": 500},
                   {"type": "infant", "commission": {"base": 150, "tax": 50}, "markup": 100}],
    "earnings": {"supplier_commission_per_pax": {"adult": {"base": 2800}, "infant": {"base": 280}}},
}


class AdultAndInfantTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=100000)
        self.supplier_account("bsp")

    def family(self, fares=FARES, breakdown=BREAKDOWN, ticket_totals=(0, 0)):
        self.booking_id = self.booking(self.agency_id, tickets=2, fare=GROSS)
        self.adult, self.infant = self.tickets(self.booking_id)
        people = self.query("SELECT id FROM at_booking_passengers WHERE booking_id = :b ORDER BY id", b=self.booking_id)
        for person, code, number, total in zip(people, ("ADT", "INF"), (self.adult, self.infant), ticket_totals):
            self.execute("UPDATE at_booking_passengers SET passenger_type = :c WHERE id = :id", c=code, id=person["id"])
            self.execute("UPDATE at_flight_tickets SET total_amount = :t WHERE ticket_number = :n", t=total, n=number)
        self.execute("UPDATE at_pricing_snapshots SET metadata = :m WHERE booking_id = :b", b=self.booking_id,
                     m=json.dumps({"pricing": {"charged": "net", "amounts_bdt": EARNINGS, "breakdown": breakdown,
                                               "policies": {"refund_commission_mode": "proportional"}}}))
        if fares:
            self.insert("at_pricing_snapshots", booking_id=self.booking_id, snapshot_type="ticketing",
                        metadata=json.dumps({"passenger_fares": fares}))
        booking.prepare_issue(self.booking_id, self.agency_id, NET, "BDT", self.ctx)

    def settle(self):
        return booking.settle_issue(self.booking_id, self.agency_id, NET, "BDT", self.ctx)

    def set_status(self, number, status):
        self.execute("UPDATE at_flight_tickets SET status = :s WHERE ticket_number = :n", s=status, n=number)

    def void(self, number):
        booking.reverse_tickets(self.booking_id, [number], False, self.ctx)

    def test_voiding_the_infant_returns_the_infants_price(self):
        self.family()
        self.settle()
        self.assertWallet(self.agency_id, 100000 - NET)
        self.void(self.infant)
        self.assertWallet(self.agency_id, 100000 - ADULT)

    def test_voiding_both_leaves_nothing(self):
        self.family()
        before = self.accounts()
        self.settle()
        self.void(self.infant)
        self.void(self.adult)
        self.assertWallet(self.agency_id, 100000)
        self.assertEqual(self.accounts(), before)

    def test_a_full_refund_of_the_adult_returns_the_adults_fare(self):
        self.family()
        self.settle()
        booking.refund_tickets(self.booking_id, [self.adult], 40000, "BDT", self.ctx)
        # The adult's commission goes back; markup and AIT are kept
        self.assertWallet(self.agency_id, 100000 - NET + 38000)

    def test_an_adults_refund_gives_back_the_adults_commission_when_the_infant_had_none(self):
        no_infant = {"passengers": [BREAKDOWN["passengers"][0], {"type": "infant", "commission": {}, "markup": 100}],
                     "earnings": {}}
        for fares, totals in ((FARES, (0, 0)), (None, (40000, 4000))):      # online and offline
            self.family(breakdown=no_infant, fares=fares, ticket_totals=totals)
            self.settle()
            refund = booking.refund_tickets(self.booking_id, [self.adult], 20000, "BDT", self.ctx)["tiers"][0]
            self.assertEqual(money(refund["commission_recalled"]), 1100)      # half of the 2,200

    def test_only_the_adult_got_a_ticket(self):
        self.family()
        self.set_status(self.infant, "PENDING")
        self.settle()
        booking.hold_missing_tickets(self.booking_id, self.agency_id, NET, "BDT", self.ctx)
        self.assertWallet(self.agency_id, 100000 - ADULT, on_hold=INFANT)

        self.set_status(self.infant, "ISSUED")
        self.settle()
        self.assertWallet(self.agency_id, 100000 - NET)

    def test_commission_without_a_breakdown_follows_the_fare(self):
        self.family(breakdown=None)
        self.settle()
        self.void(self.infant)
        kept = 100000 - NET + (4000 - 200 + 600 / 11 + 12)
        self.assertAlmostEqual(float(self.wallet(self.agency_id)["balance"]), kept, places=2)

    def test_unknown_fares_are_shared_equally(self):
        self.family(fares=None, breakdown=None)
        self.settle()
        self.void(self.infant)
        self.assertWallet(self.agency_id, 100000 - NET / 2)

    def test_an_infant_entered_at_zero_is_free(self):
        self.family(fares=None, breakdown=None, ticket_totals=(44000, 0))
        self.settle()
        self.assertWallet(self.agency_id, 100000 - NET)
        self.assertEqual(self.settle()["status"], "nothing_to_charge")      # nothing is charged twice
        self.void(self.adult)
        self.assertWallet(self.agency_id, 100000)

    def test_rounding_never_lands_on_a_free_infant(self):
        self.assertEqual([str(part) for part in split(80000, [1, 1, 1, 0])],
                         ["26666.6667", "26666.6667", "26666.6666", "0.0000"])

    def test_offline_tickets_keep_the_totals_staff_entered(self):
        self.family(fares=None, ticket_totals=(40000, 4000))
        self.settle()
        self.void(self.infant)
        self.assertWallet(self.agency_id, 100000 - ADULT)
