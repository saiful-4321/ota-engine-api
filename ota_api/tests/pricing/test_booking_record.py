"""
What a priced booking writes to its pricing snapshot: commission, markup and AIT components in BDT.
"""
import unittest
from decimal import Decimal

from app.helpers.flight import logger
from app.helpers.pricing import service

PRICED = {
    "currency": "USD",
    "amounts": {"total_gross": 1000.0, "supplier_commission": 70.0, "supplier_net": 930.0, "agent_commission": 50.0,
                "agent_markup": 5.0, "total_ait": 0.0, "vendor_charge": 2.0, "net_fare": 957.0, "ota_profit": 25.0},
}


class BookingRecordTest(unittest.TestCase):
    def setUp(self):
        self.record = service.booking_record(PRICED, service.CHARGED_NET, Decimal("120"))

    def test_components_are_in_bdt_and_skip_zero_amounts(self):
        components = logger._pricing_components(1, self.record, supplier_id=3)

        found = {(c.component_type, c.scope, c.direction): c for c in components}
        self.assertEqual(set(found), {("commission", "internal", "credit"), ("commission", "customer", "credit"),
                                      ("markup", "customer", "debit"), ("fee", "supplier", "debit")})   # AIT 0: none
        supplier = found[("commission", "internal", "credit")]
        self.assertEqual((supplier.amount, supplier.original_amount, supplier.supplier_id),
                         (Decimal("8400.00"), Decimal("70.0"), 3))
        self.assertIsNone(found[("commission", "customer", "credit")].supplier_id)
        self.assertEqual(found[("fee", "supplier", "debit")].amount, Decimal("240.00"))   # vendor charge 2 USD

    def test_earnings_of_an_unpriced_booking_are_zero(self):
        self.assertEqual(logger._booking_earnings(None)["net_fare"], Decimal("0"))
        self.assertEqual(logger._booking_earnings(self.record)["ota_profit"], Decimal("3000.00"))


if __name__ == "__main__":
    unittest.main()
