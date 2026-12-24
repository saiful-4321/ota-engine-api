"""A ticket issue whose answer never came: the money stays on hold until the supplier clearly says there is no ticket."""

import datetime
from types import SimpleNamespace
from unittest import mock

from app.helpers.finance import booking
from app.helpers.flight import outcomes
from app.utils.flight.errors import SupplierError

from tests.finance.finance_db import NET, FinanceTestCase

ROW = {"id": 1, "operation": "issue", "pnr": "AAAAAA", "status": outcomes.UNKNOWN, "attempts": 0, "supplier_code": "TP"}


class UnknownIssueTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=200000)
        self.supplier_account("bsp")
        self.booking_id = self.booking(self.agency_id)
        booking.prepare_issue(self.booking_id, self.agency_id, NET, "BDT", self.ctx)
        self.assertWallet(self.agency_id, 200000, on_hold=NET)

    def resolve(self, tickets, minutes_ago, lags=True):
        def issued_tickets(pnr):
            if isinstance(tickets, Exception):
                raise tickets
            return tickets
        svc = SimpleNamespace(issued_tickets=issued_tickets, TICKET_LIST_LAGS=lags)
        row = {**ROW, "booking_id": self.booking_id, "agency_id": self.agency_id,
               "created_at": self.now - datetime.timedelta(minutes=minutes_ago)}
        with mock.patch.object(outcomes, "_age_minutes", return_value=minutes_ago):
            return outcomes._resolve_issue(row, {"ctx": self.ctx.to_dict()}, svc)

    def test_the_money_stays_when_the_tickets_cannot_be_read(self):
        with self.assertRaises(SupplierError):
            self.resolve(SupplierError("timed out"), minutes_ago=300)
        self.assertWallet(self.agency_id, 200000, on_hold=NET)

    def test_travelport_gets_half_an_hour_to_list_the_ticket(self):
        with self.assertRaises(RuntimeError):
            self.resolve([], minutes_ago=29)
        self.assertWallet(self.agency_id, 200000, on_hold=NET)

        self.assertEqual(self.resolve([], minutes_ago=31)["status"], outcomes.RELEASED)
        self.assertWallet(self.agency_id, 200000)

    def test_sabre_gets_ten_minutes_to_finish_the_ticket(self):
        with self.assertRaises(RuntimeError):
            self.resolve([], minutes_ago=9, lags=False)
        self.assertWallet(self.agency_id, 200000, on_hold=NET)

        self.assertEqual(self.resolve([], minutes_ago=11, lags=False)["status"], outcomes.RELEASED)
        self.assertWallet(self.agency_id, 200000)
