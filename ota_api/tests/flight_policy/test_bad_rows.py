"""One saved policy that can't be read is left out and logged; it never stops every other policy."""

import unittest
from unittest import mock

from app.helpers.flight_policy import evaluator
from app.helpers.flight_policy.evaluator import decide, load_policies
from app.helpers.flight_policy.trip import Trip

COUNTRIES = {"DAC": "BD", "TLV": "IL"}


def block_israel(policy_id, **broken):
    return {"id": policy_id, "name": "Israel", "priority": 100, "is_active": True, "firewall_action": "never",
            "conditions": [{"type": "destination_country", "operator": "is_in", "value": ["IL"]}], **broken}


class BadRowTest(unittest.TestCase):
    def test_a_bad_row_is_left_out_and_logged(self):
        rows = [block_israel(1, priority="high"), block_israel(2, agency_ids=["abc"]), block_israel(3)]
        with mock.patch.object(evaluator, "write_log") as log:
            policies = load_policies(rows)

        self.assertEqual([3], [p.id for p in policies])
        self.assertEqual(2, log.call_count)
        trip = Trip({"segments": [{"origin_airport": "DAC", "destination_airport": "TLV"}]}, COUNTRIES.get)
        self.assertFalse(decide(policies, trip, None, None).allowed)


if __name__ == "__main__":
    unittest.main()
