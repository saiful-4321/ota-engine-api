"""Every money event leaves an audit log row: who, what, from where. No money moves without it."""

import json
from unittest import mock

from app.helpers.finance import audit, booking, postings
from app.helpers.finance.journal import Context
from tests.finance.finance_db import NET, FinanceTestCase


class AuditLogTest(FinanceTestCase):
    def logs(self, subject_type, subject_id=None):
        rows = [r for r in self.query("SELECT * FROM activity_log ORDER BY id") if r["subject_type"] == subject_type
                and subject_id in (None, r["subject_id"])]
        return [{**r, "properties": json.loads(r["properties"])} for r in rows]

    def test_an_issued_and_refunded_ticket_is_logged_with_who_did_it(self):
        agency_id = self.agency(deposit=100000)
        last = self.query("SELECT MAX(id) AS id FROM activity_log")[0]["id"]
        agent = Context(actor_id=77, acting_agency_id=agency_id, channel="agent_portal", request_id="req-1")

        booking_id = self.booking(agency_id)
        booking.settle_issue(booking_id, agency_id, NET, "BDT", agent)
        booking.refund_tickets(booking_id, self.tickets(booking_id), NET, "BDT", agent)

        logs = self.query("SELECT * FROM activity_log WHERE id > :last", last=last)
        self.assertGreaterEqual(len(logs), 4)   # a transaction and a journal entry for each
        for log in logs:
            self.assertEqual((log["causer_type"], log["causer_id"]), (audit.USER_MODEL, 77))
            self.assertEqual(json.loads(log["properties"])["agent"],
                             {"channel": "agent_portal", "acting_agency_id": agency_id, "request_id": "req-1"})

    def test_an_approval_is_logged_as_a_change_by_the_checker(self):
        agency_id = self.agency(deposit=1000)
        request = self.insert("fin_transactions", uuid="tx-1", wallet_id=self.wallet(agency_id)["id"], type="Deposit",
                              status="pending", amount=500, balance_after=0, maker_id=1, description="Deposit")

        postings.approve_transaction(request, 2, "Slip checked", self.ctx)

        log, = self.logs(audit.TRANSACTION_MODEL, request)
        self.assertEqual((log["log_name"], log["causer_id"]), (audit.UPDATED, 2))
        changes = log["properties"]["data"]
        self.assertEqual(changes["status"], {"old": "pending", "new": "approved"})
        self.assertEqual(changes["balance_after"]["new"], "1500.0000")
        self.assertEqual(changes["note"]["new"], "Slip checked")

    def test_a_hold_is_logged_too(self):
        wallet_id = self.wallet(self.agency(deposit=1000))["id"]
        hold = postings.hold_place(wallet_id, 400, "Check", None, self.ctx)["hold_id"]
        postings.hold_release(hold, False, self.ctx)

        logs = self.logs(audit.TRANSACTION_MODEL)[-2:]
        self.assertEqual([(r["causer_id"], r["properties"]["data"]["type"]) for r in logs], [(9, "Hold"), (9, "Release")])

    def test_money_does_not_move_when_the_log_cannot_be_written(self):
        agency_id = self.agency(deposit=1000)
        with mock.patch.object(audit, "record", side_effect=RuntimeError("no log")), self.assertRaises(RuntimeError):
            postings.wallet_movement(self.wallet(agency_id)["id"], 500, "Deposit", "Deposit", "1100", "key-1", self.ctx)

        self.assertWallet(agency_id, 1000)
