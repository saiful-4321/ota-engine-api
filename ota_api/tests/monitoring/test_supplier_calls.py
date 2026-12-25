"""Calls to suppliers in the monitoring panel: what is kept, what is hidden, and that a supplier call never suffers."""

import base64
import json
import os
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import requests

from app.services.monitoring import supplier_calls
from app.services.monitoring.masking import mask_supplier_body
from app.services.monitoring.reporter import RequestErrors, current_request
from app.services.monitoring.supplier_calls import SupplierCallSender, SupplierSession, pack
from app.services.sabre_auth_service import create_http_session


class Supplier(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        status, body = (403, b"<html>blocked</html>") if self.path == "/blocked" else \
            (200, b'{"access_token": "T1RL-SECRET", "confirmationId": "ABCDEF"}')
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def unpack(part):
    return zlib.decompress(base64.b64decode(part["text"])).decode()


class SupplierCallTest(unittest.TestCase):
    def setUp(self):
        server = HTTPServer(("127.0.0.1", 0), Supplier)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

        self.calls = []
        self.sender = SupplierCallSender("http://panel.test", "T", os.devnull)
        self.sender.send = lambda calls: self.calls.extend(map(self.sender.prepare, calls))
        patch = mock.patch.object(supplier_calls, "call_sender", self.sender)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_login_is_kept_without_its_secrets(self):
        create_http_session("SABRE-X").post(f"{self.url}/v3/auth/token", headers={"Authorization": "Basic abc"},
                                            data={"grant_type": "password", "username": "u1", "password": "hunter2"})
        call = self.calls[0]
        self.assertEqual(("SABRE-X", "POST", f"{self.url}/v3/auth/token", 200, "ABCDEF"),
                         tuple(call[name] for name in ("supplier", "method", "url", "status_code", "pnr")))
        self.assertGreaterEqual(call["duration_ms"], 0)
        self.assertIn("username=u1", unpack(call["request"]))
        everything = json.dumps(call) + unpack(call["request"]) + unpack(call["response"])
        for secret in ("hunter2", "T1RL-SECRET", "Basic abc"):
            self.assertNotIn(secret, everything)

    def test_a_refusal_keeps_the_whole_answer(self):
        self.assertEqual(403, SupplierSession("S").post(f"{self.url}/blocked", json={}).status_code)
        self.assertEqual((403, "<html>blocked</html>"), (self.calls[0]["status_code"], unpack(self.calls[0]["response"])))

    def test_no_answer_is_kept_and_still_raised(self):
        with mock.patch("requests.adapters.HTTPAdapter.send", side_effect=requests.ReadTimeout("slow")):
            with self.assertRaises(requests.ReadTimeout):
                SupplierSession("S").post(self.url, json={"a": 1})
        self.assertEqual((None, "ReadTimeout: slow", None),
                         tuple(self.calls[0][name] for name in ("status_code", "error", "response")))

    def test_the_call_knows_the_users_click(self):
        page = RequestErrors({"method": "POST", "path": "/api/v1/flight/search", "headers": [
            (b"x-request-id", b"req-1"), (b"x-acting-user-id", b"7")]})
        token = current_request.set(page)
        self.addCleanup(current_request.reset, token)
        SupplierSession("S").post(self.url, json={})
        self.assertEqual(("req-1", "7", "/api/v1/flight/search"),
                         tuple(self.calls[0][name] for name in ("request_id", "user_id", "operation")))

    def test_monitoring_never_breaks_a_call(self):
        with mock.patch.object(supplier_calls, "_call", side_effect=RuntimeError):
            self.assertEqual(200, SupplierSession("S").post(self.url, json={}).status_code)
        with mock.patch.object(supplier_calls, "mask_supplier_body", side_effect=RuntimeError):
            SupplierSession("S").post(self.url, json={"password": "hunter2"})
        self.assertEqual((None, 200), (self.calls[0]["request"], self.calls[0]["status_code"]))

    def test_passengers_are_hidden(self):
        text = mask_supplier_body(json.dumps({
            "PersonName": [{"NameNumber": "1.1", "GivenName": "RAHIM", "Surname": "UDDIN", "DateOfBirth": "1990-01-01"}],
            "Document": {"Number": "BX0123456", "Type": "P"}, "emails": ["a@b.com"], "Telephone": [{"number": "01711"}],
            "Service": [{"SSR_Code": "CTCM", "Text": "88017"}, {"SSR_Code": "WCHR", "Text": "wheelchair"}],
            "FlightNumber": "147"}).encode())
        for hidden in ("RAHIM", "UDDIN", "1990", "BX0123456", "a@b.com", "01711", "88017"):
            self.assertNotIn(hidden, text)
        for shown in ("1.1", "wheelchair", "147"):
            self.assertIn(shown, text)

    def test_nothing_secret_is_left_in_any_shape(self):
        s = "SECRETVALUE1"
        for body in ({"tokens": [s]}, {"credentials": {"value": s}}, {"PaymentCard": {"CardNumber": {"PlainText": s}}},
                     {"passengerName": s}, {"travelerName": s}, {"remarks": [{"text": f"PAX {s}"}]},
                     {"services": [{"code": "DOCS", "freeText": s}]}, {"other": [{"serviceMessage": f"CTCM {s}"}]},
                     f"<a:Password>{s}</a:Password><GivenName x='1'>{s}</GivenName>", f"Authorization: Basic {s}"):
            self.assertNotIn(s, mask_supplier_body(body if isinstance(body, str) else json.dumps(body)), body)
        kept = "<Airline>BG</Airline><FlightNumber>147</FlightNumber>"
        self.assertEqual(kept, mask_supplier_body(kept))

    def test_only_a_huge_answer_is_cut(self):
        small, huge = pack("x" * 5_000_000), pack(os.urandom(1_000_000).hex())
        self.assertEqual((5_000_000, False), (small["bytes"], small["cut"]))
        self.assertEqual((2_000_000, True), (huge["bytes"], huge["cut"]))
        self.assertLessEqual(len(huge["text"]), supplier_calls.MAX_PACKED)


if __name__ == "__main__":
    unittest.main()
