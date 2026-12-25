"""Errors sent to the monitoring panel: what is collected, what is hidden, and what happens when the panel is down."""

import glob
import json
import logging
import os
import tempfile
import time
import unittest
from unittest import mock

import requests
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.helpers.common import write_log
from app.helpers.flight.responses import handle_errors
from app.services.monitoring import MonitoringMiddleware, RootLogHandler, capture_log
from app.services.monitoring import reporter
from app.services.monitoring.middleware import Answer
from app.services.monitoring.sender import ErrorSender
from app.utils.flight.errors import SupplierError


class FakeSender:
    enabled = True

    def __init__(self):
        self.events = []

    def send(self, events):
        self.events += json.loads(json.dumps(events))       # must be plain JSON


def make_app() -> FastAPI:
    app = FastAPI()

    @app.post("/supplier")
    @handle_errors
    def supplier(request: Request, body: dict):
        write_log("Sabre ticketing error: POST /x | 500 | NO FARE", source="sabre_service", type="error")
        raise SupplierError("Ticketing failed. HTTP 500")

    @app.post("/crash")
    def crash():
        raise RuntimeError("Boom")

    @app.get("/quiet")
    def quiet():
        return {"status": 500, "message": "Broken inside", "data": None}

    @app.get("/refused")
    @handle_errors
    def refused():
        raise ValueError("PNR is needed")

    app.add_middleware(MonitoringMiddleware)
    return app


class ReporterTest(unittest.TestCase):
    def setUp(self):
        self.sender = FakeSender()
        for target in ("app.services.monitoring.reporter.sender", "app.services.monitoring.middleware.sender"):
            patcher = mock.patch(target, self.sender)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(make_app(), raise_server_exceptions=False)

    def test_a_supplier_failure_is_one_error_with_its_details(self):
        answer = self.client.post("/supplier", json={"pnr": "ABCDEF", "token": "abc123", "passengers": [{"passport_number": "A1"}]},
                                  headers={"X-Request-Id": "req-1", "X-Acting-User-Id": "5", "X-Acting-User-Name": "Abdul%20Karim"})
        self.assertEqual(502, answer.status_code)

        self.assertEqual(1, len(self.sender.events))
        event = self.sender.events[0]
        self.assertEqual(("error", "supplier", "Ticketing failed. HTTP 500"), (event["level"], event["category"], event["message"]))
        self.assertEqual(("req-1", "5", "Abdul Karim", "ABCDEF", 502, "/supplier"),
                         tuple(event[key] for key in ("request_id", "user_id", "user_name", "pnr", "status_code", "path")))
        self.assertIn("NO FARE", event["context"]["supplier_log"])
        self.assertEqual("error", json.loads(event["response"])["status"])
        self.assertEqual("****", event["context"]["input"]["token"])
        self.assertEqual("****", event["context"]["input"]["passengers"][0]["passport_number"])
        self.assertEqual("supplier", event["function"])
        self.assertTrue(event["file"].startswith("tests/monitoring/"))

    def test_an_uncaught_exception_is_sent(self):
        self.assertEqual(500, self.client.post("/crash").status_code)
        self.assertEqual(["Boom"], [event["message"] for event in self.sender.events])
        self.assertEqual("builtins.RuntimeError", self.sender.events[0]["exception_class"])

    def test_a_failure_nobody_logged_is_sent(self):
        self.client.get("/quiet")
        self.assertIn("Broken inside", self.sender.events[0]["message"])

    def test_our_own_refusals_are_notices_with_the_answer(self):
        self.assertEqual(400, self.client.get("/refused").status_code)
        event = self.sender.events[0]
        self.assertEqual(("notice", "PNR is needed", 400), (event["level"], event["message"], event["status_code"]))
        self.assertIn("PNR is needed", event["response"])

    def test_a_refused_form_names_the_fields(self):
        answer = Answer()
        answer.add({"type": "http.response.start", "status": 422})
        answer.add({"type": "http.response.body", "body": b'{"message": "Validation failed", "errors": {"pnr": ["field required"]}}'})
        self.assertEqual("Validation failed (pnr field required)", answer.message)

    def test_query_values_are_never_sent(self):
        write_log("Duplicate key [SQL: INSERT INTO users] [parameters: ('karim', '$2b$12$abc')]", source="users")
        self.assertNotIn("$2b$12", json.dumps(self.sender.events))

    def test_a_database_error_is_sent_without_the_values(self):
        capture_log(IntegrityError("INSERT INTO users VALUES (%s)", ("Rahim",), Exception("Duplicate key")), "users")
        event = self.sender.events[0]
        self.assertEqual(("database", "Duplicate key"), (event["category"], event["message"]))
        self.assertIn("INSERT INTO users", event["context"]["sql"])

    def test_every_level_is_sent_but_not_the_noise_of_libraries(self):
        logger = logging.getLogger("monitoring-test")
        logger.propagate = False
        logger.addHandler(RootLogHandler())
        logger.error("Cache lost")
        logger.warning("slow")
        logger.info("another library at work")
        write_log("Scan finished", source="x", type="info")
        write_log("not sent", source="x", type="debug")
        self.assertEqual([("error", "Cache lost"), ("warning", "slow"), ("info", "Scan finished")],
                         [(event["level"], event["message"]) for event in self.sender.events])

    def test_monitoring_never_raises(self):
        with mock.patch.object(reporter, "_event", side_effect=RuntimeError):
            capture_log("anything")


class SenderTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.sender = ErrorSender("http://panel.test/", "T", os.path.join(folder.name, "waiting.log"))

    def waiting(self):
        with open(self.sender.waiting_file) as file:
            return [json.loads(line)["n"] for line in file]

    def test_errors_wait_while_the_panel_is_down_and_go_later(self):
        with mock.patch("app.services.monitoring.sender.requests.post", side_effect=requests.ConnectionError) as post:
            self.sender.deliver([{"n": 1}])
            self.sender.deliver([{"n": 2}])
            self.assertEqual(1, post.call_count)        # the second did not try a panel that just failed
            self.assertEqual(0, self.sender.send_waiting())
        self.assertEqual([1, 2], self.waiting())

        with mock.patch("app.services.monitoring.sender.requests.post", return_value=mock.Mock(status_code=200)) as post:
            self.assertEqual(2, self.sender.send_waiting())
            self.assertEqual("Bearer T", post.call_args[1]["headers"]["Authorization"])
        self.assertFalse(os.path.exists(self.sender.waiting_file))

    def test_the_file_of_a_stopped_process_is_sent_too(self):
        for name, age in (("77", 7200), ("78", 0)):         # 78 may still be sending
            left = f"{self.sender.waiting_file}.{name}"
            with open(left, "w") as file:
                file.write(json.dumps({"n": int(name)}) + "\n")
            os.utime(left, (time.time() - age,) * 2)
        with mock.patch("app.services.monitoring.sender.requests.post", return_value=mock.Mock(status_code=200)) as post:
            self.assertEqual(1, self.sender.send_waiting())
        self.assertIn('"n": 77', post.call_args[1]["data"])
        self.assertEqual([f"{self.sender.waiting_file}.78"], glob.glob(f"{self.sender.waiting_file}*"))

    def test_off_without_an_address(self):
        off = ErrorSender("", "")
        off.send([{"n": 1}])
        self.assertIsNone(off._thread)


if __name__ == "__main__":
    unittest.main()
