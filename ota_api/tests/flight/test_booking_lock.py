"""One job at a time per PNR, and nothing on top of a ticket request that is still being checked."""

import unittest
from types import SimpleNamespace
from unittest import mock

from app.helpers.flight import booking_lock, changes, operations
from app.helpers.flight.booking_lock import one_at_a_time
from app.helpers.flight.responses import error_response
from app.utils.flight.errors import BookingBusyError

CALLER = SimpleNamespace(user_id="1")


class FakeRedis:
    def __init__(self):
        self.keys = {}

    def set_if_absent(self, key, value, seconds):
        return key not in self.keys and not self.keys.update({key: value})

    def delete_key(self, key):
        self.keys.pop(key, None)


class LockTestCase(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        patcher = mock.patch.object(booking_lock, "redis_helper", self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)


class OneAtATimeTest(LockTestCase):
    def test_a_second_click_is_refused_while_the_first_runs(self):
        calls = []

        @one_at_a_time
        def issue(request):
            calls.append(request.pnr)
            with self.assertRaises(BookingBusyError):
                issue(SimpleNamespace(pnr=" abc123"))       # the second click, while the airline is answering
            return "ticket"

        self.assertEqual(issue(SimpleNamespace(pnr="ABC123")), "ticket")
        self.assertEqual(calls, ["ABC123"])

    def test_another_booking_is_not_held_up(self):
        inner = one_at_a_time(lambda request: "ok")
        outer = one_at_a_time(lambda request: inner(SimpleNamespace(pnr="XYZ789")))
        self.assertEqual(outer(SimpleNamespace(pnr="ABC123")), "ok")

    def test_the_lock_ends_with_the_job_even_when_it_fails(self):
        with self.assertRaises(ZeroDivisionError):
            one_at_a_time(lambda request: 1 / 0)(SimpleNamespace(pnr="ABC123"))
        self.assertEqual(self.redis.keys, {})

    def test_every_job_that_changes_a_booking_takes_the_lock(self):
        self.redis.keys[booking_lock.LOCK_KEY.format(pnr="ABC123")] = 1
        request = SimpleNamespace(pnr="ABC123")
        for job in (operations.issue_ticket, operations.cancel_pnr, operations.void_ticket, operations.refund_ticket,
                    changes.update_passengers, changes.cancel_segments, changes.split_pnr):
            with self.subTest(job.__name__), self.assertRaises(BookingBusyError):
                job(request, None, CALLER)
        with self.assertRaises(BookingBusyError):
            operations.exchange_ticket(request, CALLER)

    def test_the_agent_gets_a_conflict_with_a_clear_message(self):
        answer = error_response(BookingBusyError("Wait for it to finish."), "issue")
        self.assertEqual(answer.status_code, 409)
        self.assertIn(b'"error_code":"BOOKING_BUSY"', answer.body)
        self.assertIn(b'"user_message":"Wait for it to finish."', answer.body)


class StillCheckingTest(LockTestCase):
    def test_the_supplier_is_not_asked_while_a_result_is_open(self):
        supplier = mock.Mock()
        for module, jobs in ((operations, (operations.issue_ticket, operations.cancel_pnr)),
                             (changes, (changes.update_passengers, changes.cancel_segments, changes.split_pnr))):
            for job in jobs:
                with self.subTest(job.__name__), \
                        mock.patch.object(booking_lock.outcomes, "is_open", return_value=True), \
                        mock.patch.object(module, "_booking", return_value={"booking_id": 7}), \
                        mock.patch.object(module, "resolve_request_service", supplier), \
                        self.assertRaisesRegex(BookingBusyError, "still being checked with the airline"):
                    job(SimpleNamespace(pnr="ABC123"), None, CALLER)
        supplier.assert_not_called()


if __name__ == "__main__":
    unittest.main()
