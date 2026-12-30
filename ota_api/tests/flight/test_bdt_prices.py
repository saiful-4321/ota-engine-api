"""Every price an agency sees is in BDT, at the rate and rounding of its wallet hold."""

import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from app.helpers.finance import booking as money
from app.helpers.finance.store import local_now
from app.helpers.finance.wallets import WalletError
from app.helpers.flight import bdt, operations
from app.utils.flight.errors import PriceChangedError
from tests.finance.finance_db import FinanceTestCase


def priced(net, gross=None, **parts):
    return {"bookable": True, "net_fare": net, "gross": gross or net, "taxes": 0, **parts}


class BdtPricesTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.insert("currencies", code="BDT", exchange_rate="1")
        self.insert("currencies", code="INR", exchange_rate="0.699301")
        self.insert("currencies", code="EUR", exchange_rate="0.0075", status="Inactive")
        self.main = self.agency("Main", deposit=1000000)
        self.sub = self.agency("Sub", deposit=1000000, parent=self.main)

    def rule(self, **values):
        self.insert("sub_agency_pricing_rules", parent_agency_id=self.main, sub_agency_id=self.sub, is_active=1,
                    **{"adjustment": "markup", "amount_type": "percentage", "value": 5, "flat_basis": "per_booking", **values})

    def held(self, agency, net, currency="INR", passengers=1):
        money.reserve(agency, net, currency, passengers, local_now(), self.ctx)
        return Decimal(str(self.wallet(agency)["balance_on_hold"]))

    def test_an_inr_fare_at_1_40(self):
        self.execute("UPDATE currencies SET exchange_rate = 1 / 1.4 WHERE code = 'INR'")
        price = bdt.price_of("INR", 100, priced(100), self.main, 1)
        self.assertEqual((price["net_fare"], price["currency"]), (140.0, "BDT"))

    def test_the_wallet_holds_the_total_that_was_shown(self):
        for net in (27013.37, 33333.33, 98765.43):
            before = Decimal(str(self.wallet(self.main)["balance_on_hold"]))
            shown = bdt.price_of("INR", net, priced(net), self.main, 1)["net_fare"]
            held = self.held(self.main, net) - before
            self.assertLessEqual(abs(held - Decimal(str(shown))), Decimal("0.01"))

    def test_the_lines_add_up_to_the_total(self):
        price = bdt.price_of("INR", 0, priced(24513.37, 25000.11, taxes=7777.77, agent_commission=1111.11, markup=333.33,
                                              ait=77.77, vendor_charge=213.27), self.main, 1)
        lines = (price["base"] + price["taxes"] - price["commission"] + price["markup"] + price["ait"] + price["vendor_charge"])
        self.assertEqual(round(lines, 2), price["net_fare"])
        self.assertEqual(price["net_fare"], float(bdt.to_wallet(24513.37, bdt.bdt_rates(["INR"])["INR"])))

    def test_a_bdt_fare_keeps_every_amount(self):
        price = bdt.price_of("BDT", 6200, priced(5968.6, 6200, taxes=1200, agent_commission=250, ait=18.6), self.main, 1)
        self.assertEqual((price["base"], price["gross"], price["net_fare"]), (5000.0, 6200.0, 5968.6))

    def test_without_an_active_rate_it_cannot_be_booked(self):
        for currency in ("EUR", "XYZ"):
            price = bdt.price_of(currency, 100, priced(100), self.main, 1)
            self.assertEqual((price["bookable"], price["message"]), (False, bdt.NO_BDT_PRICE))
            self.assertNotIn("net_fare", price)
            with self.assertRaises(WalletError):
                bdt.assert_has_rate(currency)

    def test_an_agency_is_not_told_about_our_margin(self):
        secret = {"bookable": False, "message": "it would be sold below cost"}
        self.assertEqual(bdt.price_of("BDT", 100, secret, self.main, 1)["message"], bdt.NOT_PRICED)

    def test_a_fare_that_was_not_priced_is_not_sold_at_the_airline_fare(self):
        self.assertFalse(bdt.price_of("BDT", 100, None, self.main, 1)["bookable"])
        with mock.patch.object(bdt, "pricing_mode", return_value="off"):
            self.assertEqual(bdt.price_of("BDT", 100, None, self.main, 1)["net_fare"], 100.0)

    def test_a_sub_agent_sees_what_its_own_wallet_holds_and_nothing_of_its_main_agency(self):
        self.rule()
        price = bdt.price_of("INR", 0, priced(20000, 21000, taxes=5000, agent_commission=1000), self.sub, 2)
        self.assertLessEqual(abs(self.held(self.sub, 20000, passengers=2) - Decimal(str(price["net_fare"]))), Decimal("0.01"))
        self.assertEqual((price["commission"], price["markup"], price["ait"]), (0.0, 0.0, 0.0))
        self.assertAlmostEqual(price["base"] + price["taxes"] + price["adjustment"], price["net_fare"], 2)

    def test_a_flat_rule_is_an_amount_in_bdt_whatever_the_fare_is_in(self):
        self.rule(amount_type="flat", value=500, flat_basis="per_passenger")
        main = bdt.price_of("INR", 0, priced(20000), self.main, 2)["net_fare"]
        sub = bdt.price_of("INR", 0, priced(20000), self.sub, 2)["net_fare"]
        self.assertAlmostEqual(sub - main, 1000, delta=0.01)
        self.assertLessEqual(abs(self.held(self.sub, 20000, passengers=2) - Decimal(str(sub))), Decimal("0.01"))

    def test_search_adds_the_price_and_the_charges_beside_the_airline_s_own(self):
        flight = {"currency": "INR", "numericPrice": 100, "agent_pricing": priced(100), "penalties": [
            {"amount": 3000, "currency": "INR"}, {"amount": 50, "currency": "XYZ"}, {"amount": None, "currency": None}]}
        bdt.add_to_flights([flight], self.main, 1)
        self.assertEqual((flight["numericPrice"], flight["currency"], flight["bdt"]["net_fare"]), (100, "INR", 143.0))
        self.assertEqual([p.get("amount_bdt") for p in flight["penalties"]], [4290.0, None, None])

    def test_booking_stops_when_the_wallet_would_hold_more_than_was_agreed(self):
        request = SimpleNamespace(price_info={"total": 100, "currency": "INR"}, passengers=[1], agreed_price_bdt=142.99)
        booked = {"amounts": {"net_fare": 100}, "currency": "INR", "breakdown": priced(100)}
        with mock.patch.object(operations, "price_booking", return_value=booked), \
                mock.patch.object(operations, "_supplier_id", return_value=1):
            with self.assertRaises(PriceChangedError) as stopped:
                operations._booking_hold(None, request, self.main, live=True)
            self.assertIn("BDT 143.00", str(stopped.exception))
            request.agreed_price_bdt = 143.0
            self.assertEqual(operations._booking_hold(None, request, self.main, live=True), (100, "INR"))

    def test_booking_refuses_a_currency_without_a_rate(self):
        request = SimpleNamespace(price_info={"total": 100, "currency": "XYZ"}, passengers=[1], agreed_price_bdt=None)
        with self.assertRaises(WalletError):
            operations._booking_hold(None, request, self.main, live=True)


if __name__ == "__main__":
    unittest.main()
