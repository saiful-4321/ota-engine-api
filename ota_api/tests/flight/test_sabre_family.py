"""A Sabre trip with a gap between two flights."""
import json
import unittest
from pathlib import Path

from app.utils.flight.sabre import format_bfm_response

SEARCH = Path(__file__).parent / "data" / "sabre_open_jaw.json"     # Dhaka to Jeddah, Madinah to Dhaka (sandbox)


class SabreFamilyTest(unittest.TestCase):
    def setUp(self):
        self.flight = format_bfm_response(json.loads(SEARCH.read_text()))["flights"][0]
        self.segments = [segment for leg in self.flight["legs"] for segment in leg["segments"]]

    def test_a_gap_between_two_flights_is_not_a_flight(self):
        self.assertEqual([("DAC", "O"), ("DOH", "O"), ("MED", "Q"), ("DOH", "Q")],
                         [(segment["departure"]["code"], segment["bookingCode"]) for segment in self.segments])


if __name__ == "__main__":
    unittest.main()
