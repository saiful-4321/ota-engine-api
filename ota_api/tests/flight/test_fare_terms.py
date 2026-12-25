"""Bags and charges of a fare. The bags are those of one adult, never added up over the passengers."""
import unittest

from app.utils.flight.fare_rules import travelport_penalties
from app.utils.flight.sabre import _bfm_penalties
from app.utils.flight.travelport import _tp_bags


def allowance(passenger_type, item):
    return {"passengerTypeCodes": [passenger_type], "baggageType": "FirstCheckedBag", "SegmentSequenceList": [1], "BaggageItem": [item]}


class BagsTest(unittest.TestCase):
    ONE_PIECE = {"quantity": 1, "includedInOfferPrice": "Yes"}

    def bags(self, **items):
        return _tp_bags({"BaggageAllowance": [allowance(kind, item) for kind, item in items.items()]})

    def test_one_piece_each_stays_one_piece(self):
        alone = self.bags(ADT=self.ONE_PIECE)["checked"]
        family = self.bags(ADT=self.ONE_PIECE, CHD=self.ONE_PIECE, INF=self.ONE_PIECE)
        self.assertTrue(alone[1].startswith("1PC"))
        self.assertEqual((alone, {}), (family["checked"], family["other_bags"]))

    def test_another_bag_for_the_infant_is_told_apart(self):
        found = self.bags(ADT={**self.ONE_PIECE, "quantity": 2}, INF=self.ONE_PIECE)
        self.assertTrue(found["checked"][1].startswith("2PC"))
        self.assertTrue(found["other_bags"][1]["INF"].startswith("1PC"))


class ChargesTest(unittest.TestCase):
    def test_travelport_amount_percent_and_not_allowed(self):
        rules = [{"Penalties": [{
            "Change": [{"@type": "ChangePermitted", "penaltyTypes": ["BeforeDeparture"], "Penalty": [{"Amount": {"value": 12354, "code": "BDT"}}]}],
            "Cancel": [{"@type": "CancelPermitted", "penaltyTypes": ["Anytime"], "Penalty": [{"Percent": 100}]},
                       {"@type": "CancelNotPermitted", "penaltyTypes": ["NoShow"]}],
        }]}]
        self.assertEqual([("change", True, 12354.0, None), ("refund", True, None, 100.0), ("refund", False, None, None)],
                         [(p["action"], p["allowed"], p["amount"], p["percent"]) for p in travelport_penalties(rules)])

    def test_a_zero_without_currency_is_not_called_free(self):
        def amount(filed):
            rules = [{"Penalties": [{"Cancel": [{"@type": "CancelPermitted", "Penalty": [{"Amount": filed}]}]}]}]
            return travelport_penalties(rules)[0]["amount"]
        self.assertIsNone(amount({"value": 0}))
        self.assertEqual(0.0, amount({"value": 0, "code": "BDT"}))

    def test_sabre_uses_the_same_shape(self):
        info = {"penaltiesInfo": {"penalties": [
            {"type": "Exchange", "applicability": "Before", "changeable": True, "amount": 5000, "currency": "BDT"},
            {"type": "Refund", "applicability": "After", "refundable": False},
            {"type": "Refund", "applicability": "Before", "refundable": True, "conditionsApply": True}]}}
        self.assertEqual([("change", True, ["before_departure"], 5000), ("refund", False, ["after_departure"], None),
                          ("refund", None, ["before_departure"], None)],
                         [(p["action"], p["allowed"], p["applies"], p["amount"]) for p in _bfm_penalties(info)])


if __name__ == "__main__":
    unittest.main()
