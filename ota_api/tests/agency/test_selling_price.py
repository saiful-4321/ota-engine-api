"""The agency's own selling price: kept per agency, logged, and never part of what we charge."""

import json
from decimal import Decimal
from pathlib import Path
from unittest import mock

from pydantic import ValidationError

from app.controllers.v1.AgencyController import CustomerPrice, Markup
from app.helpers.agency import bookings, selling_price
from app.helpers.finance import booking as money
from app.helpers.flight.access import Directory
from tests.agency.test_portal import PortalTestCase
from tests.finance.finance_db import NET


def prices(domestic=500, international=1000, kind="amount", infants=False):
    return {"domestic": {"type": kind, "value": Decimal(domestic)}, "international": {"type": kind, "value": Decimal(international)},
            "charge_infants": infants}


class SellingPriceTest(PortalTestCase):
    def logged(self, text):
        rows = self.query("SELECT * FROM activity_log WHERE description LIKE :t ORDER BY id", t=f"%{text}%")
        return [(r["causer_id"], json.loads(r["properties"])["data"]) for r in rows]

    def test_an_agency_starts_without_one_and_saves_its_own(self):
        self.assertFalse(selling_price.show(self.me)["is_set"])
        saved = selling_price.change(self.me, prices())
        self.assertEqual({"is_set": True, "domestic": {"type": "amount", "value": "500.00"},
                          "international": {"type": "amount", "value": "1000.00"}, "charge_infants": False}, saved)
        selling_price.change(self.me, prices(5, 5, "percent", True))
        self.assertEqual(1, self.count("agency_selling_prices"))
        self.assertEqual("percent", selling_price.show(self.me)["domestic"]["type"])

    def test_each_change_is_logged_with_the_old_and_the_new_value(self):
        selling_price.change(self.me, prices())
        selling_price.change(self.me, prices(domestic=700))
        user, data = self.logged("changed its customer prices")[-1]
        self.assertEqual(9, user)
        self.assertEqual({"domestic": {"old": {"type": "amount", "value": "500.00"}, "new": {"type": "amount", "value": "700.00"}}}, data)

    def test_a_sub_agency_and_its_main_agency_do_not_see_each_others(self):
        sub = self.caller(self.sub_agent)
        selling_price.change(self.me, prices())
        self.assertFalse(selling_price.show(sub)["is_set"])
        selling_price.change(sub, prices(10, 20))
        self.assertEqual("500.00", selling_price.show(self.me)["domestic"]["value"])

    def test_negative_and_more_than_a_hundred_percent_are_refused(self):
        for bad in ({"type": "amount", "value": -1}, {"type": "percent", "value": 100.01}, {"type": "other", "value": 1}):
            with self.assertRaises(ValidationError):
                Markup(**bad)
        self.assertEqual(100, Markup(type="percent", value=100).value)
        with self.assertRaises(ValidationError):
            CustomerPrice(amount=0)

    def test_the_price_of_a_booking_stays_when_the_setting_changes(self):
        selling_price.save_booked(self.booked, 42000)
        selling_price.change(self.me, prices(9999, 9999))
        self.assertEqual({"is_ours": True, "amount": "42000.00"}, bookings.details(self.me, self.booked)["customer_price"])

    def test_the_agent_changes_the_price_of_one_booking(self):
        selling_price.change_booked(self.me, self.booked, Decimal("43000"))
        self.assertEqual([(9, {"customer_price": {"old": None, "new": "43000.00"}})], self.logged("changed the customer price"))
        with self.assertRaises(PermissionError):
            selling_price.change_booked(self.caller(self.other), self.booked, Decimal("1"))

    def test_the_main_agency_does_not_see_or_set_the_price_of_its_sub_agencys_booking(self):
        booking = self.hold(self.sub_agent)
        selling_price.save_booked(booking, 42000)
        with mock.patch.object(Directory, "has_permission", return_value=True):
            self.assertEqual({"is_ours": False, "amount": None}, bookings.details(self.me, booking)["customer_price"])
        with self.assertRaises(PermissionError):
            selling_price.change_booked(self.me, booking, Decimal("1"))

    def test_the_hold_and_the_charge_do_not_change(self):
        held = self.hold()
        self.insert("at_booking_passengers", booking_id=held)
        before = money.issue_cost(held, self.global_travel, NET, "BDT")
        selling_price.change(self.me, prices(5000, 5000))
        selling_price.save_booked(held, 99999)
        self.assertEqual(before, money.issue_cost(held, self.global_travel, NET, "BDT"))

    def test_nothing_that_moves_money_reads_it(self):
        app = Path(selling_price.__file__).parents[2]
        readers = [p.name for folder in ("helpers/finance", "helpers/pricing") for p in (app / folder).rglob("*.py")
                   if "customer_price" in p.read_text() or "selling_price" in p.read_text()]
        self.assertEqual([], readers)
