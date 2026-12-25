"""A search for nonstop flights or for one airline shows only those, also when the supplier sends more."""
import unittest

from app.helpers.flight.search import _keep_asked_flights
from app.models.flight_schemas import FlightSearchRequest


def flight(airline, *stops_of_each_leg):
    legs = [{"stops": ["DOH"] * stops, "segments": [{}] * (stops + 1)} for stops in stops_of_each_leg]
    return {"airline": {"code": airline, "name": airline}, "legs": legs, "numericPrice": 100, "price": 100}


class AskedFlightsTest(unittest.TestCase):
    def found(self, **asked):
        request = FlightSearchRequest(origin="DAC", destination="DXB", departure_date="2099-01-01", **asked)
        answer = {"status": "success", "filters": {}, "metadata": {"total_results": 3},
                  "flights": [flight("BS", 0), flight("QR", 1), flight("EK", 0, 1)]}
        _keep_asked_flights(answer, request)
        self.assertEqual(len(answer["flights"]), answer["metadata"]["total_results"])
        return [f["airline"]["code"] for f in answer["flights"]], answer["status"]

    def test_everything_stays_when_nothing_is_asked(self):
        self.assertEqual((["BS", "QR", "EK"], "success"), self.found())

    def test_nonstop_means_every_journey_of_the_trip(self):
        self.assertEqual((["BS"], "success"), self.found(direct_flights_only=True))
        self.assertEqual((["BS", "QR", "EK"], "success"), self.found(max_stops=1))

    def test_only_the_asked_airlines(self):
        self.assertEqual((["QR"], "success"), self.found(included_airlines=["qr"]))
        self.assertEqual(([], "no_results"), self.found(included_airlines=["TK"]))
