"""Grouping policies by airline must never change the decision: compare with reading every policy."""

import random
import unittest

from app.helpers.flight_policy.evaluator import decide, load_policies
from app.helpers.flight_policy.trip import Trip

AIRLINES = ["EK", "QR", "BG", "SV", "TK"]
AIRPORTS = {"DAC": "BD", "DXB": "AE", "JED": "SA", "LHR": "GB", "IST": "TR"}


def random_policy(n: int, rng: random.Random) -> dict:
    conditions = []
    kind = rng.choice(["airline", "operating_airline", "plating_carrier", "any_airline", "not", "none"])
    if kind == "not":
        conditions.append({"type": "airline", "operator": "is_not_in", "value": rng.sample(AIRLINES, 2)})
    elif kind != "none":
        conditions.append({"type": kind, "operator": "is_in", "value": rng.sample(AIRLINES, rng.randint(1, 2))})
    conditions.append({"type": "destination_airport", "operator": "is_in", "value": [rng.choice(list(AIRPORTS))]})
    return {"id": n, "name": f"policy {n}", "priority": rng.randint(1, 5), "is_active": True,
            "firewall_action": rng.choice(["block", "open", "never", "substitute"]), "substitute_airlines": ["BG"],
            "logical_operator": rng.choice(["AND", "AND", "OR"]), "conditions": conditions, "journey_types": []}


class PolicyBookTest(unittest.TestCase):
    def test_same_decision_as_reading_every_policy(self):
        rng = random.Random(11)
        book = load_policies([random_policy(n, rng) for n in range(1, 300)])
        for _ in range(500):
            origin, destination = rng.sample(list(AIRPORTS), 2)
            airline = rng.choice(AIRLINES)
            trip = Trip({"segments": [{"marketing_carrier": airline, "operating_carrier": rng.choice(AIRLINES),
                                       "origin_airport": origin, "destination_airport": destination}],
                         "plating_carrier": rng.choice(AIRLINES)}, AIRPORTS.get)
            grouped = decide(book, trip, 1, None, today="2026-12-21")
            everything = decide(list(book), trip, 1, None, today="2026-12-21")
            self.assertEqual(everything.policy_id, grouped.policy_id)


if __name__ == "__main__":
    unittest.main()
