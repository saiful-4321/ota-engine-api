"""
The pricing service: search results (Sabre and Travelport shapes) and bookings priced through the
evaluator; the agent view (with its breakdown) and the net fare charged at issue; the off switch.

    cd ota_api && python3 -m unittest discover -s tests -t .
"""
import copy
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from app.helpers.pricing import flight_fare, service
from app.helpers.pricing.evaluator import PricingEvaluator

PACKET = {
    "timezone": "Asia/Dhaka",
    "rules": [{
        "id": 1, "uuid": "r-1", "name": "EK 7% base", "rule_type": "supplier", "priority": 10,
        "supplier_id": None, "fmg_ids": [], "currency": "BDT", "carrier_match_mode": "plating",
        "logical_operator": "AND", "journey_types": [],
        "conditions": [{"type": "airline", "operator": "is_in", "values": ["EK"]}],
        "payout_structure": {"base": {"type": "percentage", "adult": 7, "child": 7, "infant": 0}},
        "valid_from": None, "valid_to": None,
    }, {
        "id": 2, "uuid": "r-2", "name": "EK agents 5% base", "rule_type": "agent", "priority": 10,
        "supplier_id": None, "fmg_ids": [], "currency": "BDT", "carrier_match_mode": "plating",
        "logical_operator": "AND", "journey_types": [],
        "conditions": [{"type": "airline", "operator": "is_in", "values": ["EK"]}],
        "payout_structure": {"base": {"type": "percentage", "adult": 5, "child": 5, "infant": 0}},
        "valid_from": None, "valid_to": None,
    }],
    "fmgs": [], "agency_fmgs": [], "suppliers": [], "sub_agency_rules": [],
    "ait": {"rate": 0.3, "method": "bsp_bd", "excluded_taxes": ["BD", "UT", "E5"]},
    "policies": {"fmg_resolution": "merge", "refund_commission_mode": "proportional", "margin_guard": "block"},
    "currencies": {"base": "BDT", "rates": {"BDT": 1.0}},
}

COUNTRIES = {"DAC": "BD", "DXB": "AE", "LHR": "GB"}


def segment(origin, destination, carrier="EK", rbd="Y"):
    return {"flightNumber": "585", "airline": {"code": carrier}, "operatingAirline": {"code": carrier},
            "departure": {"code": origin}, "arrival": {"code": destination},
            "bookingCode": rbd, "cabinClass": "Y"}


def sabre_flight():
    return {
        "supplier_code": "SABRE_BD", "supplier_id": 3, "validatingCarrier": "EK", "currency": "BDT",
        "numericPrice": 210000, "baseFare": 180000, "taxes": 30000, "fareType": "GDS",
        "taxBreakdown": [{"code": "YQ", "amount": 8000}, {"code": "BD", "amount": 2000}],
        "fareBreakdown": [
            {"type": "ADT", "count": 2, "base": 80000, "tax": 14000, "total": 94000, "currency": "BDT"},
            {"type": "INF", "count": 1, "base": 20000, "tax": 2000, "total": 22000, "currency": "BDT"},
        ],
        "legs": [{"segments": [segment("DAC", "DXB"), segment("DXB", "LHR")]},
                 {"segments": [segment("LHR", "DXB"), segment("DXB", "DAC")]}],
    }


def travelport_flight():
    return {
        "supplier_code": "TP_BD", "supplier_id": 4, "validatingCarrier": "EK", "currency": "BDT",
        "numericPrice": 120000, "baseFare": 100000, "taxes": 20000,
        "legs": [{"segments": [segment("DAC", "DXB")]}],
    }


def request(**overrides):
    values = {"trip_type": "round_trip", "adults": 2, "children": 0, "infants": 0, "currency": "BDT"}
    values.update(overrides)
    return SimpleNamespace(**values)


def pax(adults=2, children=0, infants=0):
    return flight_fare.pax_counts(adults, children, infants)


def booking_request(price_info, passenger_types=("ADT", "ADT")):
    segments = [{"carrier_code": "EK", "flight_number": "585", "origin": "DAC", "destination": "DXB",
                 "booking_class": "Y", "cabin_class": "Y"}]
    passengers = [SimpleNamespace(passenger_type=t) for t in passenger_types]
    return SimpleNamespace(flight_segments=segments, passengers=passengers, validating_carrier="EK",
                           price_info={"trip_type": "one_way", **price_info})


def store_with(packet):
    store = mock.Mock()
    store.get.return_value = {"version": 5, "data": packet}
    return store


class PricingServiceTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(flight_fare, "airport_countries",
                                    flight_fare.AirportCountries(lambda: dict(COUNTRIES)))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.evaluator = PricingEvaluator(PACKET, today="2026-12-12")

    # ── Adapter ──────────────────────────────────────────────────────────────

    def test_sabre_fare_uses_the_passenger_breakdown(self):
        fare = flight_fare.fare_from_flight(sabre_flight(), pax(infants=1))

        self.assertEqual(fare["adult"], {"count": 2, "base_fare": 80000.0, "tax_fare": 14000.0})
        self.assertEqual(fare["infant"], {"count": 1, "base_fare": 20000.0, "tax_fare": 2000.0})
        self.assertEqual(fare["child"]["count"], 0)
        self.assertEqual(fare["taxes"], {"YQ": 8000.0, "BD": 2000.0})
        self.assertEqual(fare["segments"], 4)

    def test_travelport_totals_split_over_the_adults(self):
        fare = flight_fare.fare_from_flight(travelport_flight(), pax())

        self.assertEqual(fare["adult"], {"count": 2, "base_fare": 50000.0, "tax_fare": 10000.0})

    def test_travelport_with_children_stays_one_block(self):
        fare = flight_fare.fare_from_flight(travelport_flight(), pax(children=1))

        self.assertEqual(fare["adult"], {"count": 1, "base_fare": 100000.0, "tax_fare": 20000.0})

    def test_search_carries_legs_and_countries(self):
        search = flight_fare.search_from_flight(sabre_flight(), "round_trip", agency_id=7)

        self.assertEqual(search["supplier_id"], 3)
        self.assertEqual(search["agency_id"], 7)
        self.assertEqual(search["plating_carrier"], "EK")
        first, last = search["segments_data"][0], search["segments_data"][-1]
        self.assertEqual((first["leg"], first["origin_airport"], first["origin_country"]), (0, "DAC", "BD"))
        self.assertEqual((last["leg"], last["destination_airport"], last["destination_country"]), (1, "DAC", "BD"))

    def test_one_leg_leaves_the_legs_to_the_evaluator(self):
        segments = flight_fare.flight_segments(travelport_flight())

        self.assertNotIn("leg", segments[0])

    def test_booking_segments_in_snake_case_are_read(self):
        segment = flight_fare.flight_segments({"legs": [{"segments": booking_request({}).flight_segments}]})[0]

        self.assertEqual((segment["marketing_carrier"], segment["rbd"], segment["origin_country"]), ("EK", "Y", "BD"))

    def test_client_breakdown_is_used_only_when_it_adds_up(self):
        booked = {"total": 120000, "base": 100000, "tax": 20000, "currency": "BDT"}
        right = [{"type": "ADT", "count": 2, "base": 50000, "tax": 10000}]
        wrong = [{"type": "ADT", "count": 2, "base": 10, "tax": 10}]

        used = flight_fare.booking_flight([], booked, {"fareBreakdown": right}, 3)
        ignored = flight_fare.booking_flight([], booked, {"fareBreakdown": wrong}, 3)

        self.assertEqual(used["fareBreakdown"], right)
        self.assertNotIn("fareBreakdown", ignored)

    def test_trip_type_is_inferred_from_the_route(self):
        out = {"origin": "DAC", "destination": "DXB"}
        back = {"origin": "DXB", "destination": "DAC"}

        self.assertEqual(flight_fare.infer_trip_type([out, back]), "round_trip")
        self.assertEqual(flight_fare.infer_trip_type([out]), "one_way")

    def test_repricing_passengers_count_their_quantity(self):
        passengers = [SimpleNamespace(passenger_type="ADT", quantity=2), SimpleNamespace(passenger_type="INF", quantity=1)]

        self.assertEqual(flight_fare.booking_pax(passengers), {"adult": 2, "child": 0, "infant": 1})

    # ── Search ───────────────────────────────────────────────────────────────

    def test_price_flight_applies_supplier_and_agent_rules(self):
        data = service.price_flight(sabre_flight(), pax(infants=1), "round_trip", 7, self.evaluator)["data"]

        self.assertEqual(data["supplier_commission"], 11200.0)  # 7% of 2 × 80,000; infants 0%
        self.assertEqual(data["agent_commission"], 8000.0)      # 5% of 2 × 80,000
        self.assertEqual(data["matched_rule_ids"], [1, 2])

    def test_agent_view_hides_our_commission_and_profit(self):
        result = service.price_flight(sabre_flight(), pax(infants=1), "round_trip", 7, self.evaluator)

        view = service.agent_view(result, 5)

        self.assertEqual(view["agent_commission"], 8000.0)
        self.assertTrue(view["bookable"])
        self.assertNotIn("supplier_commission", view)
        self.assertNotIn("ota_profit", view)

    def test_agent_view_breaks_the_fare_down_per_passenger_type(self):
        result = service.price_flight(sabre_flight(), pax(infants=1), "round_trip", 7, self.evaluator)

        view = service.agent_view(result, 5)

        adults = next(p for p in view["passengers"] if p["type"] == "adult")
        self.assertEqual(adults["count"], 2)
        self.assertEqual(adults["commission"]["base"], 4000.0)                     # 5% of one adult's 80,000
        self.assertEqual(view["commission_parts"]["base"], view["agent_commission"])
        self.assertEqual(round(view["base"] + view["taxes"], 2), view["gross"])
        self.assertEqual([p["type"] for p in view["passengers"]], ["adult", "infant"])

    def test_live_search_attaches_agent_pricing(self):
        flights = [sabre_flight(), travelport_flight()]

        with mock.patch.object(service, "pricing_config", return_value=store_with(PACKET)):
            service.attach_search_prices(flights, request(), 7)

        self.assertEqual(flights[0]["agent_pricing"]["config_version"], 5)
        self.assertEqual(flights[1]["agent_pricing"]["agent_commission"], 5000.0)   # 5% of 100,000

    def test_live_search_without_config_leaves_flights_alone(self):
        store = mock.Mock()
        store.get.side_effect = RuntimeError("no packet")
        flights = [sabre_flight()]

        with mock.patch.object(service, "pricing_config", return_value=store):
            service.attach_search_prices(flights, request(), 7)

        self.assertNotIn("agent_pricing", flights[0])

    def test_pricing_is_live_unless_switched_off(self):
        for value, mode in (("live", service.MODE_LIVE), ("off", service.MODE_OFF), ("shadow", service.MODE_LIVE)):
            with mock.patch.object(service.config, "PRICING_MODE", value):
                self.assertEqual(service.pricing_mode(), mode)

    # ── Booking and issue ────────────────────────────────────────────────────

    def test_price_booking_keeps_amounts_rules_and_inputs(self):
        booked = {"total": 120000, "base": 100000, "tax": 20000, "tax_breakdown": [], "currency": "BDT"}

        with mock.patch.object(service, "pricing_config", return_value=store_with(PACKET)):
            priced = service.price_booking(booking_request({}), booked, 3, 7)

        amounts = priced["amounts"]
        self.assertEqual(priced["config_version"], 5)
        self.assertEqual((amounts["supplier_commission"], amounts["agent_commission"]), (7000.0, 5000.0))
        self.assertEqual(amounts["net_fare"], round(amounts["total_gross"] - amounts["agent_commission"]
                                                    + amounts["agent_markup"] + amounts["total_ait"], 2))
        self.assertEqual([r["id"] for r in priced["matched_rules"]], [1, 2])
        self.assertEqual(priced["inputs"]["search"]["supplier_id"], 3)

    def test_price_booking_refuses_what_the_margin_guard_blocks(self):
        packet = copy.deepcopy(PACKET)
        packet["rules"][1]["payout_structure"]["base"]["adult"] = 10   # agent 10% > supplier 7%
        booked = {"total": 120000, "base": 100000, "tax": 20000, "currency": "BDT"}

        with mock.patch.object(service, "pricing_config", return_value=store_with(packet)):
            with self.assertRaises(service.PricingRefused):
                service.price_booking(booking_request({}), booked, 3, 7)

    def test_a_markup_below_zero_is_not_sold_at_a_loss(self):
        packet = copy.deepcopy(PACKET)
        packet["rules"][1]["payout_structure"]["markup"] = {"type": "fixed", "adult": -3000, "child": -3000, "infant": 0}
        booked = {"total": 120000, "base": 100000, "tax": 20000, "currency": "BDT"}

        with mock.patch.object(service, "pricing_config", return_value=store_with(packet)):
            with self.assertRaisesRegex(service.PricingRefused, "below cost"):
                service.price_booking(booking_request({}), booked, 3, 7)

    def test_a_loss_is_sold_when_the_owner_chose_to_warn_only(self):
        packet = copy.deepcopy(PACKET)
        packet["policies"]["margin_guard"] = "warn"
        packet["rules"][1]["payout_structure"]["markup"] = {"type": "fixed", "adult": -3000, "child": -3000, "infant": 0}
        booked = {"total": 120000, "base": 100000, "tax": 20000, "currency": "BDT"}

        with mock.patch.object(service, "pricing_config", return_value=store_with(packet)):
            priced = service.price_booking(booking_request({}), booked, 3, 7)
        self.assertLess(priced["amounts"]["ota_profit"], 0)

    def test_a_fare_below_zero_is_refused(self):
        booked = {"total": -50000, "base": -60000, "tax": 10000, "currency": "BDT"}

        with mock.patch.object(service, "pricing_config", return_value=store_with(PACKET)):
            with self.assertRaisesRegex(service.PricingRefused, "below zero"):
                service.price_booking(booking_request({}), booked, 3, 7)

    def test_booking_reads_the_newest_pricing_and_search_the_kept_copy(self):
        store = store_with(PACKET)
        booked = {"total": 120000, "base": 100000, "tax": 20000, "currency": "BDT"}
        with mock.patch.object(service, "pricing_config", return_value=store):
            service.price_booking(booking_request({}), booked, 3, 7)
            self.assertEqual({"fresh": True}, store.get.call_args.kwargs)
            service.attach_search_prices([], request(), 7)
            self.assertEqual({"fresh": False}, store.get.call_args.kwargs)

    def test_the_search_view_says_why_a_loss_is_not_bookable(self):
        packet = copy.deepcopy(PACKET)
        packet["rules"][1]["payout_structure"]["markup"] = {"type": "fixed", "adult": -3000, "child": -3000, "infant": 0}
        result = service.price_flight(travelport_flight(), pax(1), "one_way", 7, PricingEvaluator(packet, today="2026-12-12"))

        view = service.agent_view(result, 5)
        self.assertFalse(view["bookable"])
        self.assertIn("below cost", view["message"])

    def test_price_booking_refuses_without_config(self):
        store = mock.Mock()
        store.get.side_effect = RuntimeError("no packet")

        with mock.patch.object(service, "pricing_config", return_value=store):
            with self.assertRaises(service.PricingRefused):
                service.price_booking(booking_request({}), {"total": 1, "currency": "BDT"}, 3, 7)

    def test_price_quote_gives_the_agent_view(self):
        quoted = {"total": 120000, "base": 100000, "tax": 20000, "currency": "BDT"}

        with mock.patch.object(service, "pricing_config", return_value=store_with(PACKET)):
            view = service.price_quote(booking_request({}).flight_segments, quoted, pax(), 3, 7)

        self.assertEqual(view["agent_commission"], 5000.0)
        self.assertNotIn("supplier_commission", view)

    def test_price_quote_never_raises(self):
        store = mock.Mock()
        store.get.side_effect = RuntimeError("no packet")

        with mock.patch.object(service, "pricing_config", return_value=store):
            view = service.price_quote([], {"total": 1}, pax(), 3, 7)

        self.assertFalse(view["bookable"])

    def test_booking_record_converts_amounts_to_bdt(self):
        priced = {"currency": "USD", "amounts": {"total_gross": 1000.0, "net_fare": 960.5}}

        record = service.booking_record(priced, service.CHARGED_NET, Decimal("120"))

        self.assertEqual(record["amounts_bdt"], {"total_gross": "120000.00", "net_fare": "115260.00"})
        self.assertTrue(service.charged_net(record))
        self.assertFalse(service.charged_net(service.booking_record(priced, service.CHARGED_GROSS, Decimal("1"))))

    def test_issue_charges_the_net_fare_plus_any_fare_change(self):
        record = {"amounts_bdt": {"total_gross": "120000.00", "net_fare": "115360.00"}}

        self.assertEqual(service.agent_charge_bdt(record, Decimal("120000")), Decimal("115360.00"))
        self.assertEqual(service.agent_charge_bdt(record, Decimal("121500")), Decimal("116860.00"))


if __name__ == "__main__":
    unittest.main()
