"""Our own bank, cash and mobile accounts: each one's balance, and money that must name one."""

import json

from app.helpers.finance import integrity, limits, postings
from tests.finance.finance_db import FinanceTestCase, money


class BankAccountTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=1000)   # before any account was set up: not assigned
        self.bank, self.bkash = (self.insert("fin_bank_accounts", uuid=name, name=name, type=kind, is_active=1)
                                 for name, kind in (("City Bank", "bank"), ("bKash", "mfs")))

    def balances(self):
        return {r["bank_account_id"]: money(r["net"]) for r in self.query(
            "SELECT l.bank_account_id, SUM(l.debit) - SUM(l.credit) AS net FROM fin_journal_lines l "
            "JOIN fin_accounts a ON a.id = l.account_id WHERE a.code = '1100' GROUP BY l.bank_account_id")}

    def request(self, tx_type, amount, **meta) -> int:
        return self.insert("fin_transactions", uuid=f"tx-{self.count('fin_transactions')}", type=tx_type, status="pending",
                           wallet_id=self.wallet(self.agency_id)["id"], amount=amount, balance_after=0, maker_id=1,
                           description=tx_type, meta=json.dumps(meta))

    def approve(self, *args, **meta):
        return postings.approve_transaction(self.request(*args, **meta), 2, None, self.ctx)

    def manual(self, *lines, reverses=None) -> int:
        draft = self.insert("fin_manual_journals", uuid=f"manual-{self.count('fin_manual_journals')}", description="Entry",
                            lines=json.dumps(lines), reverses_id=reverses)
        postings.post_event("manual_journal", {"manual_journal_id": draft,
                                               "approval_request_id": self.approval("manual_journal")}, self.ctx)
        return draft

    def test_each_account_has_its_own_balance(self):
        self.approve("Deposit", 5000, bank_account_id=self.bank)
        self.approve("Deposit", 2000, bank_account_id=self.bkash)
        self.approve("Withdrawal", -500, bank_account_id=self.bank)
        self.assertEqual(self.balances(), {None: money(1000), self.bank: money(4500), self.bkash: money(2000)})

    def test_a_charge_is_ours_and_the_agency_gets_the_whole_deposit(self):
        self.approve("Deposit", 1000, bank_account_id=self.bkash, charge="18.50")
        self.assertWallet(self.agency_id, 2000)
        self.assertEqual(self.balances()[self.bkash], money("981.50"))
        self.assertAccounts({"1100": "1981.50", "5300": "18.50", "2100": -2000})
        self.assertRefused("bad_charge", self.approve, "Deposit", 100, bank_account_id=self.bkash, charge="100")

    def test_money_must_name_an_account_in_use(self):
        closed = self.insert("fin_bank_accounts", uuid="old", name="Old", type="bank", is_active=0)
        self.assertRefused("no_bank_account", self.approve, "Deposit", 500)
        self.assertRefused("bad_bank_account", self.approve, "Deposit", 500, bank_account_id=closed)
        self.assertRefused("bad_bank_account", self.approve, "Deposit", 500, bank_account_id=999)
        self.approve("Adjustment", 500)   # no bank in it
        self.assertWallet(self.agency_id, 1500)

    def test_supplier_payments_name_the_account(self):
        supplier = self.supplier_account("bsp")
        pay = lambda event, **data: postings.post_event(event, {"supplier_account_id": supplier, "amount": "300",
                                                                "approval_request_id": self.approval(event), **data}, self.ctx)
        self.assertRefused("no_bank_account", pay, "supplier_remittance")
        pay("supplier_remittance", bank_account_id=self.bank)
        pay("incentive_accrual")
        pay("incentive_received", bank_account_id=self.bkash)
        self.assertEqual(self.balances(), {None: money(1000), self.bank: money(-300), self.bkash: money(300)})

    def test_a_cleared_cheque_goes_into_the_account(self):
        cheque = self.insert("fin_limit_requests", uuid="lr", number="LR-1", agency_id=self.agency_id,
                             wallet_id=self.wallet(self.agency_id)["id"], type="deposit_in_clearing", requested_amount=800,
                             method="cheque", reference="CHQ-1", status="submitted")
        limits.deposit_clearing_credit(cheque, self.approval("deposit_clearing_request", target=(limits.REQUEST_MODEL, cheque)), 400, self.ctx)
        self.assertRefused("no_bank_account", limits.deposit_cleared, cheque, self.ctx)
        limits.deposit_cleared(cheque, self.ctx, self.bank)
        self.assertEqual(self.balances()[self.bank], money(800))

    def test_a_transfer_between_our_accounts_and_its_reversal(self):
        out, into = ({"account": "1100", "debit": d, "credit": c, "bank_account_id": a}
                     for d, c, a in (("0", "700", self.bkash), ("700", "0", self.bank)))
        transfer = self.manual(into, out)
        self.assertEqual((self.balances()[self.bank], self.balances()[self.bkash]), (money(700), money(-700)))

        # A reversal still works after the account was closed
        self.execute("UPDATE fin_bank_accounts SET is_active = 0")
        self.manual({**into, "debit": "0", "credit": "700"}, {**out, "debit": "700", "credit": "0"}, reverses=transfer)
        self.assertEqual((self.balances()[self.bank], self.balances()[self.bkash]), (money(0), money(0)))

    def test_old_money_can_be_given_its_account(self):
        self.manual({"account": "1100", "debit": "1000", "credit": "0", "bank_account_id": self.bank},
                    {"account": "1100", "debit": "0", "credit": "1000"})
        self.assertEqual(self.balances(), {None: money(0), self.bank: money(1000)})
        self.assertRefused("no_bank_account", self.manual, {"account": "5400", "debit": "10", "credit": "0"},
                           {"account": "1100", "debit": "0", "credit": "10"})

    def test_changing_the_account_of_a_line_breaks_the_chain(self):
        self.books_must_agree = False
        entry = self.approve("Deposit", 500, bank_account_id=self.bank)["entry_no"]
        self.assertTrue(integrity.verify()["ok"])
        self.execute("UPDATE fin_journal_lines SET bank_account_id = :b WHERE bank_account_id = :a", a=self.bank, b=self.bkash)
        self.assertEqual(integrity.verify()["chain_broken"], entry)
