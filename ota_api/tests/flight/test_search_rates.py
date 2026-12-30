"""Fares of every currency are sorted by their value in BDT, and the search tells the rates it used."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.helpers.flight import search
from app.models.flight_schemas import FlightSearchRequest

RATES = {"BDT": 1, "INR": 1.43}


class SearchRatesTest(unittest.TestCase):
    def test_fares_of_two_currencies(self):
        offers = {"A": {"numericPrice": 30000, "currency": "BDT"}, "B": {"numericPrice": 25000, "currency": "INR"},
                  "C": {"numericPrice": 20000, "currency": "INR"}, "D": {"numericPrice": 10, "currency": "XYZ"}}
        suppliers = {code: SimpleNamespace(supplier_code=code, integration_provider="verteil") for code in offers}
        answer = lambda svc, request: {"flights": [{"id": svc.supplier_code, **offers[svc.supplier_code]}]}
        with patch.object(search, "_suppliers_for_search", return_value=suppliers), patch.object(search, "_search_one", answer), \
                patch.object(search, "bdt_rates", lambda currencies: {c: RATES[c] for c in currencies if c in RATES}):
            result = search._fan_out(FlightSearchRequest(origin="DAC", destination="DXB", departure_date="2027-08-20"), "all")

        self.assertEqual([f["id"] for f in result["flights"]], ["C", "A", "B", "D"])     # 28,600 / 30,000 / 35,750 / no rate
        self.assertEqual(result["metadata"]["bdt_rates"], RATES)
        self.assertEqual(result["flights"][0]["numericPrice"], 20000)                    # still the supplier's own price


if __name__ == "__main__":
    unittest.main()
