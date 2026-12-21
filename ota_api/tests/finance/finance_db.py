"""
A real (SQLite, in memory) finance database for the tests: the production code posts into it and the tests
read the balances and journal back. Every test starts empty, and ends with the books verified.
"""

import datetime
import json
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.helpers.finance import audit, integrity, postings, store
from app.helpers.finance.journal import Context
from app.helpers.finance.wallets import AGENCY_MODEL, WalletError

SCHEMA = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
ACCOUNTS = ("1100 1105 1110 1200 1210 1300 1310 1320 2100 2150 2200 2400 2900 3000 "
            "4100 4110 4200 4300 4310 4900 5100 5200 5300 5400 5900").split()
NOW = datetime.datetime(2026, 12, 16, 10, 0, 0)

# The example ticket of the finance document: airline fare 40,000, the agency pays 38,620
GROSS, NET = 40000, 38620
EARNINGS = {"total_gross": 40000, "supplier_commission": 2800, "agent_commission": 2000, "agent_markup": 500,
            "total_ait": 120}


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.0001"))


class FinanceTestCase(unittest.TestCase):
    """Database, clock and fixtures. Tests that damage the books on purpose set books_must_agree = False."""

    books_must_agree = True

    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        raw = self.engine.raw_connection()
        raw.executescript(SCHEMA)
        raw.close()
        self.now = NOW
        for patch in (mock.patch.object(store, "SESSION_FACTORY", sessionmaker(bind=self.engine)),
                      mock.patch.object(store, "local_now", lambda: self.now),
                      mock.patch("app.helpers.finance.queue.write_log"),
                      mock.patch("app.helpers.finance.paylater.write_log")):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.engine.dispose)
        self.ctx = Context(actor_id=9, channel="test")
        for code in ACCOUNTS:
            self.insert("fin_accounts", uuid=f"account-{code}", code=code, name=code, type="asset", normal_side="debit",
                        is_active=1)

    def tearDown(self):
        if self.books_must_agree:
            self.assertTrue(integrity.verify()["ok"], integrity.verify())
            self.assertEqual(self.unlogged(), [], "Money moved without an audit log row")

    def unlogged(self):
        """Journal entries and approved transactions that left no activity_log row."""
        sql = "SELECT id, uuid FROM {} AND id NOT IN (SELECT subject_id FROM activity_log WHERE subject_type = :model)"
        return (self.query(sql.format("fin_journal_entries WHERE 1 = 1"), model=audit.ENTRY_MODEL)
                + self.query(sql.format("fin_transactions WHERE status = 'approved'"), model=audit.TRANSACTION_MODEL))

    # ── Reading and writing ──────────────────────────────────────────────
    def query(self, sql, **params):
        with self.engine.begin() as db:
            return [dict(r._mapping) for r in db.execute(text(sql), params)]

    def execute(self, sql, **params):
        with self.engine.begin() as db:
            db.execute(text(sql), params)

    def insert(self, table, **values) -> int:
        columns = {c["name"] for c in self.query(f'PRAGMA table_info("{table}")')}
        values = {k: v for k, v in values.items() if k in columns}
        names = ", ".join(f'"{c}"' for c in values)
        with self.engine.begin() as db:
            return db.execute(text(f'INSERT INTO "{table}" ({names}) VALUES ({", ".join(":" + c for c in values)})'),
                              values).lastrowid

    def row(self, table, row_id):
        return self.query(f'SELECT * FROM "{table}" WHERE id = :id', id=row_id)[0]

    def count(self, table) -> int:
        return self.query(f'SELECT COUNT(*) AS n FROM "{table}"')[0]["n"]

    # ── Fixtures ─────────────────────────────────────────────────────────
    def agency(self, name="Agency", deposit=0, credit_limit=0, parent=None, tier=None) -> int:
        agency_id = self.insert("agencies", name=name, parent_agency_id=parent, is_house=0, status="active", agency_tier_id=tier)
        wallet_id = self.insert("fin_wallets", uuid=f"wallet-{agency_id}", payable_type=AGENCY_MODEL, payable_id=agency_id,
                                balance=0, balance_on_hold=0, credit_limit=credit_limit, currency_code="BDT", is_frozen=0)
        if deposit:
            postings.wallet_movement(wallet_id, deposit, "Deposit", "Opening deposit", "1100", f"deposit-{agency_id}", self.ctx)
        return agency_id

    def wallet(self, agency_id):
        return self.query("SELECT * FROM fin_wallets WHERE payable_id = :a", a=agency_id)[0]

    def supplier_account(self, settlement_type="bsp", supplier_id=1, credit_limit=0, deposit=0, **more) -> int:
        account_id = self.insert("fin_supplier_accounts", **{
            "uuid": f"supplier-{supplier_id}-{settlement_type}-{more.get('pcc')}", "supplier_id": supplier_id,
            "name": settlement_type.upper(), "settlement_type": settlement_type, "currency_code": "BDT", "balance": 0,
            "credit_limit": credit_limit, "is_active": 1, "is_default": 1, **more})
        if deposit:
            postings.supplier_event("supplier_topup", account_id, deposit, self.approval("supplier_topup"), None, self.ctx)
        return account_id

    def approval(self, action, status="approved", target=(None, None)) -> int:
        """An approval request; `target` = (model type, id) of the record it approves."""
        return self.insert("approval_requests", action=action, status=status,
                           approved_model_type=target[0], approved_model_id=target[1])

    def booking(self, agency_id, tickets=1, net=True, supplier_id=1, refund_mode="proportional", reissue_rate=0,
                departure_days=30, fare=GROSS) -> int:
        """A booking with issued tickets T{booking}-1, T{booking}-2 … `net`: charged the net fare (live pricing)."""
        booking_id = self.insert("at_bookings", agency_id=agency_id, supplier_id=supplier_id)
        self.execute("UPDATE at_bookings SET pnr_code = :p WHERE id = :id", p=f"PNR{booking_id}", id=booking_id)
        self.insert("at_booking_segments", booking_id=booking_id,
                    departure_datetime=self.now + datetime.timedelta(days=departure_days))
        for n in range(1, tickets + 1):
            passenger = self.insert("at_booking_passengers", booking_id=booking_id)
            self.ticket(booking_id, f"T{booking_id}-{n}", passenger, fare / tickets)
        pricing = {"charged": "net" if net else "gross", "amounts_bdt": EARNINGS, "reissue_commission_rate": reissue_rate,
                   "policies": {"refund_commission_mode": refund_mode}}
        self.insert("at_pricing_snapshots", booking_id=booking_id, snapshot_type="booking",
                    metadata=json.dumps({"pricing": pricing}))
        return booking_id

    def ticket(self, booking_id, number, passenger_id=None, fare=GROSS, replaces=None) -> int:
        return self.insert("at_flight_tickets", booking_id=booking_id, ticket_number=number, passenger_id=passenger_id,
                           total_amount=fare, original_ticket_id=replaces, status="ISSUED")

    def tickets(self, booking_id):
        return [t["ticket_number"] for t in
                self.query("SELECT ticket_number FROM at_flight_tickets WHERE booking_id = :b ORDER BY id", b=booking_id)]

    def fee(self, event, value, fee_type="flat", basis="per_ticket", **more) -> int:
        return self.insert("fin_fee_schedules", **{
            "uuid": f"fee-{self.count('fin_fee_schedules')}", "event": event, "name": f"{event} fee", "fee_type": fee_type,
            "value": value, "basis": basis, "min_amount": 0, "version": 1, "is_active": 1, **more})

    def credit_rules(self, **rules) -> int:
        return self.insert("fin_credit_tiers", **{"name": "Default", "pay_later_enabled": 1, "pay_later_void_mode": 1,
                                                  "pay_later_refund_mode": 1, **rules})

    # ── Checks ───────────────────────────────────────────────────────────
    def accounts(self, ledger="platform"):
        """Debits − credits per account, leaving out the ones at zero."""
        rows = self.query("SELECT a.code, SUM(l.debit) - SUM(l.credit) AS net FROM fin_journal_lines l "
                          "JOIN fin_accounts a ON a.id = l.account_id JOIN fin_journal_entries e ON e.id = l.entry_id "
                          "WHERE e.ledger = :lg GROUP BY a.code", lg=ledger)
        return {r["code"]: money(r["net"]) for r in rows if money(r["net"])}

    def assertAccounts(self, expected, ledger="platform"):
        self.assertEqual(self.accounts(ledger), {code: money(v) for code, v in expected.items() if v})

    def assertWallet(self, agency_id, balance, on_hold=0):
        wallet = self.wallet(agency_id)
        self.assertEqual((money(wallet["balance"]), money(wallet["balance_on_hold"])), (money(balance), money(on_hold)))

    def assertSupplierBalance(self, account_id, balance):
        self.assertEqual(money(self.row("fin_supplier_accounts", account_id)["balance"]), money(balance))

    def assertRefused(self, code, fn, *args, **kwargs):
        with self.assertRaises(WalletError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
