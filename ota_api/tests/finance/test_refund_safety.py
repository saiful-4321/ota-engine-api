"""One airline refund is paid once, and every taka the airline returns is in the books."""

import json

from app.helpers.finance import booking, integrity, offline, postings, queue

from tests.finance.finance_db import EARNINGS, GROSS, NET, FinanceTestCase

DEPOSIT = 200000


class RefundSafetyTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.agency_id = self.agency(deposit=DEPOSIT)
        self.bsp = self.supplier_account("bsp")
        self.booking_id = self.booking(self.agency_id, tickets=2)
        for row in self.query("SELECT id FROM at_flight_tickets WHERE booking_id = :b", b=self.booking_id):
            self.execute("UPDATE at_flight_tickets SET ticket_number = :n WHERE id = :id",
                         n=f"157{row['id']:010d}", id=row["id"])
        self.first, self.second = self.tickets(self.booking_id)
        both = {name: amount * 2 for name, amount in EARNINGS.items()}
        self.execute("UPDATE at_pricing_snapshots SET metadata = :m WHERE booking_id = :b", b=self.booking_id,
                     m=json.dumps({"pricing": {"charged": "net", "amounts_bdt": both}}))
        booking.settle_issue(self.booking_id, self.agency_id, NET * 2, "BDT", self.ctx)
        self.execute("UPDATE at_bookings SET status = 'TICKETED'")
        self.paid = DEPOSIT - NET * 2

    def refund(self, amount, *numbers, reference=None):
        return booking.refund_tickets(self.booking_id, numbers or [self.first], amount, "BDT", self.ctx,
                                      reference=reference)

    def offline_refund(self, amount, *numbers, reference="RF-1", **data):
        entry_id = self.insert("fin_offline_entries", uuid=f"offline-{self.count('fin_offline_entries')}", kind="refund",
                               agency_id=self.agency_id, supplier_id=1, booking_id=self.booking_id, reference=reference,
                               data=json.dumps({"tickets": list(numbers or [self.first]), "amount": amount, **data}))
        approval_id = self.approval(offline.EVENT, target=(offline.MODEL, entry_id))
        return postings.post_event(offline.EVENT, {"offline_entry_id": entry_id, "approval_request_id": approval_id},
                                   self.ctx)

    # ── Paid once ────────────────────────────────────────────────────────
    def test_an_online_refund_typed_again_offline_is_refused(self):
        self.refund(20000)
        self.assertRefused("refunded_before", self.offline_refund, 20000)
        self.assertWallet(self.agency_id, self.paid + 19000)

    def test_a_later_tax_refund_is_paid_when_staff_say_it_is_a_further_one(self):
        self.refund(35000)
        self.offline_refund(5000, reference="RF-2", further_refund=True)
        self.assertWallet(self.agency_id, self.paid + 38000)

    def test_a_reference_typed_differently_is_the_same_refund(self):
        self.offline_refund(20000, reference="RF-1")
        for same in ("rf 1", "RF1", " RF-1 "):
            self.assertRefused("already_posted", self.offline_refund, 20000, reference=same, further_refund=True)
        self.assertWallet(self.agency_id, self.paid + 19000)

    def test_a_reference_used_for_two_tickets_is_not_paid_again_for_one(self):
        self.offline_refund(20000, self.first, self.second)
        self.assertRefused("already_posted", self.offline_refund, 10000, self.first, further_refund=True)

    def test_a_refund_waiting_to_be_posted_is_not_paid_offline_as_well(self):
        queue.enqueue("refund", f"refund:{self.booking_id}:{self.first}", {"tickets": [self.first]}, "db down",
                      booking_id=self.booking_id)
        self.assertRefused("refund_waiting", self.offline_refund, 20000)
        self.offline_refund(20000, self.second)

    # ── Nothing gets lost ────────────────────────────────────────────────
    def test_money_above_what_the_agency_paid_waits_for_finance(self):
        result = self.refund(45000)
        self.assertWallet(self.agency_id, self.paid + NET)
        self.assertEqual(float(result["to_review"]), 4380)
        self.assertEqual(float(self.accounts()["2900"]), -4380)
        self.assertTrue(integrity.verify()["ok"])

    def test_a_refund_after_everything_was_returned_waits_for_finance(self):
        self.refund(GROSS, reference="RF-1")
        left = NET - 38000
        self.refund(3000, reference="RF-2")
        self.assertWallet(self.agency_id, self.paid + NET)
        self.assertEqual(float(self.accounts()["2900"]), -(3000 - left))

    # ── Taxes ────────────────────────────────────────────────────────────
    def know_the_taxes(self):
        self.execute("UPDATE at_flight_tickets SET total_amount = 40000, tax_amount = 5000")

    def test_no_commission_is_taken_back_from_taxes(self):
        self.know_the_taxes()
        self.offline_refund(5000, tax=5000)
        self.assertWallet(self.agency_id, self.paid + 5000)

    def test_the_commission_follows_the_fare_that_came_back(self):
        self.know_the_taxes()
        self.offline_refund(22500, tax=5000)            # half of the 35,000 fare, and all the taxes
        self.assertWallet(self.agency_id, self.paid + 21500)

    def test_fare_and_taxes_apart_end_like_both_together(self):
        self.know_the_taxes()
        self.offline_refund(35000, tax=0)
        self.offline_refund(5000, tax=5000, reference="RF-2", further_refund=True)
        self.assertWallet(self.agency_id, self.paid + 38000)

    def test_the_tax_part_is_never_more_than_the_refund(self):
        self.assertRefused("tax_too_high", self.offline_refund, 4000, tax=5000)

    def test_the_credit_note_shows_how_the_amount_came_about(self):
        self.know_the_taxes()
        self.offline_refund(22500, tax=5000)
        note = self.query("SELECT total, lines FROM fin_documents WHERE doc_type = 'credit_note'")[0]
        lines = {line["item"]: float(line["amount"]) for line in json.loads(note["lines"])}
        self.assertEqual(lines, {"Fare from the airline": 17500, "Taxes from the airline": 5000,
                                 "Commission taken back": -1000})
        self.assertEqual(sum(lines.values()), float(note["total"]))

    # ── The airline cancelled the flight ─────────────────────────────────
    def refund_fee(self, amount):
        self.insert("fin_fee_schedules", uuid="fee-1", name="Refund fee", event="refund", fee_type="flat", value=amount, is_active=1)

    def test_our_markup_goes_back_and_no_fee_is_taken_when_the_airline_cancelled(self):
        self.refund_fee(300)
        self.offline_refund(GROSS, airline_cancelled=True)
        self.assertWallet(self.agency_id, self.paid + 38500)            # all but the 120 AIT
        self.offline_refund(GROSS, self.second, reference="RF-2")       # the passenger's own wish
        self.assertWallet(self.agency_id, self.paid + 38500 + 38000 - 300)
        self.assertEqual(float(self.accounts()["4200"]), -500)          # the second ticket's markup stays ours
        self.assertTrue(integrity.verify()["ok"])

    def test_half_a_refund_returns_half_the_markup_and_the_rest_later(self):
        self.offline_refund(GROSS / 2, airline_cancelled=True)
        self.assertWallet(self.agency_id, self.paid + 19000 + 250)
        self.offline_refund(GROSS / 2, reference="RF-2", further_refund=True, airline_cancelled=True)
        self.assertWallet(self.agency_id, self.paid + 38500)

    def test_the_agency_never_gets_more_than_it_paid_also_with_the_markup(self):
        self.offline_refund(45000, airline_cancelled=True)
        self.assertWallet(self.agency_id, self.paid + NET)
        self.assertEqual(float(self.accounts()["4200"]), -1000)         # the airline's money covered it: no markup used
        self.assertTrue(integrity.verify()["ok"])

    def test_the_record_and_the_credit_note_name_it(self):
        self.offline_refund(GROSS, airline_cancelled=True)
        self.offline_refund(GROSS, self.second, reference="RF-2")
        self.assertEqual([r["refund_type"] for r in self.query("SELECT refund_type FROM at_refunds ORDER BY id")],
                         ["INVOLUNTARY", "VOLUNTARY"])
        note = self.query("SELECT total, lines FROM fin_documents WHERE doc_type = 'credit_note' ORDER BY id")[0]
        lines = {line["item"]: float(line["amount"]) for line in json.loads(note["lines"])}
        self.assertEqual(lines["Service charge returned"], 500)
        self.assertEqual(sum(lines.values()), float(note["total"]))

    # ── Our records after an offline entry ───────────────────────────────
    def booking_status(self):
        return self.row("at_bookings", self.booking_id)["status"]

    def test_the_booking_is_refunded_with_its_last_ticket(self):
        self.offline_refund(20000, self.first)
        self.assertEqual(self.booking_status(), "PARTIAL_REFUNDED")
        self.offline_refund(20000, self.second, reference="RF-2")
        self.assertEqual(self.booking_status(), "REFUNDED")

    def test_an_offline_refund_is_kept_like_an_online_one(self):
        self.offline_refund(22500, tax=5000, airline_kept=17500)
        refund, item = self.query("SELECT * FROM at_refunds")[0], self.query("SELECT * FROM at_refund_items")[0]
        self.assertEqual((refund["supplier_reference"], refund["status"]), ("RF-1", "COMPLETED"))
        self.assertEqual([float(item[c]) for c in ("refund_amount", "tax_refund_amount", "penalty_amount")],
                         [22500, 5000, 17500])
        self.assertEqual(self.query("SELECT event_type FROM at_audit_events")[0]["event_type"], "REFUND")

    def offline_void(self, *numbers):
        entry_id = self.insert("fin_offline_entries", uuid=f"offline-{self.count('fin_offline_entries')}", kind="void",
                               agency_id=self.agency_id, supplier_id=1, booking_id=self.booking_id,
                               data=json.dumps({"tickets": list(numbers)}))
        approval_id = self.approval(offline.EVENT, target=(offline.MODEL, entry_id))
        return postings.post_event(offline.EVENT, {"offline_entry_id": entry_id, "approval_request_id": approval_id},
                                   self.ctx)

    def test_an_offline_void_gives_everything_back(self):
        self.offline_void(self.first)
        self.assertWallet(self.agency_id, self.paid + NET)
        self.assertEqual(self.booking_status(), "TICKETED")
        self.offline_void(self.second)
        self.assertWallet(self.agency_id, DEPOSIT)
        self.assertEqual(self.booking_status(), "VOIDED")

    def test_a_refunded_ticket_is_not_voided_as_well(self):
        self.offline_refund(20000, self.first)
        self.assertRefused("wrong_ticket", self.offline_void, self.first)
