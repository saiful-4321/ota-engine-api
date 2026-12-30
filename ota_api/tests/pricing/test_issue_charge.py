"""What issue_ticket takes from the wallet: the live airline fare with the booked pricing, never the client's figure."""

import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from app.helpers.flight import operations


def pricing(gross, net, charged="net"):
    return {"charged": charged, "amounts_bdt": {"total_gross": gross, "net_fare": net}}


WITH_COMMISSION = pricing("120000.00", "115360.00")   # commission 5000, AIT 360
WITH_MARKUP = pricing("37772.00", "38829.62")         # markup 944.30, AIT 113.32


class Stop(Exception):
    """Ends issue_ticket at the wallet hold, before the airline is called."""


class IssueChargeTest(unittest.TestCase):
    def charge(self, record, live, confirmed_total):
        """The (amount, currency) issue_ticket asks the wallet for."""
        svc = mock.Mock(config=None)
        svc.quote_issue.return_value = {"amount": live, "currency": "BDT"}
        request = SimpleNamespace(pnr="ABC123", validating_carrier=None, agreed_price_bdt=None, confirmed_total=confirmed_total,
                                  confirmed_currency="BDT", pay_later=False)
        snapshot = {"pricing": record, "booked_fare_bdt": Decimal("0")}
        with mock.patch.object(operations, "_booking", return_value=snapshot), \
                mock.patch.object(operations, "refuse_closed_issue"), \
                mock.patch.object(operations, "resolve_request_service", return_value=svc), \
                mock.patch.object(operations, "_live_tickets", return_value=[]), \
                mock.patch.object(operations, "_payer", return_value=(1, 1)), \
                mock.patch.object(operations.Context, "from_caller", return_value=None), \
                mock.patch.object(operations.money, "prepare_issue", side_effect=Stop) as prepare:
            with self.assertRaises(Stop):
                operations.issue_ticket(request, None, SimpleNamespace(user_id="1"))
        svc.issue_ticket.assert_not_called()
        amount, currency = prepare.call_args.args[2:4]
        return Decimal(str(amount)), currency

    def test_commission_is_kept_and_the_net_fare_charged(self):
        self.assertEqual(self.charge(WITH_COMMISSION, 120000, 120000), (Decimal("115360.00"), "BDT"))

    def test_markup_and_ait_are_charged_once_even_when_the_client_confirms_its_net_fare(self):
        self.assertEqual(self.charge(WITH_MARKUP, 37772, 38829.62), (Decimal("38829.62"), "BDT"))

    def test_a_confirmed_fare_rise_is_passed_on_and_commission_stays(self):
        self.assertEqual(self.charge(WITH_COMMISSION, 121500, 121500), (Decimal("116860.00"), "BDT"))

    def test_a_cheaper_live_fare_costs_the_agency_less(self):
        self.assertEqual(self.charge(WITH_COMMISSION, 119000, 120000), (Decimal("114360.00"), "BDT"))

    def test_a_booking_charged_the_airline_fare_pays_the_live_fare(self):
        self.assertEqual(self.charge(pricing("120000.00", "115360.00", "gross"), 120000, 125000), (Decimal("120000"), "BDT"))

    def test_a_fare_above_the_confirmed_one_is_refused(self):
        with self.assertRaises(operations.PriceChangedError):
            self.charge(WITH_COMMISSION, 121500, 120000)


if __name__ == "__main__":
    unittest.main()
