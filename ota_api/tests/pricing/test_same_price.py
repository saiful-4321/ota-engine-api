"""One trip has one price: search, re-price and booking give the evaluator the same inputs, so the same rules match."""

import copy
import unittest
from types import SimpleNamespace
from unittest import mock

from app.helpers.pricing import flight_fare, service
from tests.pricing.test_service import COUNTRIES, PACKET, pax, segment, store_with

FARE = {"currency": "BDT", "numericPrice": 50000, "baseFare": 40000, "taxes": 10000,
        "taxBreakdown": [{"code": "YQ", "amount": 4000}, {"code": "BD", "amount": 500}]}
BOOKED = {"total": 50000, "base": 40000, "tax": 10000, "currency": "BDT"}

ONE_WAY = [[("DAC", "DXB"), ("DXB", "LHR")]]
RETURN = [[("DAC", "DXB")], [("DXB", "DAC")]]
UNEVEN_RETURN = [[("DAC", "DXB")], [("DXB", "LHR"), ("LHR", "DAC")]]
MULTI_CITY = [[("DAC", "DXB")], [("DXB", "LHR")]]


def rule(conditions, journeys=()):
    return {"id": 9, "uuid": "r-9", "name": "Made-up 5%", "rule_type": "agent", "priority": 10, "supplier_id": None, "fmg_ids": [],
            "currency": "BDT", "carrier_match_mode": "plating", "logical_operator": "AND", "journey_types": list(journeys),
            "conditions": conditions, "payout_structure": {"base": {"type": "percentage", "adult": 5, "child": 5, "infant": 0}},
            "valid_from": None, "valid_to": None}


def one(kind, *values):
    return [{"type": kind, "operator": "is_in", "values": list(values)}]


class SamePriceTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(flight_fare, "airport_countries", flight_fare.AirportCountries(lambda: dict(COUNTRIES)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def prices(self, legs, trip_type, rules, plating="EK", marketing="EK", asked=None):
        """The net fare at the search, the re-price and the booking."""
        packet = copy.deepcopy(PACKET)
        packet["rules"], packet["policies"]["margin_guard"] = rules, "allow"
        flight = {**FARE, "supplier_id": 3, "validatingCarrier": plating, "fareType": "NDC",
                  "legs": [{"segments": [{**segment(*trip, carrier=marketing), "leg": n} for trip in leg]} for n, leg in enumerate(legs)]}
        segments = [flown for leg in flight["legs"] for flown in leg["segments"]]
        search = SimpleNamespace(trip_type=trip_type, adults=1, children=0, infants=0)
        hints = {"trip_type": asked or trip_type, "validatingCarrier": plating, "fareType": "NDC", "adultTaxes": FARE["taxBreakdown"]}
        booking = SimpleNamespace(flight_segments=segments, passengers=[SimpleNamespace(passenger_type="ADT")],
                                  validating_carrier=plating, price_info=hints)
        with mock.patch.object(service, "pricing_config", return_value=store_with(packet)):
            service.attach_search_prices([flight], search, 7)
            quoted = service.price_quote(segments, BOOKED, pax(1), 3, 7, hints=hints)
            booked = service.price_booking(booking, BOOKED, 3, 7)
        return [flight["agent_pricing"]["net_fare"], quoted["net_fare"], booked["amounts"]["net_fare"]]

    def assertSame(self, applies, legs, trip_type, rules, **more):
        prices = self.prices(legs, trip_type, rules, **more)
        self.assertEqual(len(set(prices)), 1, prices)
        self.assertEqual(prices[0] < self.prices(legs, trip_type, [], **more)[0], applies, prices)

    # ── The five cases QA found ──────────────────────────────────────────
    def test_a_rule_on_the_plating_airline(self):
        self.assertSame(True, ONE_WAY, "one_way", [rule(one("airline", "EK"))], plating="EK", marketing="BG")

    def test_the_destination_of_a_return_with_one_flight_out_and_two_back(self):
        self.assertSame(True, UNEVEN_RETURN, "round_trip", [rule(one("destination_country", "AE"))])

    def test_a_stop_of_a_multi_city_trip(self):
        self.assertSame(True, MULTI_CITY, "multi_city", [rule(one("destination_country", "AE"))])

    def test_a_multi_city_rule(self):
        self.assertSame(True, MULTI_CITY, "multi_city", [rule([], ["multi_city"])])

    def test_a_one_way_rule_is_not_for_a_multi_city_trip(self):
        self.assertSame(False, MULTI_CITY, "multi_city", [rule([], ["one_way"])])

    def test_a_commission_on_one_tax_code(self):
        """The supplier's fresh price has no tax codes, so they come from the search."""
        yq = rule([])
        yq["payout_structure"] = {"tax": {"type": "percentage", "codes": ["YQ"], "adult": 10, "child": 10, "infant": 0}}
        self.assertSame(True, ONE_WAY, "one_way", [yq])

    def test_tax_codes_that_are_more_than_the_tax_are_not_believed(self):
        hints = {"adultTaxes": [{"code": "YQ", "amount": 90000}]}
        self.assertEqual(flight_fare.booking_flight([], BOOKED, hints, 3)["taxBreakdown"], [])

    # ── Every trip type ──────────────────────────────────────────────────
    def test_every_trip_type_with_and_without_rules(self):
        for legs, trip_type in ((ONE_WAY, "one_way"), (RETURN, "round_trip"), (UNEVEN_RETURN, "round_trip"), (MULTI_CITY, "multi_city")):
            with self.subTest(trip_type, legs=legs):
                self.assertSame(False, legs, trip_type, [])
                self.assertSame(True, legs, trip_type, [rule([], [trip_type])])
                self.assertSame(True, legs, trip_type, [rule(one("fare_type", "NDC"))])

    # ── What the client says ─────────────────────────────────────────────
    def test_a_trip_type_the_flights_cannot_be_is_not_believed(self):
        rules = [rule([], ["one_way"])]
        for legs, trip_type in ((RETURN, "round_trip"), (MULTI_CITY, "multi_city")):
            search, *others = self.prices(legs, trip_type, rules, asked="one_way")
            self.assertEqual(others, [search, search])

    def test_clients_that_send_nothing_new_keep_working(self):
        flights = [segment("DAC", "DXB"), segment("DXB", "DAC")]
        self.assertEqual(flight_fare.trip_type_of(flights, None), "round_trip")
        self.assertEqual(flight_fare.trip_type_of(flights[:1], None), "one_way")
        self.assertEqual(flight_fare.trip_type_of(flights, "multi-city"), "multi_city")
        self.assertEqual(len(flight_fare.legs_of(flights)), 1)
        self.assertEqual(len(flight_fare.legs_of([{**flights[0], "leg": 0}, flights[1]])), 1)


if __name__ == "__main__":
    unittest.main()
