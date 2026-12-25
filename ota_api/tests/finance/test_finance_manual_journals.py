"""Entries the accounts team writes itself, and their reversal."""

import json
import unittest

from app.helpers.finance import journal, manual_journals, postings

from tests.finance.finance_db import FinanceTestCase


def debit(account, amount, supplier_account_id=None):
    return {"account": account, "debit": str(amount), "credit": "0", "supplier_account_id": supplier_account_id}


def credit(account, amount, supplier_account_id=None):
    return {"account": account, "debit": "0", "credit": str(amount), "supplier_account_id": supplier_account_id}


class ManualJournalTest(FinanceTestCase):
    def draft(self, *lines, reverses=None) -> int:
        return self.insert("fin_manual_journals", uuid=f"journal-{self.count('fin_manual_journals')}", description="Correction",
                           reference="BANK-1", lines=json.dumps(lines), reverses_id=reverses)

    def post(self, draft_id, approval=True):
        approval_id = self.approval("manual_journal") if approval else None
        return postings.post_event("manual_journal", {"manual_journal_id": draft_id, "approval_request_id": approval_id}, self.ctx)

    def assertPostRefused(self, code, *lines, **options):
        before = self.accounts()
        self.assertRefused(code, self.post, self.draft(*lines, **options))
        self.assertEqual(self.accounts(), before)

    def test_money_moves_out_of_suspense_once(self):
        draft = self.draft(debit("5300", 150), credit("2900", 150))
        self.assertEqual([self.post(draft)["status"], self.post(draft)["status"]], ["posted", "already_posted"])
        self.assertAccounts({"5300": 150, "2900": -150})
        self.assertTrue(self.row("fin_manual_journals", draft)["journal_entry_id"])

    def test_paying_ait_clears_the_tax_owed(self):
        self.post(self.draft(debit("1100", 900), credit("2400", 900)))
        self.post(self.draft(debit("2400", 900), credit("1100", 900)))
        self.assertAccounts({})

    def test_it_needs_its_approval(self):
        draft = self.draft(debit("5400", 10), credit("1100", 10))
        self.assertRefused("no_approval", self.post, draft, approval=False)
        self.assertRefused("no_approval", manual_journals.post, draft, self.approval("memo_settlement"), self.ctx)
        self.assertRefused("no_approval", manual_journals.post, draft, self.approval("manual_journal", "rejected"), self.ctx)

    def test_an_unbalanced_journal_is_refused(self):
        with self.assertRaises(journal.UnbalancedEntryError):
            self.post(self.draft(debit("5400", 10), credit("1100", 9)))

    def test_accounts_with_their_own_screen_are_refused(self):
        for code in manual_journals.CLOSED_ACCOUNTS:
            with self.subTest(code=code):
                self.assertPostRefused("account_not_allowed", debit(code, 10), credit("2900", 10))

    def test_a_supplier_line_moves_that_supplier_s_balance(self):
        bsp = self.supplier_account("bsp")
        self.post(self.draft(debit("5200", 500), credit("2200", 500, bsp)))
        self.assertSupplierBalance(bsp, 500)

    def test_a_supplier_line_names_an_account_of_the_right_type(self):
        bsp = self.supplier_account("bsp")
        prepaid = self.supplier_account("prepaid", supplier_id=2, deposit=1000)
        self.assertPostRefused("no_supplier_account", debit("2200", 10), credit("2900", 10))
        self.assertPostRefused("wrong_settlement_type", debit("2200", 10, prepaid), credit("2900", 10))
        self.assertPostRefused("wrong_settlement_type", debit("1300", 10, bsp), credit("2900", 10))

    def test_a_reversal_undoes_the_entry_once(self):
        bsp = self.supplier_account("bsp")
        original = self.draft(debit("5200", 500), credit("2200", 500, bsp))
        opposite = [credit("5200", 500), debit("2200", 500, bsp)]
        self.assertPostRefused("not_posted", *opposite, reverses=original)

        self.post(original)
        reversal = self.draft(*opposite, reverses=original)
        self.post(reversal)
        self.assertAccounts({})
        self.assertSupplierBalance(bsp, 0)
        entry = self.row("fin_journal_entries", self.row("fin_manual_journals", reversal)["journal_entry_id"])
        self.assertEqual(entry["reversal_of_id"], self.row("fin_manual_journals", original)["journal_entry_id"])
        self.assertPostRefused("already_reversed", *opposite, reverses=original)

    def test_a_closed_month_is_refused(self):
        self.insert("fin_periods", period="2026-12", status="closed")
        self.assertPostRefused("period_closed", debit("5400", 10), credit("1100", 10))


if __name__ == "__main__":
    unittest.main()
