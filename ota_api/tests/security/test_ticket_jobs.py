"""
Who may issue, void, refund or reissue a booking: an agency user needs the agency's right and the permission of
their own role, our staff don't.
"""

import unittest

from app.helpers.flight.access import Caller, authorize_job

RIGHTS = {"can_self_issue": 1, "can_self_void": 1, "can_self_refund": 1, "can_self_reissue": 1}
NO_RIGHTS = {"can_self_issue": 0, "can_self_void": 0, "can_self_refund": 0, "can_self_reissue": 0}


class Agencies:
    """The agencies table and the user's permissions, in memory."""

    def __init__(self, *rows, permissions=("flight-ticket-issue", "flight-ticket-void", "flight-refund", "flight-reissue")):
        self.rows = {row["id"]: row for row in rows}
        self.permissions = permissions

    def agency(self, agency_id):
        return self.rows.get(agency_id)

    def has_permission(self, user_id, permission):
        return permission in self.permissions


def agency(agency_id, **rights):
    return {"id": agency_id, "parent_agency_id": None, "is_house": 0, "status": "Active", **NO_RIGHTS, **rights}


AGENT = Caller(user_id="7", ids=frozenset({"7"}), agency_id=5, agency_active=True, agency_ids=frozenset({5}))
STAFF = Caller(user_id="1", ids=frozenset({"1"}), is_our_staff=True)
BACKGROUND = Caller(user_id=None, ids=frozenset(), is_background=True)
BOOKING = {"agency_id": 5}


class TicketJobTest(unittest.TestCase):
    def check(self, caller, job, *rows):
        authorize_job(caller, BOOKING, job, Agencies(*rows))

    def test_an_agency_with_the_right_does_the_job_itself(self):
        for job in ("issue", "void", "refund", "reissue"):
            self.check(AGENT, job, agency(5, **RIGHTS))

    def test_an_agency_without_the_right_must_ask(self):
        for job in ("issue", "void", "refund", "reissue"):
            with self.assertRaisesRegex(PermissionError, "sends a request"):
                self.check(AGENT, job, agency(5, can_self_issue=1) if job != "issue" else agency(5))

    def test_a_user_whose_role_may_not_do_the_job_is_refused(self):
        directory = Agencies(agency(5, **RIGHTS), permissions=("flight-ticket-void",))
        authorize_job(AGENT, BOOKING, "void", directory)
        with self.assertRaisesRegex(PermissionError, "Your role may not refund"):
            authorize_job(AGENT, BOOKING, "refund", directory)

    def test_our_staff_do_any_job_for_an_agency_without_rights(self):
        for job in ("issue", "void", "refund", "reissue"):
            self.check(STAFF, job, agency(5))

    def test_background_jobs_and_bookings_without_an_agency_pass(self):
        self.check(BACKGROUND, "void", agency(5))
        authorize_job(AGENT, {"agency_id": None}, "issue", Agencies())


if __name__ == "__main__":
    unittest.main()
