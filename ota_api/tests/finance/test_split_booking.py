"""A split PNR: each passenger takes their own fare, the hold follows them, and later voids still find the money."""

import datetime
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import app.models.otadb  # noqa: F401  (registers the tables)
from sqlalchemy import BigInteger
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from app.helpers.agency import sales
from app.helpers.finance import booking as money
from app.helpers.flight import booking_lock, booking_records as records, changes
from app.models.flight_schemas import SplitPNRRequest
from app.models.otadb.AtBooking import AtBooking
from app.models.otadb.AtBookingPassenger import AtBookingPassenger
from app.models.otadb.AtBookingSegment import AtBookingSegment
from app.models.otadb.AtFlightTicket import AtFlightTicket
from app.models.otadb.AtPricingSnapshot import AtPricingSnapshot

from tests.finance.finance_db import FinanceTestCase
from tests.flight.test_booking_lock import FakeRedis

RAHIM, SALMA, NABIL, AYAAN = 1, 2, 3, 4           # adult, adult, child, infant
TYPES = ("ADT", "ADT", "CHD", "INF")
NAMES = ("RAHIM", "SALMA", "NABIL", "AYAAN")
FARES = {"adult": (50000, 10000), "child": (37500, 8500), "infant": (5000, 1000)}      # 60,000 / 46,000 / 6,000
GROSS, MARKUP, AIT = 172000, 1720, 516
NET = GROSS + MARKUP + AIT
STAFF = SimpleNamespace(user_id="9", is_our_staff=True, is_staff=False)


@compiles(BigInteger, "sqlite")
def _numbers_itself(*_args, **_kwargs):
    return "INTEGER"         # SQLite fills in only INTEGER primary keys


def pricing():
    amounts = {"total_gross": GROSS, "supplier_net": GROSS, "agent_markup": MARKUP, "total_ait": AIT, "net_fare": NET,
               "ota_profit": MARKUP, "vendor_charge": 0, "agent_commission": 0, "supplier_commission": 0}
    count = {"adult": 2, "child": 1, "infant": 1}
    lines = [{"type": t, "count": count[t], "base": b, "tax": x, "gross": b + x, "markup": 0, "commission": {"base": 0}}
             for t, (b, x) in FARES.items()]
    return {"charged": "net", "currency": "BDT", "amounts": {k: float(v) for k, v in amounts.items()},
            "amounts_bdt": {k: f"{v}.00" for k, v in amounts.items()}, "policies": {"refund_commission_mode": "proportional"},
            "inputs": {"fare": {t: {"count": n} for t, n in count.items()}},
            "breakdown": {"gross": GROSS, "base": 142500, "taxes": 29500, "markup": MARKUP, "ait": AIT, "net_fare": NET,
                          "passengers": lines, "earnings": {"supplier_net": GROSS}}}


class SplitTestCase(FinanceTestCase):
    def setUp(self):
        super().setUp()
        with self.engine.begin() as db:
            for (name,) in db.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'at_%'").fetchall():
                if name != "at_flight_pending_outcomes":
                    db.exec_driver_sql(f'DROP TABLE "{name}"')
            tables = [t for n, t in AtBooking.metadata.tables.items() if n.startswith("at_") and n != "at_flight_pending_outcomes"]
            AtBooking.metadata.create_all(db, tables=tables)
        self.session = sessionmaker(bind=self.engine)
        redis = mock.patch.object(booking_lock, "redis_helper", FakeRedis())
        db = mock.patch.object(records, "get_ota_db_session", lambda: iter([self.session()]))
        for patcher in (redis, db):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.agency_id = self.agency(deposit=500000)
        self.supplier_account("bsp")
        self.make_booking()

    def make_booking(self):
        with self.session.begin() as db:
            db.add(AtBooking(id=1, uuid="u1", code="BK-1", booking_reference="SN1", pnr="ABC123", primary_pnr="ABC123",
                             pnr_code="ABC123", airline_pnr="ABC123", supplier_booking_id="SQ/SQ618ABC12300",
                             contact_email="-", contact_phone="-", agency_id=self.agency_id, supplier_id=1, status="CONFIRMED",
                             base_fare=142500, tax_amount=29500, total_amount=NET, search_currency="BDT"))
            for number, kind in enumerate(TYPES, start=1):
                db.add(AtBookingPassenger(id=number, booking_id=1, first_name=NAMES[number - 1], last_name="UDDIN", type=kind,
                                          passenger_type=kind, is_lead=number == 1))
            db.add(AtBookingSegment(id=1, booking_id=1, segment_number=1, carrier_code="QR", segment_sequence=1, origin="DAC", destination="DOH", marketing_carrier="QR",
                                    flight_number="641", departure_at=datetime.datetime(2027, 2, 10, 4),
                                    arrival_at=datetime.datetime(2027, 2, 10, 8)))
            db.add(AtPricingSnapshot(booking_id=1, operation="booking", supplier_total=GROSS, customer_total=NET,
                                     tax_total=29500, commission_total=MARKUP, pricing_metadata={"pricing": pricing()}))
        key = money.reserve(self.agency_id, NET, "BDT", 4, None, self.ctx)
        money.attach(key, 1, "ABC123", None)

    def issue(self, booking_id=1, numbers=(1, 2, 3, 4), net=NET):
        with self.session.begin() as db:
            for n in numbers:
                base, tax = FARES[{"ADT": "adult", "CHD": "child", "INF": "infant"}[TYPES[n - 1]]]
                db.add(AtFlightTicket(id=n, booking_id=booking_id, passenger_id=n, ticket_number=f"T{n}", status="ISSUED",
                                      base_fare=base, tax_amount=tax, total_amount=base + tax))
            db.get(AtBooking, booking_id).status = "TICKETED"
        return money.settle_issue(booking_id, self.agency_id, net, "BDT", self.ctx)

    def split(self, *moved, new_pnr="NEW456", caller=STAFF, snapshot=None):
        with mock.patch.object(changes, "_booking", return_value=snapshot or {"booking_id": 1, "supplier_code": "X"}), \
                mock.patch.object(booking_lock.outcomes, "is_open", return_value=False):
            return changes.split_pnr(SplitPNRRequest(pnr="ABC123", passengers=list(moved), new_pnr=new_pnr), None, caller)

    def amounts(self, booking_id):
        row = self.row("at_bookings", booking_id)
        return tuple(Decimal(str(row[f])) for f in ("base_fare", "tax_amount", "total_amount"))

    def pricing_of(self, booking_id):
        rows = self.query("SELECT metadata FROM at_pricing_snapshots WHERE booking_id = :b AND snapshot_type = 'booking' "
                          "ORDER BY id DESC", b=booking_id)
        return json.loads(rows[0]["metadata"])["pricing"]

    def held(self, booking_id):
        return self.query("SELECT COALESCE(SUM(h.amount), 0) AS held FROM fin_booking_wallet_entries e JOIN fin_wallet_holds h "
                          "ON h.id = e.wallet_hold_id WHERE e.action = 'hold' AND h.cleared_at IS NULL AND e.booking_id = :b",
                          b=booking_id)[0]["held"]


class UnticketedSplitTest(SplitTestCase):
    def test_each_passenger_takes_their_own_fare(self):
        new = self.split(SALMA, AYAAN)["new_booking"]
        self.assertEqual(self.amounts(1), (87500, 18500, Decimal("107378")))          # Rahim and the child: 106,000
        self.assertEqual(self.amounts(new["id"]), (55000, 11000, Decimal("66858")))   # Salma and her infant: 66,000
        self.assertEqual(sum(self.amounts(b)[2] for b in (1, new["id"])), NET)

    def test_the_hold_follows_the_passengers_and_the_wallet_stays_the_same(self):
        before = self.wallet(self.agency_id)
        new = self.split(SALMA, AYAAN)["new_booking"]
        after = self.wallet(self.agency_id)
        self.assertEqual((after["balance"], after["balance_on_hold"]), (before["balance"], before["balance_on_hold"]))
        self.assertEqual((float(self.held(1)), float(self.held(new["id"]))), (107378.0, 66858.0))

    def test_cancelling_one_side_frees_only_its_part(self):
        new = self.split(SALMA, AYAAN)["new_booking"]
        money.release_holds(new["id"], "cancel", None, self.ctx)
        self.assertEqual(float(self.wallet(self.agency_id)["balance_on_hold"]), 107378.0)

    def test_a_frozen_wallet_does_not_stop_the_split(self):
        self.execute("UPDATE fin_wallets SET is_frozen = 1")
        self.assertTrue(self.split(RAHIM)["record_saved"])

    def test_the_recorded_price_shows_only_the_passengers_of_each_booking(self):
        new = self.split(SALMA, AYAAN)["new_booking"]
        stays, moves = self.pricing_of(1), self.pricing_of(new["id"])
        self.assertEqual([(p["type"], p["count"]) for p in stays["breakdown"]["passengers"]], [("adult", 1), ("child", 1)])
        self.assertEqual([(p["type"], p["count"]) for p in moves["breakdown"]["passengers"]], [("adult", 1), ("infant", 1)])
        self.assertEqual(moves["breakdown"]["net_fare"], 66858.0)
        self.assertEqual((moves["breakdown"]["base"], moves["breakdown"]["taxes"]), (55000.0, 11000.0))
        for key, total in pricing()["amounts_bdt"].items():
            self.assertEqual(Decimal(stays["amounts_bdt"][key]) + Decimal(moves["amounts_bdt"][key]), Decimal(total), key)

    def test_the_new_booking_is_issued_for_its_own_price(self):
        new = self.split(SALMA, AYAAN)["new_booking"]
        self.issue(new["id"], (SALMA, AYAAN), 66858)
        wallet = self.wallet(self.agency_id)
        self.assertEqual((float(wallet["balance"]), float(wallet["balance_on_hold"])), (500000 - 66858.0, 107378.0))

    def test_the_trip_and_the_people_are_on_the_right_booking(self):
        new = self.split(RAHIM)["new_booking"]
        people = {b: [p["id"] for p in self.query("SELECT id FROM at_booking_passengers WHERE booking_id = :b ORDER BY id", b=b)]
                  for b in (1, new["id"])}
        self.assertEqual(people, {1: [2, 3, 4], new["id"]: [1]})
        leads = [p["id"] for p in self.query("SELECT id FROM at_booking_passengers WHERE is_lead = 1 ORDER BY id")]
        self.assertEqual(leads, [1, 2])
        saved = self.row("at_bookings", new["id"])
        self.assertEqual((saved["pnr_code"], saved["airline_pnr"], saved["supplier_booking_id"]),
                         ("NEW456", "NEW456", "SQ/SQ618NEW45600"))
        self.assertEqual(len(self.query("SELECT id FROM at_booking_segments WHERE booking_id = :b", b=new["id"])), 1)


class TicketedSplitTest(SplitTestCase):
    def test_a_moved_ticket_is_voided_for_all_it_was_charged(self):
        self.issue()
        new = self.split(SALMA, AYAAN)["new_booking"]
        self.assertWallet(self.agency_id, 500000 - NET)
        money.reverse_tickets(new["id"], ["T2", "T4"], False, self.ctx)
        self.assertWallet(self.agency_id, 500000 - 107378)
        money.reverse_tickets(1, ["T1", "T3"], False, self.ctx)
        self.assertWallet(self.agency_id, 500000)

    def test_the_customer_price_and_the_profit_follow_the_passengers(self):
        self.issue()
        self.execute("UPDATE at_bookings SET customer_price = :p WHERE id = 1", p=NET + 1742.36)
        new = self.split(SALMA, AYAAN)["new_booking"]["id"]

        prices = [Decimal(str(self.row("at_bookings", b)["customer_price"])) for b in (1, new)]
        self.assertEqual(Decimal("175978.36"), sum(prices))
        caller = SimpleNamespace(agency_id=self.agency_id)
        sold = {s["booking_id"]: s for s in sales.report(caller, self.now.date(), self.now.date())["sales"]}
        self.assertEqual(("107378.00", "66858.00"), (sold[1]["paid"], sold[new]["paid"]))
        self.assertEqual(prices, [Decimal(sold[b]["paid"]) + Decimal(sold[b]["profit"]) for b in (1, new)])
        self.assertTrue(all(Decimal(s["profit"]) > 0 for s in sold.values()))

    def test_a_moved_ticket_is_refunded(self):
        self.issue()
        new = self.split(SALMA)["new_booking"]
        money.refund_tickets(new["id"], ["T2"], 50000, "BDT", self.ctx)
        self.assertWallet(self.agency_id, 500000 - NET + 50000)

    def test_a_moved_ticket_is_never_charged_again(self):
        self.issue()
        new = self.split(SALMA)["new_booking"]
        self.assertEqual(money.settle_issue(new["id"], self.agency_id, 60000, "BDT", self.ctx)["status"], "already_charged")

    def test_a_moved_and_refunded_ticket_is_not_paid_back_twice(self):
        self.issue()
        money.refund_tickets(1, ["T2"], 50000, "BDT", self.ctx)
        new = self.split(SALMA)["new_booking"]
        self.assertEqual(money.reverse_tickets(new["id"], ["T2"], False, self.ctx)["status"], "already_refunded")


class RefusedSplitTest(SplitTestCase):
    def refused(self, message, *moved, error=ValueError, **kwargs):
        with self.assertRaisesRegex(error, message):
            self.split(*moved, **kwargs)
        self.assertEqual(self.count("at_bookings"), 1)

    def test_who_may_not_travel_alone(self):
        self.refused("at least one must stay", 1, 2, 3, 4)
        self.refused("no adult", NABIL)
        self.refused("lap infant", RAHIM, SALMA)

    def test_a_booking_that_is_closed_half_ticketed_or_unpaid(self):
        self.execute("UPDATE at_bookings SET status = 'CANCELLED'")
        self.refused("nothing to split", RAHIM)
        self.execute("UPDATE at_bookings SET status = 'TICKETED'")
        self.insert("at_flight_tickets", booking_id=1, passenger_id=1, ticket_number="T1", status="ISSUED", uuid="t",
                    created_at=self.now, updated_at=self.now)
        self.refused("others don't", RAHIM)
        self.execute("DELETE FROM at_flight_tickets")
        self.refused("pay later", RAHIM, snapshot={"booking_id": 1, "pay_later_unpaid": True})

    def test_the_new_pnr_must_be_free_and_only_staff_enter_it(self):
        with self.session.begin() as db:
            db.add(AtBooking(id=2, pnr="NEW456", booking_reference="SN2", contact_email="-", contact_phone="-"))
        with self.assertRaisesRegex(ValueError, "already another booking"):
            self.split(RAHIM)
        agency = SimpleNamespace(user_id="5", is_our_staff=False, is_staff=False)
        with self.assertRaises(PermissionError):
            self.split(RAHIM, new_pnr="NEW789", caller=agency)

    def test_nothing_is_half_saved_when_the_money_part_fails(self):
        with mock.patch.object(records.split_booking, "divide_holds", side_effect=RuntimeError("down")), \
                mock.patch.object(records, "write_log"):
            self.refused("nothing was changed", RAHIM)
        self.assertEqual(self.amounts(1)[2], NET)


class AirlineSplitTest(SplitTestCase):
    def ask(self, names, **answers):
        view = {"pnr": "ABC123", "passengers": [{"number": i, "type": t, "first_name": n, "last_name": "Uddin"}
                                                for i, (n, t) in enumerate(zip(names, TYPES), start=1)]}
        supplier = mock.Mock(supplier_code="TP", **{"pnr_view.return_value": view,
                                                    "split_pnr.return_value": {"new_pnr": "AIR789"}, **answers})
        with mock.patch.object(changes, "resolve_request_service", return_value=supplier):
            return supplier, self.split(RAHIM, new_pnr=None)

    def test_the_airlines_new_pnr_is_saved(self):
        _, answer = self.ask(["RAHIM MR", "SALMAMRS", "Nabil", "AYAAN"])
        self.assertEqual((answer["new_pnr"], answer["new_booking"]["pnr"], answer["record_saved"]), ("AIR789", "AIR789", True))

    def test_another_order_of_passengers_is_refused_before_the_airline_splits(self):
        with self.assertRaisesRegex(ValueError, "not the same as in our records"):
            self.ask(["SALMA", "RAHIM", "NABIL", "AYAAN"])
        self.assertEqual(self.count("at_bookings"), 1)

    def test_a_split_that_could_not_be_saved_says_so(self):
        with mock.patch.object(records, "record_split", return_value=None):
            _, answer = self.ask(NAMES)
        self.assertIn("Don't split again", answer["warning"])
