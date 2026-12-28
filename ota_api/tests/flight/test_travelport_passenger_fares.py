"""Travelport's price per passenger type, from a real search answer (2 adults, 2 children, 1 infant)."""
import unittest

from app.helpers.pricing.evaluator import PricingEvaluator
from app.helpers.pricing.flight_fare import fare_from_flight
from app.utils.flight.travelport import _tp_passenger_rows


def part(kind, count, base, total, taxes):
    return {"requestedPassengerType": kind, "quantity": count,
            "Amount": {"CurrencyCode": {"value": "BDT"}, "Base": base, "Total": total,
                       "Taxes": {"Tax": [{"taxCode": code, "value": amount} for code, amount in taxes.items()]}}}


PRICE = {"TotalPrice": 215295, "PriceBreakdown": [part("ADT", 2, 39286, 56522, {"BD": 500, "UT": 4000, "E5": 446, "SG": 4486}), part("CHD", 2, 29526, 44762, {"BD": 500, "UT": 2000, "E5": 446}), part("INF", 1, 9884, 12727, {"E5": 371, "P7": 1236})]}


class TravelportPassengerFaresTest(unittest.TestCase):
    def test_each_passenger_type_has_its_own_fare(self):
        fare = fare_from_flight({"fareBreakdown": _tp_passenger_rows(PRICE), "currency": "BDT"}, {"adult": 2, "child": 2, "infant": 1})

        people = {kind: tuple(fare[kind][key] for key in ("count", "base_fare", "tax_fare")) for kind in ("adult", "child", "infant")}
        self.assertEqual(people, {"adult": (2, 39286, 17236), "child": (2, 29526, 15236), "infant": (1, 9884, 2843)})

    def test_ait_leaves_the_excluded_taxes_out(self):
        fare = fare_from_flight({"fareBreakdown": _tp_passenger_rows(PRICE), "currency": "BDT"}, {})
        packet = {"ait": {"rate": 0.3, "method": "bsp_bd", "excluded_taxes": ["BD", "UT", "E5"]}, "currencies": {"BDT": 1}}
        pax = {kind: {"count": fare[kind]["count"], "gross_fare": fare[kind]["base_fare"] + fare[kind]["tax_fare"]}
               for kind in ("adult", "child", "infant")}

        base = 215295 - 2 * 4946 - 2 * 2946 - 371
        self.assertEqual(PricingEvaluator(packet)._ait_detail(pax, fare, 0)["base"], base)

    def test_tax_codes_above_the_tax_are_not_used(self):
        rows = [{"type": "ADT", "count": 1, "base": 1000, "tax": 100, "taxes": {"UT": 5000}}]
        self.assertNotIn("taxes", fare_from_flight({"fareBreakdown": rows}, {})["adult"])

    def test_rows_that_do_not_add_up_are_not_used(self):
        self.assertEqual(_tp_passenger_rows({**PRICE, "TotalPrice": 200000}), [])
        self.assertEqual(_tp_passenger_rows({"TotalPrice": 200000}), [])


if __name__ == "__main__":
    unittest.main()
