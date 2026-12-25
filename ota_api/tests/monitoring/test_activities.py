"""What the Booking Story page of the monitoring panel gets: requests, money and status, with who and which booking."""

import json
from unittest import mock

from fastapi import Body, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.helpers.finance import booking, store
from app.models.otadb.AtAuditEvent import AtAuditEvent
from app.services.monitoring import MonitoringMiddleware, activities
from tests.finance.finance_db import NET, FinanceTestCase
from tests.monitoring.test_monitoring import FakeSender

SEARCH = {"origin": "DAC", "destination": "DXB", "departure_date": "2027-01-10", "adults": 2, "children": 1}


class ActivitiesTest(FinanceTestCase):
    def setUp(self):
        super().setUp()
        self.sender = FakeSender()
        for target in ("activities.activity_sender", "reporter.sender", "middleware.sender"):
            patcher = mock.patch(f"app.services.monitoring.{target}", self.sender)
            patcher.start()
            self.addCleanup(patcher.stop)

    @property
    def sent(self):
        return [event for event in self.sender.events if "kind" in event]

    def client(self, path, work):
        app = FastAPI()
        app.add_api_route(path, work, methods=["POST"])
        app.add_middleware(MonitoringMiddleware)
        return TestClient(app, raise_server_exceptions=False)

    def test_a_search_says_what_was_searched_and_by_whom(self):
        self.client("/api/v1/flights/search", lambda body=Body(None): {"status": 200}).post(
            "/api/v1/flights/search", json=SEARCH, headers={"X-Request-Id": "r1", "X-Acting-User-Name": "Abdul%20Karim"})
        activity, = self.sent
        self.assertEqual(("request", "Search DAC-DXB 2027-01-10, 2 adults 1 child", False, 200, "Abdul Karim", "r1"),
                         tuple(activity[key] for key in ("kind", "title", "failed", "status_code", "user_name", "request_id")))

    def test_a_refusal_is_failed_with_the_answer(self):
        self.client("/api/v1/flights/ticket/issue", lambda body=Body(None): {"status": 402, "message": "Not enough balance"}).post(
            "/api/v1/flights/ticket/issue", json={"pnr": "ABCDEF"})
        activity, = self.sent
        self.assertEqual((True, 402, "ABCDEF", "Not enough balance"),
                         (activity["failed"], activity["status_code"], activity["pnr"], activity["detail"]["answer"]))

    def test_jobs_and_other_pages_are_not_requests_of_a_story(self):
        for path in ("/api/v1/flights/jobs/time-limits", "/api/v1/users/list"):
            self.client(path, lambda: {"status": 200}).post(path)
        self.assertEqual([], self.sent)

    def test_a_crash_is_failed(self):
        def crash():
            raise RuntimeError("Boom")
        self.client("/api/v1/flights/book", crash).post("/api/v1/flights/book")
        self.assertEqual([(True, 500)], [(a["failed"], a["status_code"]) for a in self.sent])

    def test_money_is_sent_once_it_is_saved(self):
        agency = self.agency(deposit=50000)
        self.supplier_account()
        number = self.booking(agency)
        booking.prepare_issue(number, acting_agency_id=agency, fare_amount=NET, fare_currency="BDT", ctx=self.ctx)
        activity, = [a for a in self.sent if a["kind"] == "money"]
        self.assertEqual(("Wallet hold: 38,620.00 BDT for ticket issue", number, agency),
                         (activity["title"], activity["booking_id"], activity["agency_id"]))

    def test_nothing_is_sent_for_what_was_rolled_back(self):
        db = store.SESSION_FACTORY()
        activities.money_moved(db, action="hold", amount=1, reason="booking", booking_id=1, agency_id=1, tier="platform", note=None)
        db.execute(text("SELECT 1"))
        db.rollback()
        db.commit()
        self.assertEqual([], self.sent)

    def test_a_status_has_no_passenger_names(self):
        activities._status_changed(None, None, AtAuditEvent(booking_id=1, event_type="PASSENGER_UPDATE", details={"changes": ["RAHIM"]}))
        self.assertEqual([], self.sent)     # not on a session, so nothing to save
        db = store.SESSION_FACTORY()
        with mock.patch.object(activities, "object_session", return_value=db):
            activities._status_changed(None, None, AtAuditEvent(
                booking_id=7, event_type="STATUS_CHANGE", old_value="CONFIRMED", new_value="EXPIRED",
                details={"pnr": "ABCDEF", "changes": ["RAHIM"]}))
        db.execute(text("SELECT 1"))
        db.commit()
        activity, = self.sent
        self.assertEqual(("Status change: CONFIRMED → EXPIRED", "ABCDEF", 7), (activity["title"], activity["pnr"], activity["booking_id"]))
        self.assertNotIn("RAHIM", json.dumps(activity))

    def test_a_new_booking_gives_its_pnr_to_the_request(self):
        def book():
            db = store.SESSION_FACTORY()
            with mock.patch.object(activities, "object_session", return_value=db):
                activities._status_changed(None, None, AtAuditEvent(booking_id=7, event_type="STATUS_CHANGE", new_value="CONFIRMED",
                                                                   details={"pnr": "ABCDEF"}))
            db.execute(text("SELECT 1"))
            db.commit()
            return {"status": 200}
        self.client("/api/v1/flights/book", book).post("/api/v1/flights/book", json={})
        request, = [a for a in self.sent if a["kind"] == "request"]
        self.assertEqual(("ABCDEF", 7), (request["pnr"], request["booking_id"]))

    def test_a_problem_in_monitoring_never_stops_the_work(self):
        db = store.SESSION_FACTORY()
        with mock.patch.object(activities, "_activity", side_effect=RuntimeError):
            activities.money_moved(db, action="hold", amount=1, reason="booking", booking_id=1, agency_id=1, tier="platform", note=None)
            self.client("/api/v1/flights/book", lambda: {"status": 200}).post("/api/v1/flights/book")
        self.assertEqual([], self.sent)
