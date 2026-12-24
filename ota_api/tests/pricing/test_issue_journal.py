"""
The issue journal of a booking charged its net fare (live pricing): the agency's charge is split into
supplier payable, our commission and markup, AIT payable and the agent commission given, and it balances.
"""
import json
import unittest
from decimal import Decimal

from app.helpers.finance import booking
from app.helpers.finance.passenger_shares import PassengerShares

TICKET = {"ticket_id": 11, "passenger_id": 21}

# Gross 120,000; supplier commission 7,000; agent commission 5,000; markup 500; AIT 360
EARNINGS = {"supplier_commission": Decimal("7000"), "agent_commission": Decimal("5000"),
            "agent_markup": Decimal("500"), "total_ait": Decimal("360")}
NET_FARE = Decimal("115860")   # 120,000 − 5,000 + 500 + 360


def credits_minus_debits(lines):
    return sum(line.credit for line in lines) - sum(line.debit for line in lines)


def by_account(lines):
    return {line.account: line.credit or -line.debit for line in lines}


class FakeStore:
    def __init__(self, metadata):
        self.metadata = metadata

    def row(self, sql, **params):
        return {"metadata": self.metadata}


class IssueJournalTest(unittest.TestCase):
    def test_net_charge_is_split_and_balances(self):
        lines = booking._platform_credits(None, 3, 7, NET_FARE, EARNINGS, TICKET)

        self.assertEqual(credits_minus_debits(lines), NET_FARE)   # matches the Dr 2100 wallet line
        self.assertEqual(by_account(lines), {
            "2200": Decimal("113000.0000"),   # gross − supplier commission
            "4100": Decimal("7000"),
            "5100": Decimal("-5000"),         # agent commission given (debit)
            "4200": Decimal("500"),
            "2400": Decimal("360"),
        })

    def test_vendor_charge_in_the_net_fare_goes_to_the_supplier(self):
        lines = booking._platform_credits(None, 3, 7, NET_FARE + Decimal("10"), EARNINGS, TICKET)

        self.assertEqual(credits_minus_debits(lines), NET_FARE + Decimal("10"))
        self.assertEqual(by_account(lines)["2200"], Decimal("113010.0000"))   # gross − commission + vendor charge

    def test_gross_charge_goes_to_the_supplier(self):
        lines = booking._platform_credits(None, 3, 7, Decimal("120000"), None, TICKET)

        self.assertEqual(by_account(lines), {"2200": Decimal("120000")})

    def test_earnings_split_over_tickets_add_up(self):
        parts = PassengerShares([60000, 40000, 20000], [0, 1, 2]).earnings(EARNINGS)

        for key, amount in EARNINGS.items():
            self.assertEqual(sum(part[key] for part in parts), amount)

    def test_only_a_net_charged_booking_has_earnings(self):
        def metadata(charged):
            return json.dumps({"pricing": {"charged": charged, "amounts_bdt": {"supplier_commission": "7000.00",
                                                                              "agent_commission": "5000.00",
                                                                              "agent_markup": "0", "total_ait": "360"}}})

        self.assertEqual(booking._booking_earnings(FakeStore(metadata("net")), 1)["supplier_commission"], Decimal("7000"))
        self.assertIsNone(booking._booking_earnings(FakeStore(metadata("gross")), 1))
        self.assertIsNone(booking._booking_earnings(FakeStore(None), 1))


if __name__ == "__main__":
    unittest.main()
