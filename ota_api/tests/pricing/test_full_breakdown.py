"""
Everyone sees the same net fare and the agency's breakdown (with how AIT was worked out); only our
own staff with the full-breakdown permission also get `earnings` (supplier commission, rules, profit).
"""
import unittest

from app.helpers.flight import access
from app.helpers.pricing import service
from tests.pricing.test_service import PACKET, pax, sabre_flight
from app.helpers.pricing.evaluator import PricingEvaluator


class FakeDirectory:
    def __init__(self, agencies, permissions):
        self.agencies, self.permissions = agencies, permissions

    def agency(self, agency_id):
        return self.agencies.get(agency_id)

    def sub_agency_ids(self, agency_id):
        return []

    def has_permission(self, user_id, permission):
        return permission in self.permissions.get(user_id, set())


DIRECTORY = FakeDirectory(
    agencies={1: {"id": 1, "is_house": 1, "status": "Active", "parent_agency_id": None},
              2: {"id": 2, "is_house": 0, "status": "Active", "parent_agency_id": None}},
    permissions={10: {access.FULL_PRICING_PERMISSION}, 11: set(), 20: {access.FULL_PRICING_PERMISSION}},
)


def caller(user_id, agency_id):
    return access._agency_caller({"id": user_id, "agency_id": agency_id}, None, DIRECTORY)


class FullBreakdownTest(unittest.TestCase):
    def setUp(self):
        evaluator = PricingEvaluator(PACKET, today="2026-12-12")
        self.result = service.price_flight(sabre_flight(), pax(), "round_trip", 7, evaluator)

    def test_staff_with_the_permission_see_our_earnings(self):
        self.assertTrue(caller(10, 1).sees_full_pricing)

    def test_staff_without_it_do_not(self):
        self.assertFalse(caller(11, 1).sees_full_pricing)

    def test_an_agency_user_never_does_even_with_the_permission(self):
        self.assertFalse(caller(20, 2).sees_full_pricing)

    def test_the_net_fare_is_the_same_for_everyone(self):
        full = service.agent_view(self.result, 5, full=True)
        agency = service.agent_view(self.result, 5)

        self.assertEqual(full["net_fare"], agency["net_fare"])
        self.assertNotIn("earnings", agency)
        self.assertEqual(full["earnings"]["supplier_commission"], self.result["data"]["supplier_commission"])
        self.assertEqual(full["earnings"]["supplier_commission_parts"]["base"], full["earnings"]["supplier_commission"])
        self.assertEqual(full["earnings"]["ota_profit"], self.result["data"]["ota_profit"])

    def test_everyone_sees_how_ait_was_worked_out(self):
        detail = service.agent_view(self.result, 5)["ait_detail"]

        self.assertEqual(round(detail["base"] * detail["rate"] / 100, 2), detail["amount"])


if __name__ == "__main__":
    unittest.main()
