"""The commission claimed on the airline ticket: what the booking recorded from the supplier, never a default."""

import unittest
from types import SimpleNamespace
from unittest import mock

from app.helpers.flight import operations
from app.helpers.pricing.service import ticket_commission_rates
from app.services.sabre_service import SabreFlightService, extract_booking_fares


def line(pax_type, base, additional=0, tax=0, segment=0):
    return {"pax_type": pax_type, "base_commission": base, "additional_commission": additional,
            "tax_commission": tax, "segment_commission": segment}


def record(*lines, charged="net", status="matched", **base_fares):
    fares = {"adult": 40000, "child": 30000, "infant": 4000, **base_fares}
    return {"charged": charged,
            "inputs": {"fare": {pax_type: {"count": 1, "base_fare": base} for pax_type, base in fares.items()}},
            "trace": [{"layer": "supplier", "status": status, "pax_details": list(lines)}]}


class CommissionRateTest(unittest.TestCase):
    def test_the_rate_is_the_recorded_base_commission_per_passenger_type(self):
        rates = ticket_commission_rates(record(line("adult", 2800), line("child", 2100), line("infant", 0)))
        self.assertEqual(rates, {"adult": 7.0, "child": 7.0, "infant": 0.0})

    def test_a_rounded_amount_still_gives_the_rule_s_rate(self):
        self.assertEqual(ticket_commission_rates(record(line("adult", 373.31), adult=5333)), {"adult": 7.0})

    def test_additional_tax_and_segment_commission_are_not_claimed(self):
        rates = ticket_commission_rates(record(line("adult", 2800, additional=744, tax=150, segment=600)))
        self.assertEqual(rates, {"adult": 7.0})

    def test_nothing_is_claimed_without_a_recorded_supplier_commission(self):
        for pricing in (None, {}, record(line("adult", 2800), charged="gross"),
                        record(line("adult", 2800), status="skipped"), {"charged": "net"}):
            self.assertEqual(ticket_commission_rates(pricing), {})

    def test_a_free_base_fare_claims_nothing(self):
        self.assertEqual(ticket_commission_rates(record(line("infant", 0), infant=0)), {"infant": 0.0})


class SabreTicketTest(unittest.TestCase):
    def setUp(self):
        self.sabre = SabreFlightService.__new__(SabreFlightService)
        self.sabre.config = SimpleNamespace(settings={}, country_code="BD")
        self.sabre.pcc, self.sabre.lniata = "TEST", None
        self.sabre._post = mock.Mock(return_value={"AirTicketRS": {
            "ApplicationResults": {"status": "Complete"}, "Summary": [{"DocumentNumber": "1571234567890"}]}})

    def claims(self):
        """[(percent, [record numbers])] of the ticketing request sent to Sabre."""
        request = self.sabre._post.call_args.args[1]["AirTicketRQ"]
        return [(item["MiscQualifiers"]["Commission"]["Percent"],
                 [r["Number"] for r in item["PricingQualifiers"]["PriceQuote"][0]["Record"]])
                for item in request["Ticketing"]]

    def issue(self, rates, pax_types):
        params = SimpleNamespace(pnr="ABC123", fop_type="CA", country_code="BD", printer_id=None)
        self.sabre.issue_ticket(params, {"commission_rates": rates, "context": {
            "quote_numbers": list(pax_types), "quote_pax_types": pax_types}})
        return self.claims()

    def test_a_booking_without_commission_claims_zero(self):
        self.assertEqual(self.issue({}, {1: "adult"}), [(0.0, [1])])

    def test_passengers_with_the_same_rate_share_one_item(self):
        self.assertEqual(self.issue({"adult": 7.0, "child": 7.0}, {1: "adult", 2: "child"}), [(7.0, [1, 2])])

    def test_an_infant_without_commission_is_ticketed_at_zero(self):
        self.assertEqual(self.issue({"adult": 7.0, "infant": 0.0}, {1: "adult", 2: "infant"}), [(7.0, [1]), (0.0, [2])])

    def test_a_booking_priced_as_one_block_claims_its_rate_for_everyone(self):
        self.assertEqual(self.issue({"adult": 7.0}, {1: "adult", 2: "child"}), [(7.0, [1, 2])])

    def test_a_reissue_claims_zero(self):
        params = SimpleNamespace(pnr="ABC123", original_ticket_number="9971234567890")
        self.sabre.exchange_ticket(params, {"context": {"pqr_number": 3}})
        self.assertEqual(self.claims(), [(0.0, [3])])

    def test_the_passenger_type_of_each_price_quote_is_read_from_the_booking(self):
        fares = [{"recordId": str(i), "travelerIndices": [i], "requestedTravelerType": code}
                 for i, code in enumerate(("ADT", "CNN", "C07", "INF", "LBR"), start=1)]
        self.assertEqual(extract_booking_fares({"fares": fares})["quote_pax_types"],
                         {1: "adult", 2: "child", 3: "child", 4: "infant", 5: "adult"})


class IssueTest(unittest.TestCase):
    def test_the_supplier_is_given_the_rates_recorded_on_the_booking(self):
        class Stop(Exception):
            """Ends issue_ticket at the airline call."""

        svc = mock.Mock(config=None)
        svc.quote_issue.return_value = {"amount": 40000, "currency": "BDT"}
        svc.issue_ticket.side_effect = Stop
        request = SimpleNamespace(pnr="ABC123", validating_carrier=None, agreed_price_bdt=None, confirmed_total=40000,
                                  confirmed_currency="BDT", pay_later=False)
        with mock.patch.multiple(operations, _booking=mock.Mock(return_value={"pricing": record(line("adult", 2800))}),
                                 resolve_request_service=mock.Mock(return_value=svc),
                                 _live_tickets=mock.Mock(return_value=[]), _guard_issue_price=mock.Mock(),
                                 refuse_closed_issue=mock.Mock(),
                                 _payer=mock.Mock(return_value=(1, 1)), money=mock.Mock(),
                                 _issue_charge=mock.Mock(return_value=(40000, "BDT")),
                                 money_hooks=mock.Mock(**{"is_unknown_outcome.return_value": False})), \
                mock.patch.object(operations.Context, "from_caller", return_value=None):
            with self.assertRaises(Stop):
                operations.issue_ticket(request, None, SimpleNamespace(user_id="1"))
        self.assertEqual(svc.issue_ticket.call_args.args[1]["commission_rates"], {"adult": 7.0})


if __name__ == "__main__":
    unittest.main()
