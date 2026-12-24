"""The fare of each passenger type at issue, from the live quote or as priced at booking."""

import unittest

from app.helpers.flight.passenger_fares import passenger_fares
from app.services.sabre_service import extract_booking_fares
from app.services.travelport_service import _passenger_fares

TYPES = [{"Code": "ADT", "Quantity": "2"}, {"Code": "C07", "Quantity": "1"}]
BOOKED = {"rate_to_bdt": 120, "inputs": {"fare": {"adult": {"count": 2, "base_fare": 300, "tax_fare": 50},
                                                  "child": {"count": 1, "base_fare": 200, "tax_fare": 50}}}}
LIVE = {"adult": {"count": 2, "base": 36000.0, "tax": 6000.0}, "child": {"count": 1, "base": 24000.0, "tax": 6000.0}}


def quote(amount=114000, fares=LIVE):
    return {"amount": amount, "currency": "BDT", "context": {"passenger_fares": fares}}


class PassengerFaresTest(unittest.TestCase):
    def fares(self, live, pricing=BOOKED, types=TYPES):
        found = passenger_fares(live, {"passenger_types": types, "pricing": pricing})
        return {pax_type: (float(fare["base"]), float(fare["tax"])) for pax_type, fare in found.items()}

    def test_the_live_fare_comes_first(self):
        self.assertEqual(self.fares(quote()), {"adult": (36000, 6000), "child": (24000, 6000)})

    def test_a_live_fare_that_does_not_add_up_or_misses_a_type_is_not_used(self):
        booked = {"adult": (36000, 6000), "child": (24000, 6000)}
        for live in (quote(amount=120000), quote(fares={"adult": LIVE["adult"]}), quote(fares={})):
            self.assertEqual(self.fares(live), booked)

    def test_a_booking_priced_as_one_block_gives_nothing(self):
        one_block = {"inputs": {"fare": {"adult": {"count": 1, "base_fare": 90000, "tax_fare": 0}}}}
        self.assertEqual(self.fares(quote(fares={}), pricing=one_block), {})
        self.assertEqual(self.fares(quote(fares={}), pricing=None), {})
        self.assertEqual(passenger_fares({"amount": 1, "currency": "BDT"}, None), {})


class SupplierFaresTest(unittest.TestCase):
    def test_sabre(self):
        def fare(record, code, travellers, base, tax):
            return {"recordId": str(record), "requestedTravelerType": code, "travelerIndices": travellers,
                    "totals": {"subtotal": str(base), "taxes": str(tax), "total": str(base + tax), "currencyCode": "BDT"}}
        found = extract_booking_fares({"fares": [fare(1, "ADT", [1, 2], 35000, 5000), fare(2, "INF", [3], 3500, 500)]})
        self.assertEqual(found["passenger_fares"], {"adult": {"count": 2, "base": 35000, "tax": 5000},
                                                    "infant": {"count": 1, "base": 3500, "tax": 500}})

    def test_travelport_skips_the_entry_in_the_filed_currency(self):
        filed = {"quantity": 1, "requestedPassengerType": "ADT", "Amount": {"CurrencyCode": {"value": "USD"}, "Base": 210}}
        sold = {"quantity": 1, "requestedPassengerType": "ADT",
                "Amount": {"CurrencyCode": {"value": "BDT"}, "Taxes": {"TotalTaxes": 12000}, "Total": 37675}}
        offers = [{"Price": {"PriceBreakdown": [filed, sold]}}]
        self.assertEqual(_passenger_fares(offers, "BDT"), {"adult": {"count": 1, "base": 25675, "tax": 12000}})
