import json
import logging
import os
import platform
import re
import socket
import sys
import time
import traceback
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

import requests
from sqlalchemy.exc import SQLAlchemyError

from app.services.monitoring.masking import mask_text, safe_context
from app.services.monitoring.sender import sender
from app.utils.flight.errors import SupplierError
from config import APP_ENV, SOFTWARE_VERSION

LEVELS = ("info", "notice", "warning", "error", "critical")
NORMAL_WORK = ("info", "notice")
OWN_LOGGERS = ("app", "pricing")       # other libraries log too much normal work
PROVIDERS = re.compile(r"sabre|travelport", re.IGNORECASE)
LOGGING_CODE = ("app/services/monitoring/", "app/services/log.py", "app/helpers/common.py")
NOT_OWN = ("app/middleware/",)
MAX_PER_REQUEST = 50
MAX_TEXT = 50000
ROOT = os.getcwd() + os.sep


class RequestErrors:
    """The errors of one request, sent together when it ends."""

    def __init__(self, scope: Dict[str, Any]):
        self.scope, self.started, self.body = scope, time.monotonic(), b""
        self.headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope.get("headers", [])}
        self.request_id = self.headers.get("x-request-id") or str(uuid.uuid4())
        self.events: List[Dict[str, Any]] = []
        self.seen: List[BaseException] = []
        self.booking: Dict[str, Any] = {}       # PNR and number of the booking it made or changed
        self.finished = False

    @property
    def has_problem(self) -> bool:
        return any(event["level"] not in NORMAL_WORK for event in self.events)

    def finish(self, status: Optional[int], answer: str = "") -> None:
        for event in self.events:
            event["status_code"] = status
            if answer:
                event["response"] = answer[:MAX_TEXT]
            event["duration_ms"] = int((time.monotonic() - self.started) * 1000)
        sender.send(self.events)
        self.events, self.finished = [], True


current_request: ContextVar[Optional[RequestErrors]] = ContextVar("monitoring_request", default=None)


def capture_log(message: Any, source: str = "", level: str = "error", exc: Optional[BaseException] = None) -> None:
    """One line of the engine's log. Inside an `except` block the exception and its place are added."""
    if level not in LEVELS or not sender.enabled:
        return
    try:
        if exc is None:
            exc = message if isinstance(message, BaseException) else sys.exc_info()[1]
        _add(None if level in NORMAL_WORK else exc, str(message), source, level)
    except Exception:
        pass        # monitoring must never break the work it watches


def _add(exc: Optional[BaseException], message: str, source: str, level: str) -> None:
    request = current_request.get()
    if request is None:
        sender.send([_event(exc, message, source, level, None)])
        return
    if len(request.events) >= MAX_PER_REQUEST or (exc is not None and any(exc is seen for seen in request.seen)):
        return
    event = _event(exc, message, source, level, request)
    if exc is not None:
        request.seen.append(exc)
        if isinstance(exc, SupplierError):
            _join_supplier_log(event, request)
    if request.finished:        # a search that ran on in its thread after the answer was given
        sender.send([event])
        return
    request.events.append(event)


def _join_supplier_log(event: Dict[str, Any], request: RequestErrors) -> None:
    """The service logs the supplier's answer and then raises: one failure, so one error."""
    last = request.events[-1] if request.events else None
    if last and last["category"] == "supplier" and not last.get("exception_class"):
        request.events.pop()
        event["context"]["supplier_log"] = last["message"][:20000]


def _event(exc: Optional[BaseException], message: str, source: str, level: str,
           request: Optional[RequestErrors]) -> Dict[str, Any]:
    context: Dict[str, Any] = {"log_source": source, "log_message": message[:8000]}
    event = {
        "uuid": str(uuid.uuid4()), "source": "engine", "environment": APP_ENV, "level": level,
        "category": _category(exc, source, message, request),
        "message": mask_text(_message(exc, message))[:MAX_TEXT] or type(exc).__name__,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "server": socket.gethostname(), "runtime": f"Python {platform.python_version()}", "app_version": SOFTWARE_VERSION,
    }
    frames = traceback.extract_tb(exc.__traceback__) if exc is not None and exc.__traceback__ else traceback.extract_stack()
    event["trace"] = [frame for frame in map(_frame, reversed(frames)) if not frame["file"].startswith(LOGGING_CODE)][:50]
    place = next((frame for frame in event["trace"] if frame["own"]), event["trace"][0] if event["trace"] else None)
    if place:
        event.update(file=place["file"], line=place["line"], function=place["function"])
    if exc is not None:
        event.update(exception_class=f"{type(exc).__module__}.{type(exc).__name__}", code=_code(exc))
        if getattr(exc, "statement", None):
            context["sql"] = exc.statement      # without the values: they can be personal data
        cause = exc.__cause__ or exc.__context__
        if cause is not None:
            context["caused_by"] = f"{type(cause).__name__}: {_message(cause, '')}"[:2000]
    provider = PROVIDERS.search(f"{source} {message}")
    event["supplier"] = provider.group().capitalize() if provider else None
    if request is not None:
        add_request(event, context, request)
    event["context"] = safe_context(context)
    return event


def add_request(event: Dict[str, Any], context: Dict[str, Any], request: RequestErrors) -> None:
    scope, headers = request.scope, request.headers
    user = (scope.get("state") or {}).get("user")
    body = _json(request.body)
    fields = body if isinstance(body, dict) else {}
    if body is not None:
        context["input"] = body
    event.update(
        request_id=request.request_id,
        http_method=scope.get("method"), path=_path_pattern(scope), url=scope.get("path"),
        ip=(scope.get("client") or [None])[0], user_agent=headers.get("user-agent"),
        user_id=headers.get("x-acting-user-id") or getattr(user, "id", None),
        user_name=unquote(headers.get("x-acting-user-name", "")) or getattr(user, "username", None),
        agency_id=headers.get("x-acting-agency-id") or headers.get("x-acting-user-agency-id"),
        pnr=fields.get("pnr"), booking_id=fields.get("booking_id"),
        supplier=event["supplier"] or fields.get("supplier"),
    )


def _path_pattern(scope: Dict[str, Any]) -> str:
    """/outcomes/12 → /outcomes/{outcome_id}, so all of them count as one endpoint"""
    names = {str(value): name for name, value in (scope.get("path_params") or {}).items()}
    return "/".join(f"{{{names[part]}}}" if part in names else part for part in scope.get("path", "").split("/"))


def _json(body: bytes) -> Any:
    try:
        return json.loads(body) if body else None
    except ValueError:
        return None


def _message(exc: Optional[BaseException], fallback: str) -> str:
    if exc is None:
        return fallback
    return str(getattr(exc, "orig", None) or exc) if isinstance(exc, SQLAlchemyError) else str(exc)


def _code(exc: BaseException) -> Optional[str]:
    code = getattr(exc, "code", None) or getattr(exc, "http_status", None)
    return str(code) if code else None


def _category(exc: Optional[BaseException], source: str, message: str, request: Optional[RequestErrors]) -> str:
    if isinstance(exc, SQLAlchemyError):
        return "database"
    if isinstance(exc, (SupplierError, requests.RequestException)) or PROVIDERS.search(source) or "supplier" in message.lower():
        return "supplier"
    return "http" if request is not None else "other"


def _frame(frame: traceback.FrameSummary) -> Dict[str, Any]:
    own = frame.filename.startswith(ROOT) and "site-packages" not in frame.filename
    file = frame.filename[len(ROOT):] if own else frame.filename
    return {"file": file, "line": frame.lineno, "function": frame.name, "own": own and not file.startswith(NOT_OWN)}


class RootLogHandler(logging.Handler):
    """What is written with the normal Python logger. write_log() has its own way here (services/log.py)."""

    def __init__(self):
        super().__init__(level=logging.INFO)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "ota_file_logger":
            return
        if record.levelno < logging.WARNING and not record.name.startswith(OWN_LOGGERS):
            return
        level = next(name for number, name in ((logging.CRITICAL, "critical"), (logging.ERROR, "error"),
                                               (logging.WARNING, "warning"), (0, "info")) if record.levelno >= number)
        capture_log(record.getMessage(), source=record.name, level=level, exc=record.exc_info[1] if record.exc_info else None)
