"""
Phase 5: agent commission on refund (taken back by the booking's refund_commission_mode) and on reissue
(paid on the extra fare when the agent rule allows it, at the rate locked on the booking).
"""
import unittest
from decimal import Decimal
from unittest import mock

from app.helpers.finance import booking
from app.helpers.finance.journal import AGENCY_DISCOUNTS, SUPPLIER_PAYABLES
from app.helpers.pricing.service import reissue_commission_rate


def pricing(mode="proportional", reissue_rate="0"):
    # Gross 120,000 with 5,000 agent commission: a 4.1667% commission rate on the gross
    return {"charged": "net", "policies": {"refund_commission_mode": mode},
            "amounts_bdt": {"total_gross": "120000", "agent_commission": "5000"},
            "reissue_commission_rate": reissue_rate}


def evaluated(commission_on_reissue, agent_commission=5000):
    return {"agent_commission": agent_commission,
            "matched_rules": [{"id": 1, "rule_type": "supplier", "commission_on_reissue": False},
                              {"id": 2, "rule_type": "agent", "commission_on_reissue": commission_on_reissue}],
            "pax_totals": {"adult": {"count": 2, "base_fare": 50000, "tax_fare": 10000},
                           "child": {"count": 0, "base_fare": 0, "tax_fare": 0}}}


class CommissionRecallTest(unittest.TestCase):
    def test_proportional_takes_back_the_commission_rate_on_the_refund(self):
        recall = booking._commission_recall(pricing(), Decimal("60000"), Decimal("5000"))
        self.assertEqual(recall, Decimal("2500"))      # 60,000 × 5,000 / 120,000

    def test_proportional_never_takes_more_than_was_given(self):
        recall = booking._commission_recall(pricing(), Decimal("120000"), Decimal("2500"))
        self.assertEqual(recall, Decimal("2500"))      # only these tickets' commission

    def test_full_takes_back_all_of_it(self):
        self.assertEqual(booking._commission_recall(pricing("full"), Decimal("60000"), Decimal("5000")), Decimal("5000"))

    def test_full_never_takes_more_than_the_refund(self):
        self.assertEqual(booking._commission_recall(pricing("full"), Decimal("1000"), Decimal("5000")), Decimal("1000"))

    def test_none_leaves_the_commission_with_the_agency(self):
        self.assertEqual(booking._commission_recall(pricing("none"), Decimal("60000"), Decimal("5000")), Decimal("0"))

    def test_a_gross_charged_booking_has_nothing_to_take_back(self):
        self.assertEqual(booking._commission_recall(None, Decimal("60000"), Decimal("5000")), Decimal("0"))

    def test_recall_lines_balance_and_reverse_the_commission(self):
        lines = booking._recall_lines(None, 3, 7, Decimal("2500"), {11: Decimal("3000"), 12: Decimal("2000")})

        self.assertEqual(sum(l.debit for l in lines), sum(l.credit for l in lines))
        self.assertEqual(sum(l.debit for l in lines if l.account == SUPPLIER_PAYABLES), Decimal("2500"))
        self.assertEqual([l.credit for l in lines if l.account == AGENCY_DISCOUNTS], [Decimal("1500"), Decimal("1000")])


class ReissueCommissionTest(unittest.TestCase):
    def test_rate_is_the_commission_per_unit_of_base_fare(self):
        self.assertEqual(reissue_commission_rate(evaluated(True)), Decimal("0.05"))   # 5,000 / (2 × 50,000)

    def test_no_rate_unless_the_agent_rule_allows_it(self):
        self.assertEqual(reissue_commission_rate(evaluated(False)), Decimal("0"))

    def test_no_commission_while_the_airline_pays_us_none_on_a_reissue(self):
        commission = booking._reissue_commission(pricing(reissue_rate="0.05"), Decimal("8000"), Decimal("12000"))
        self.assertEqual(commission, Decimal("0"))

    def test_commission_on_the_extra_fare_up_to_the_airline_s_rate(self):
        with mock.patch.object(booking, "SUPPLIER_REISSUE_COMMISSION_RATE", Decimal("0.05")):
            self.assertEqual(booking._reissue_commission(pricing(reissue_rate="0.05"), Decimal("8000"), Decimal("12000")),
                             Decimal("400"))
        with mock.patch.object(booking, "SUPPLIER_REISSUE_COMMISSION_RATE", Decimal("0.03")):
            self.assertEqual(booking._reissue_commission(pricing(reissue_rate="0.05"), Decimal("8000"), Decimal("12000")),
                             Decimal("240"))

    def test_commission_never_more_than_the_collection(self):
        with mock.patch.object(booking, "SUPPLIER_REISSUE_COMMISSION_RATE", Decimal("0.05")):
            commission = booking._reissue_commission(pricing(reissue_rate="0.05"), Decimal("8000"), Decimal("300"))
        self.assertEqual(commission, Decimal("300"))

    def test_no_commission_without_extra_fare_or_net_pricing(self):
        self.assertEqual(booking._reissue_commission(pricing(reissue_rate="0.05"), Decimal("0"), Decimal("500")), Decimal("0"))
        self.assertEqual(booking._reissue_commission(None, Decimal("8000"), Decimal("12000")), Decimal("0"))


if __name__ == "__main__":
    unittest.main()
