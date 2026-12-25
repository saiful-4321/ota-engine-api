"""The same cases are run by the back office simulator, so the simulator and the real sale always agree."""

import json
import unittest
from pathlib import Path

from app.helpers.flight_policy.evaluator import decide, load_policies
from app.helpers.flight_policy.trip import Trip

FIXTURE = json.loads((Path(__file__).parent.parent / "fixtures/flight-policy/cases.json").read_text())


class FlightPolicyCasesTest(unittest.TestCase):
    def test_every_case(self):
        for case in FIXTURE["cases"]:
            with self.subTest(case["name"]):
                rows = FIXTURE["sheet"] if case["policies"] == "sheet" else case["policies"]
                trip = Trip(case["trip"], FIXTURE["airports"].get)
                decision = decide(load_policies(rows), trip, case.get("supplier_id"), case.get("agency_id"))

                self.assertEqual(case["expect"]["allowed"], decision.allowed)
                self.assertEqual(case["expect"]["policy"], decision.policy_name)
                summary = trip.summary()
                for key, expected in case["expect"].get("trip", {}).items():
                    self.assertEqual(expected, summary[key], key)


if __name__ == "__main__":
    unittest.main()
