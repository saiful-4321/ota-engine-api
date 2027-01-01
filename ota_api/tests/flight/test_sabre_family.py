"""A family on a Sabre booking: what Sabre wants to know of a child and an infant, and a trip with a gap between two flights."""
import json
import unittest
from pathlib import Path
from unittest import mock

from app.helpers.flight.registry import SabreFlightService
from app.models.flight_schemas import FlightBookingRequest
from app.utils.flight.sabre import format_bfm_response, format_pnr_response

SEARCH = Path(__file__).parent / "data" / "sabre_open_jaw.json"     # Dhaka to Jeddah, Madinah to Dhaka (sandbox)


def passenger(passenger_type, first_name, birthday):
    return {"first_name": first_name, "last_name": "Khan", "passenger_type": passenger_type, "gender": "M",
            "date_of_birth": birthday, "document_number": "B01234567", "document_expiry": "2035-01-01", "nationality": "BD"}


FAMILY = [passenger("ADT", "Rahim", "1985-05-05"), passenger("ADT", "Karim", "1988-03-03"),
          passenger("CHD", "Child", "2020-04-15"), passenger("INF", "Baby", "2026-06-10")]


class SabreFamilyTest(unittest.TestCase):
    def setUp(self):
        self.flight = format_bfm_response(json.loads(SEARCH.read_text()))["flights"][0]
        self.segments = [segment for leg in self.flight["legs"] for segment in leg["segments"]]

    def sent(self):
        """What Sabre gets for this family on this trip."""
        request = FlightBookingRequest(flight_segments=self.segments, passengers=FAMILY, price_info={})
        with mock.patch.object(SabreFlightService, "_post", return_value={}) as post, \
                mock.patch.object(SabreFlightService, "_invalidate_token"):
            SabreFlightService.__new__(SabreFlightService).create_pnr(request)
        return post.call_args.args[1]["CreatePassengerNameRecordRQ"]

    def test_a_gap_between_two_flights_is_not_a_flight(self):
        self.assertEqual([("DAC", "O"), ("DOH", "O"), ("MED", "Q"), ("DOH", "Q")],
                         [(segment["departure"]["code"], segment["bookingCode"]) for segment in self.segments])

    def test_the_names_of_a_child_and_an_infant_carry_their_age_on_the_first_flight(self):
        names = self.sent()["TravelItineraryAddInfo"]["CustomerInfo"]["PersonName"]
        # The child turns 7 the day after the first flight
        self.assertEqual([None, None, "C06", "I10"], [name.get("NameReference") for name in names])

    def test_the_airline_gets_the_birthdays(self):
        services = self.sent()["SpecialReqDetails"]["SpecialService"]["SpecialServiceInfo"]["Service"]
        self.assertEqual([("CHLD", "3.1", "15APR20"), ("INFT", "1.1", "KHAN/BABY/10JUN26")],
                         [(s["SSR_Code"], s["PersonName"]["NameNumber"], s["Text"]) for s in services])

    def test_the_passport_of_an_infant_goes_under_an_adult(self):
        info = self.sent()["SpecialReqDetails"]["SpecialService"]["SpecialServiceInfo"]
        for part in ("AdvancePassenger", "SecureFlight"):
            people = [entry["PersonName"] for entry in info[part]]
            self.assertEqual([("1.1", "M"), ("2.1", "M"), ("3.1", "M"), ("1.1", "MI")], [(p["NameNumber"], p["Gender"]) for p in people])

    def test_seats_the_airline_refuses_are_told_in_plain_words(self):
        said = lambda words: [{"SystemSpecificResults": [{"Message": [{"content": words}]}]}]
        answer = format_pnr_response({"CreatePassengerNameRecordRS": {"ApplicationResults": {
            "status": "Incomplete", "Warning": said("EnhancedAirBookRQ: \x87CODE - UC SEG STATUS NOT ALLOWED-0003\x87"),
            "Error": said("Unable to perform air booking step")}}})
        self.assertEqual("The airline did not confirm the seats at this fare. Please search again and choose another fare or flight.",
                         answer["message"])


if __name__ == "__main__":
    unittest.main()
