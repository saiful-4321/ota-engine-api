"""Grouping rules by airline must never change which rule a fare gets: compare with reading every rule."""

import random
import unittest

from app.helpers.pricing.evaluator import PricingEvaluator
from app.helpers.pricing.rule_book import carriers_of, only_airlines

AIRLINES = ["EK", "QR", "BG", "SV", "TK", "MH"]
ROUTES = [("DAC", "DXB", "BD", "AE"), ("DAC", "JED", "BD", "SA"), ("DXB", "LHR", "AE", "GB"), ("DAC", "CGP", "BD", "BD")]


def random_rule(n: int, rng: random.Random) -> dict:
    conditions = []
    kind = rng.choice(["is_in", "is_not_in", "none", "lower", "or"])
    if kind != "none":
        operator = "is_not_in" if kind == "is_not_in" else "is_in"
        values = rng.sample(AIRLINES, rng.randint(1, 2))
        conditions.append({"type": "airline", "operator": operator, "value": [v.lower() if kind == "lower" else v for v in values]})
    if rng.random() < 0.5:
        conditions.append({"type": "destination_country", "operator": "is_in", "value": [rng.choice(ROUTES)[3]]})
    if not conditions:
        conditions.append({"type": "rbd", "operator": "is_in", "value": ["Y", "M"]})
    rule_type = rng.choice(["supplier", "agent"])
    return {
        "id": n, "name": f"rule {n}", "rule_type": rule_type, "priority": rng.randint(1, 5), "supplier_id": None,
        "fmg_ids": [1] if rule_type == "agent" else [], "currency": "BDT",
        "carrier_match_mode": rng.choice(["plating", "all_segments", "any_segment"]),
        "logical_operator": "OR" if kind == "or" else "AND", "journey_types": [], "conditions": conditions,
        "payout_structure": {"base": {"type": "percentage", "adult": rng.randint(1, 7), "child": 1, "infant": 0}},
    }


def random_search(rng: random.Random) -> dict:
    origin, destination, from_country, to_country = rng.choice(ROUTES)
    airline = rng.choice(AIRLINES)
    return {"supplier_id": 1, "fmg_ids": [1], "plating_carrier": rng.choice([airline, rng.choice(AIRLINES), None]),
            "journey_type": "oneway",
            "segments_data": [{"marketing_carrier": airline, "rbd": "Y", "cabin_class": "Economy", "origin_airport": origin,
                               "destination_airport": destination, "origin_country": from_country, "destination_country": to_country}]}


FARE = {"adult": {"count": 1, "base_fare": 40000.0, "tax_fare": 8000.0}, "child": {"count": 0, "base_fare": 0, "tax_fare": 0},
        "infant": {"count": 0, "base_fare": 0, "tax_fare": 0}, "taxes": {"YQ": 3000}, "segments": 1}


class RuleBookTest(unittest.TestCase):
    def test_same_rule_as_reading_every_rule(self):
        rng = random.Random(7)
        packet = {"rules": [random_rule(n, rng) for n in range(1, 400)], "fmgs": {"1": {"name": "G", "default_markup_percent": 0}},
                  "suppliers": {}, "policies": {"margin_guard": "alert"}}
        evaluator = PricingEvaluator(packet, today="2026-12-21")
        for _ in range(300):
            search = random_search(rng)
            context = evaluator._match_context(search)
            carriers = carriers_of(search)
            for rules_of in (lambda c: evaluator._supplier_rules(1, c), lambda c: evaluator._agent_rules(1, [1], c)):
                everything = evaluator._first_match(rules_of(None), search, context)
                grouped = evaluator._first_match(rules_of(carriers), search, context)
                self.assertEqual(everything and everything["id"], grouped and grouped["id"], search)

    def test_only_airlines(self):
        self.assertEqual({"ek", "qr"}, only_airlines({"conditions": [{"type": "airline", "value": ["EK", "QR"]}]}))
        self.assertIsNone(only_airlines({"conditions": [{"type": "airline", "operator": "is_not_in", "value": ["EK"]}]}))
        self.assertIsNone(only_airlines({"logical_operator": "OR", "conditions": [{"type": "airline", "value": ["EK"]}]}))
        self.assertIsNone(only_airlines({"conditions": [{"type": "rbd", "value": ["Y"]}]}))


if __name__ == "__main__":
    unittest.main()
