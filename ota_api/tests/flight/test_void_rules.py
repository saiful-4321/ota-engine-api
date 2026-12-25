"""Which tickets may be voided: checked before the airline is asked."""

import unittest

from app.helpers.flight.operations import assert_voidable


def snapshot(status):
    return {"ticket_statuses": {"1571234567890": status}}


class VoidRulesTest(unittest.TestCase):
    def test_an_issued_ticket_can_be_voided(self):
        assert_voidable(snapshot("ISSUED"), "1571234567890")

    def test_a_refunded_or_voided_ticket_cannot_be_voided(self):
        for status in ("REFUNDED", "VOIDED", "refunded"):
            with self.subTest(status=status), self.assertRaises(ValueError):
                assert_voidable(snapshot(status), "1571234567890")

    def test_a_ticket_with_a_reissue_in_progress_cannot_be_voided(self):
        with self.assertRaises(ValueError):
            assert_voidable(snapshot("REISSUE_PENDING"), "1571234567890")


if __name__ == "__main__":
    unittest.main()
