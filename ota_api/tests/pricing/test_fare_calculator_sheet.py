"""
The business's FARE CALCULATOR sheet, priced by the engine. The sheet's formulas:

    COMMISSION = Base × Commission%          EXTRA COMM = (Base − Commission) × Extra%
    YR COMM    = YR/YQ tax × YR%             SEG CHRG   = Segments × 300
    AIT        = Gross × 0.3%
    COSTING    = Gross + AIT + Vendor Chg − (Commission + Extra + YR Comm + Seg Chrg)
    NET FARE   = Costing + Our Svc Chg;      PROFIT = Our Svc Chg

In the engine: commission, extra (`additional`), YR and segment are the supplier rule's payout; the
agent rule passes the same on; Our Svc Chg is the agent rule's markup; the vendor charge is the supplier's.
"""
import unittest

from app.helpers.pricing.evaluator import PricingEvaluator


def payout(commission, extra, yr, segment, markup=0.0):
    return {
        "base": {"type": "percentage", "adult": commission, "child": commission, "infant": 0},
        "additional": {"type": "percentage", "adult": extra, "child": extra, "infant": 0},
        "tax": [{"type": "percentage", "codes": ["YQ", "YR"], "adult": yr, "child": yr, "infant": 0}],
        "segment": {"type": "fixed", "adult": segment, "child": segment, "infant": 0},
        "markup": {"type": "fixed", "adult": markup, "child": markup, "infant": 0},
    }


def rule(rule_id, rule_type, structure):
    return {"id": rule_id, "uuid": f"r-{rule_id}", "name": f"{rule_type} sheet", "rule_type": rule_type, "priority": 10,
            "supplier_id": None, "fmg_ids": [], "currency": "BDT", "carrier_match_mode": "plating",
            "logical_operator": "AND", "journey_types": [], "conditions": [], "payout_structure": structure,
            "valid_from": None, "valid_to": None}


def sheet(gross, base, commission, extra, yr_tax, yr, segments, vendor_charge, service_charge):
    """The engine's result for one row of the sheet (one adult, BDT)."""
    supplier = payout(commission, extra, yr, 300)
    agent = payout(commission, extra, yr, 300, markup=service_charge)   # everything passed on, plus our charge
    packet = {
        "timezone": "Asia/Dhaka", "rules": [rule(1, "supplier", supplier), rule(2, "agent", agent)],
        "fmgs": {}, "agency_fmgs": {}, "sub_agency_rules": [],
        "suppliers": {"9": {"pos_country": "BD", "is_active": True, "vendor_charge": vendor_charge}},
        "ait": {"rate": 0.3, "method": "gross", "excluded_taxes": []},
        "policies": {"margin_guard": "block"}, "currencies": {"base": "BDT", "rates": {"BDT": 1.0}},
    }
    fare = {"adult": {"count": 1, "base_fare": base, "tax_fare": gross - base},
            "child": {"count": 0, "base_fare": 0, "tax_fare": 0}, "infant": {"count": 0, "base_fare": 0, "tax_fare": 0},
            "taxes": {"YQ": yr_tax}, "currency": "BDT", "segments": segments}
    search = {"supplier_id": 9, "journey_type": "oneway", "segments_data": []}
    return PricingEvaluator(packet, today="2026-12-13").evaluate(fare, search)["data"]


class FareCalculatorSheetTest(unittest.TestCase):
    def test_the_sheet_example(self):
        data = sheet(gross=100000, base=75000, commission=5, extra=0, yr_tax=2500, yr=0, segments=1,
                     vendor_charge=10, service_charge=0)

        self.assertEqual(data["supplier_commission"], 4050.0)   # 3,750 commission + 300 segment
        self.assertEqual(data["total_ait"], 300.0)
        self.assertEqual(data["vendor_charge"], 10.0)
        self.assertEqual(data["net_fare"], 96260.0)             # the sheet's NET FARE and COSTING
        self.assertEqual(data["ota_profit"], 0.0)               # the sheet's PROFIT

    def test_extra_yr_commission_and_our_service_charge(self):
        data = sheet(gross=100000, base=75000, commission=5, extra=1, yr_tax=2500, yr=2, segments=2,
                     vendor_charge=10, service_charge=500)

        # Sheet: COSTING = 100,000 + 300 + 10 − (3,750 + 712.50 + 50 + 600) = 95,197.50; NET = +500
        self.assertEqual(data["net_fare"], 95697.5)
        self.assertEqual(data["ota_profit"], 500.0)


if __name__ == "__main__":
    unittest.main()
