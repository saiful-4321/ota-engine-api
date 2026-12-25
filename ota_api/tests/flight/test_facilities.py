"""Meals, wifi and so on shown on the boarding pass: only what the supplier states."""
import unittest

from app.utils.flight.sabre import _meal_facility
from app.utils.flight.travelport import _tp_facilities, _tp_offer_details


def attribute(name, inclusion):
    return {"@type": "BrandAttribute", "classification": name, "inclusion": inclusion}


class TravelportFacilitiesTest(unittest.TestCase):
    def test_brand_features_become_facilities(self):
        brand = {
            "BrandAttribute": [attribute("Meals", "Included"), attribute("WiFi", "Chargeable"),
                               attribute("SeatAssignment", "Not Offered"), attribute("Refund", "Included")],
            "AdditionalBrandAttribute": [{"Classification": "Lounge Access", "Inclusion": "Chargeable"}],
        }
        found = {f["kind"]: f["status"] for f in _tp_facilities(brand)}
        self.assertEqual({"meal": "included", "wifi": "paid", "seat": "no", "lounge": "paid"}, found)

    def test_nothing_is_invented(self):
        self.assertEqual([], _tp_facilities({}))
        self.assertEqual([], _tp_facilities({"BrandAttribute": [attribute("Meals", None)]}))

    def refundable(self, inclusion):
        brand = {"BrandAttribute": [attribute("Refund", inclusion)]}
        return _tp_offer_details({"Brand": {"BrandRef": "b0"}}, {}, {"b0": brand}, {})["refundable"]

    def test_refund_not_offered_is_not_refundable(self):
        self.assertIs(False, self.refundable("Not Offered"))
        self.assertIs(False, self.refundable("NotOffered"))
        self.assertIs(True, self.refundable("Chargeable"))
        self.assertIsNone(self.refundable(None))


class SabreMealTest(unittest.TestCase):
    def test_meal_codes(self):
        self.assertEqual([{"kind": "meal", "status": "included", "label": "Snack"}], _meal_facility("S"))
        self.assertEqual("paid", _meal_facility("G")[0]["status"])
        self.assertEqual("no", _meal_facility("N")[0]["status"])

    def test_no_code_says_nothing(self):
        self.assertEqual([], _meal_facility(None))
        self.assertEqual([], _meal_facility("?"))


if __name__ == "__main__":
    unittest.main()
