"""
Parity with the back office: the Python pricing must give the PHP engine's numbers.

The fixtures come from the back office test PricingParityFixturesTest: each one holds a config
packet, fares to price, and what the PHP engine returned. To refresh them after a pricing change:

    (back office)  php artisan test tests/Modules/Pricing/PricingParityFixturesTest.php
                   cp tests/fixtures/pricing-parity/*.json ../ota-engine-api/ota_api/tests/fixtures/pricing-parity/
    (engine)       cd ota_api && python3 -m unittest discover -s tests -t .
"""
import json
import unittest
from pathlib import Path

from app.helpers.pricing.evaluator import PricingEvaluator

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "pricing-parity"


def differences(expected, actual, path="data"):
    """Every place where actual differs from expected, as 'path: expected != actual'."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        found = []
        for key in sorted(set(expected) | set(actual)):
            if key not in actual:
                found.append(f"{path}.{key}: missing in Python")
            elif key not in expected:
                found.append(f"{path}.{key}: only in Python")
            else:
                found.extend(differences(expected[key], actual[key], f"{path}.{key}"))
        return found
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return [f"{path}: {len(expected)} items != {len(actual)} items"]
        found = []
        for i, (e, a) in enumerate(zip(expected, actual)):
            found.extend(differences(e, a, f"{path}[{i}]"))
        return found
    both_numbers = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (expected, actual))
    if both_numbers:
        return [] if float(expected) == float(actual) else [f"{path}: {expected!r} != {actual!r}"]
    return [] if expected == actual else [f"{path}: {expected!r} != {actual!r}"]


class PricingParityTest(unittest.TestCase):
    def test_fixtures_exist(self):
        self.assertTrue(list(FIXTURES.glob("*.json")), f"no parity fixtures in {FIXTURES}")

    def test_same_result_as_the_back_office(self):
        for path in sorted(FIXTURES.glob("*.json")):
            fixture = json.loads(path.read_text())
            evaluator = PricingEvaluator(fixture["packet"], today=fixture["today"])
            for case in fixture["cases"]:
                with self.subTest(world=fixture["world"], case=case["name"]):
                    result = evaluator.evaluate(case["fare"], case["search"])
                    result.get("data", {}).pop("matched_rules", None)
                    result.get("data", {}).pop("ait_detail", None)   # the engine's own addition, for display
                    diff = differences(case["expected"], result)
                    self.assertFalse(diff, "\n".join(diff[:15]))


if __name__ == "__main__":
    unittest.main()
