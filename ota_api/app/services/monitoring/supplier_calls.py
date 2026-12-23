"""
Every HTTP call to a supplier (Sabre, Travelport), logins included, for the "Supplier Calls" page of the panel:
when, which address, what we sent, what came back and how long it took.
"""

import base64
import re
import time
import uuid
import zlib
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import requests

from app.services.monitoring.masking import mask, mask_supplier_body, mask_text
from app.services.monitoring.reporter import add_request, current_request
from app.services.monitoring.sender import ErrorSender
from config import APP_ENV, MONITORING_TOKEN, MONITORING_URL

Call = Dict[str, Any]
MAX_PACKED = 600 * 1024                                     # the panel's web server refuses more than 2 MB
CUT_SIZES = (None, 3_000_000, 1_000_000, 300_000)           # tried in this order until the packed text fits
WHO = ("request_id", "user_id", "user_name", "agency_id", "booking_id", "pnr")
PNR = re.compile(r'"(?:confirmationId|ItineraryRef|Locator)"\s*:\s*(?:\{[^{}]*?"(?:ID|value)"\s*:\s*)?"([A-Z0-9]{6})"')


class SupplierSession(requests.Session):
    """A normal requests session that also reports its calls. It never changes or stops a call."""

    def __init__(self, supplier: str = ""):
        super().__init__()
        self.supplier = supplier

    def send(self, request, **kwargs):
        started, at = time.monotonic(), datetime.now(timezone.utc)
        try:
            response = super().send(request, **kwargs)
        except requests.RequestException as exc:
            self._report(request, None, exc, started, at)
            raise
        # after a redirect the first answer belongs to this address; the next one comes through send() too
        self._report(request, (response.history or [response])[0], None, started, at)
        return response

    def _report(self, request, response, error: Optional[Exception], started: float, at: datetime) -> None:
        if not call_sender.enabled:
            return
        try:
            call_sender.send([_call(self.supplier, request, response, error, started, at)])
        except Exception:
            pass        # monitoring must never break a supplier call


def _call(supplier: str, request, response, error: Optional[Exception], started: float, at: datetime) -> Call:
    """Only collects: hiding and packing a big answer is the work of the sender's thread."""
    call: Call = {
        "uuid": str(uuid.uuid4()), "environment": APP_ENV, "supplier": supplier or None,
        "method": request.method, "url": request.url,
        "occurred_at": at.isoformat(), "duration_ms": int((time.monotonic() - started) * 1000),
        "status_code": response.status_code if response is not None else None,
        "error": f"{type(error).__name__}: {error}" if error else None,
        "request_headers": dict(request.headers),
        "response_headers": dict(response.headers) if response is not None else None,
        "request": request.body, "response": response.content if response is not None else None,
    }
    page = current_request.get()
    if page is not None:
        info: Dict[str, Any] = {"supplier": None}
        add_request(info, {}, page)
        call.update({name: info.get(name) for name in WHO}, operation=info.get("path"))
    return call


def pack(text: str) -> Dict[str, Any]:
    """Zipped text for the panel. Only an answer that is still too big after zipping is cut."""
    for size in CUT_SIZES:
        packed = base64.b64encode(zlib.compress(text[:size].encode("utf-8"))).decode("ascii")
        if len(packed) <= MAX_PACKED:
            break
    return {"text": packed, "bytes": len(text.encode("utf-8")), "cut": size is not None and len(text) > size}


class SupplierCallSender(ErrorSender):
    PATH, FIELD = "supplier-calls", "calls"
    MAX_QUEUE = 200                                         # an answer can be some MB
    MAX_WAITING_BYTES = 100 * 1024 * 1024

    def prepare(self, call: Call) -> Call:
        try:
            bodies = {name: mask_supplier_body(call.get(name)) for name in ("request", "response")}
            pnr = call.get("pnr") or next((found.group(1) for found in map(PNR.search, bodies.values()) if found), None)
            return {
                **call, "pnr": pnr, "url": mask_text(call["url"]), "error": mask_text(call["error"] or "") or None,
                "request_headers": mask(call["request_headers"]), "response_headers": mask(call["response_headers"]),
                **{name: pack(text) if text else None for name, text in bodies.items()},
            }
        except Exception:       # better a call without its bodies than an unmasked one or none
            hidden = ("request", "response", "request_headers", "response_headers", "error")
            return {**call, "url": call["url"].split("?")[0], **dict.fromkeys(hidden)}


call_sender = SupplierCallSender(MONITORING_URL, MONITORING_TOKEN, "log/monitoring_waiting_calls.log")
