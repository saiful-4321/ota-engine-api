"""The books stay right: closed months, tamper evidence, the posting queue, and one agency's whole month."""

import datetime
from unittest import mock

from app.helpers.finance import booking, hooks, integrity, journal, postings, queue
from app.helpers.finance.store import finance_transaction

from tests.finance.finance_db import GROSS, NET, FinanceTestCase


class ClosedMonthTest(FinanceTestCase):
    def test_nothing_can_be_posted_into_a_closed_month(self):
        agency_id = self.agency(deposit=1000)
        self.insert("fin_periods", period="2026-12", status="closed")
        self.assertRefused("period_closed", postings.wallet_movement, self.wallet(agency_id)["id"], 500, "Deposit", "Late",
                           "1100", "late", self.ctx)
        self.assertWallet(agency_id, 1000)   # the wallet was rolled back with the entry

        self.now = datetime.datetime(2027, 1, 1, 9)
        posted = postings.wallet_movement(self.wallet(agency_id)["id"], 500, "Deposit", "Next", "1100", "next", self.ctx)
        self.assertEqual(posted["entry_no"], "JE-2027-000001")


class TamperTest(FinanceTestCase):
    books_must_agree = False

    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=1000)
        self.agency(deposit=2000)
        self.agency(deposit=3000)
        self.assertTrue(integrity.verify()["ok"])

    def test_an_edited_amount_is_found(self):
        self.execute("UPDATE fin_journal_lines SET debit = debit * 2, credit = credit * 2 WHERE entry_id = 2")
        self.assertEqual(integrity.verify()["chain_broken"], "JE-2026-000002")

    def test_a_deleted_entry_is_found(self):
        self.execute("DELETE FROM fin_journal_lines WHERE entry_id = 2")
        self.execute("DELETE FROM fin_journal_entries WHERE id = 2")
        self.assertEqual(integrity.verify()["chain_broken"], "JE-2026-000003")

    def test_a_backdated_entry_is_found(self):
        self.execute("UPDATE fin_journal_entries SET accounting_date = '2026-01-01' WHERE id = 2")
        self.assertEqual(integrity.verify()["chain_broken"], "JE-2026-000002")

    def test_an_entry_moved_into_other_books_is_found(self):
        self.execute("UPDATE fin_journal_entries SET ledger = 'sub', ledger_agency_id = 1 WHERE id = 2")
        self.assertEqual(integrity.verify()["chain_broken"], "JE-2026-000002")

    def test_a_blanked_hash_is_found(self):
        self.execute("UPDATE fin_journal_entries SET hash = NULL WHERE id = 3")
        self.assertEqual(integrity.verify()["chain_broken"], "JE-2026-000003")

    def test_deleting_the_newest_entry_is_found(self):
        self.execute("DELETE FROM fin_journal_lines WHERE entry_id = 3")
        self.execute("DELETE FROM fin_journal_entries WHERE id = 3")
        self.assertEqual(integrity.verify()["chain_broken"], "JE-2026-000003")

    def test_entries_hashed_before_the_date_and_books_were_added_still_verify(self):
        self.rehash_the_old_way()
        self.assertIsNone(integrity.verify()["chain_broken"])

        self.execute("UPDATE fin_journal_lines SET debit = debit * 2, credit = credit * 2 WHERE entry_id = 2")
        self.assertEqual(integrity.verify()["chain_broken"], "JE-2026-000002")

    def rehash_the_old_way(self):
        """The chain as it was before 22 December 2026: lines only, without the entry's date and books."""
        prev = None
        entries = self.query("SELECT * FROM fin_journal_entries ORDER BY id")
        with finance_transaction() as store:
            lines = integrity._lines_of(store, entries[0]["id"], entries[-1]["id"])
        for e in entries:
            digest = journal.entry_hash(prev, e["entry_no"], e["idempotency_key"], e["event_type"], e["total"],
                                        lines.get(int(e["id"]), []))
            self.execute("UPDATE fin_journal_entries SET hash = :h, prev_hash = :p WHERE id = :id", h=digest, p=prev, id=e["id"])
            prev = digest

    def test_a_changed_wallet_or_supplier_balance_is_found(self):
        self.execute("UPDATE fin_wallets SET balance = 1500 WHERE payable_id = :a", a=self.agency_id)
        self.execute("UPDATE fin_supplier_accounts SET balance = 5 WHERE id = :s", s=self.supplier_account())
        report = integrity.verify()
        self.assertEqual((len(report["wallet_mismatch"]), len(report["supplier_mismatch"]), report["ok"]), (1, 1, False))


class SameKeyAtTheSameMomentTest(FinanceTestCase):
    def test_the_second_request_gets_the_first_result_not_an_error(self):
        agency_id = self.agency(deposit=1000)
        wallet_id = self.wallet(agency_id)["id"]
        first = postings.wallet_movement(wallet_id, 500, "Deposit", "Slip", "1100", "same-key", self.ctx)

        # The second request started before the first was committed, so it can't see the entry yet
        real_find, calls = journal.find, []

        def find_after_two_misses(s, key):
            calls.append(key)
            return None if len(calls) <= 2 else real_find(s, key)

        with mock.patch.object(journal, "find", side_effect=find_after_two_misses):
            second = postings.wallet_movement(wallet_id, 500, "Deposit", "Slip", "1100", "same-key", self.ctx)

        self.assertEqual(second["entry_no"], first["entry_no"])
        self.assertWallet(agency_id, 1500)


class PostingQueueTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=100000)
        self.supplier_account()
        self.booking_id = self.booking(self.agency_id)

    def item(self):
        return self.query("SELECT * FROM fin_posting_queue")[0]

    def test_a_ticket_whose_posting_failed_is_charged_by_the_retry(self):
        with mock.patch.object(booking, "settle_issue", side_effect=RuntimeError("database is busy")):
            self.assertEqual(hooks.issued(self.booking_id, self.agency_id, NET, "BDT", self.ctx)["status"], "queued")
        self.assertWallet(self.agency_id, 100000)

        self.assertEqual(queue.run_due(hooks.QUEUE_HANDLERS), {"posted": 1, "retry": 0, "failed": 0})
        self.assertWallet(self.agency_id, 100000 - NET)
        self.assertEqual((self.item()["status"], queue.run_due(hooks.QUEUE_HANDLERS)["posted"]), ("posted", 0))

    def test_retries_wait_longer_and_finally_stop(self):
        queue.enqueue("ticket_issue", "k", {"booking_id": 999, "agency_id": self.agency_id, "amount": "1", "currency": "BDT"},
                      RuntimeError("first"))
        self.assertEqual(queue.run_due(hooks.QUEUE_HANDLERS)["retry"], 1)
        self.assertEqual(queue.run_due(hooks.QUEUE_HANDLERS)["retry"], 0)   # not due yet

        for _ in range(queue.MAX_ATTEMPTS - 1):
            self.now += datetime.timedelta(hours=7)
            queue.run_due(hooks.QUEUE_HANDLERS)
        self.assertEqual((self.item()["status"], self.item()["attempts"]), ("failed", queue.MAX_ATTEMPTS))

    def test_a_supplier_timeout_is_an_unknown_outcome(self):
        import requests
        self.assertTrue(hooks.is_unknown_outcome(requests.exceptions.ReadTimeout()))
        self.assertTrue(hooks.is_unknown_outcome(RuntimeError("Request timed out")))
        self.assertFalse(hooks.is_unknown_outcome(RuntimeError("Invalid card")))


class WholeMonthTest(FinanceTestCase):
    def test_every_balance_through_one_month(self):
        agency_id = self.agency(deposit=200000)
        bsp = self.supplier_account("bsp")
        self.fee("issue", 100)
        kept, voided, refunded = (self.booking(agency_id) for _ in range(3))

        for booking_id in (kept, voided, refunded):
            booking.prepare_issue(booking_id, agency_id, NET, "BDT", self.ctx)
            hooks.issued(booking_id, agency_id, NET, "BDT", self.ctx)
        self.assertWallet(agency_id, 200000 - 3 * 38720)
        self.assertSupplierBalance(bsp, 3 * 37200)

        hooks.voided(voided, self.tickets(voided), True, self.ctx)
        self.assertWallet(agency_id, 200000 - 2 * 38720)

        self.now += datetime.timedelta(days=5)
        hooks.refunded(refunded, self.tickets(refunded), GROSS, "BDT", self.ctx)
        self.assertWallet(agency_id, 200000 - 2 * 38720 + 38000)

        owed = self.row("fin_supplier_accounts", bsp)["balance"]
        postings.supplier_event("supplier_remittance", bsp, owed, self.approval("supplier_remittance"), "BSP", self.ctx)
        self.assertSupplierBalance(bsp, 0)
        postings.wallet_movement(self.wallet(agency_id)["id"], -60000, "Withdrawal", "Out", "1100", "out", self.ctx)

        self.assertWallet(agency_id, 100560)
        self.assertEqual(self.count("fin_posting_queue"), 0)
        self.assertEqual([r["doc_no"] for r in self.query("SELECT doc_no FROM fin_documents WHERE doc_type = 'invoice'")],
                         ["INV-2026-00001", "INV-2026-00002", "INV-2026-00003"])
