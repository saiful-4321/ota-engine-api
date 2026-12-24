import json
import re
from typing import Any, Dict

from app.services.monitoring.activities import report_request
from app.services.monitoring.masking import mask_answer
from app.services.monitoring.reporter import RequestErrors, capture_log, current_request
from app.services.monitoring.sender import sender

MAX_BODY = 256 * 1024
# Some endpoints answer HTTP 200 with the real status in the body
BODY_STATUS = re.compile(rb'^\s*\{\s*"status"\s*:\s*([45]\d\d)\b')


class Answer:
    """What the engine answered, kept only when it is a refusal or a failure (a search answer can be huge)."""

    def __init__(self):
        self.status, self.body, self._started = 0, b"", False

    def add(self, message: Dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            return
        part = message.get("body", b"")
        if not self._started and part:
            self._started = True
            in_body = BODY_STATUS.match(part)
            if in_body:
                self.status = int(in_body.group(1))
        if self.status >= 400 and len(self.body) < MAX_BODY:
            self.body += part

    @property
    def message(self) -> str:
        try:
            data = json.loads(self.body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return f"Answer {self.status}"
        text = data.get("message") or data.get("detail")
        text = text if isinstance(text, str) else f"Answer {self.status}"
        fields = data.get("errors")
        if isinstance(fields, dict) and fields:      # "Validation failed (username field required)"
            text += " (" + ", ".join(f"{name} {' '.join(map(str, why)) if isinstance(why, list) else why}"
                                     for name, why in list(fields.items())[:5]) + ")"
        return text


class MonitoringMiddleware:
    """Outermost middleware: plain ASGI, so every log line of the request finds its RequestErrors."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive, send) -> None:
        if scope["type"] != "http" or not sender.enabled:
            await self.app(scope, receive, send)
            return

        request, answer = RequestErrors(scope), Answer()

        async def watched_receive():
            message = await receive()
            if message["type"] == "http.request" and len(request.body) < MAX_BODY:
                request.body += message.get("body", b"")
            return message

        async def watched_send(message):
            answer.add(message)
            await send(message)

        token = current_request.set(request)
        try:
            await self.app(scope, watched_receive, watched_send)
            self._add_unlogged(request, answer)
        except Exception as exc:
            answer.status = 500
            capture_log(str(exc), source="unhandled", exc=exc)
            raise
        finally:
            report_request(request, answer.status or None, answer.message if answer.body else "")
            current_request.reset(token)
            request.finish(answer.status or None, mask_answer(answer.body) if answer.body else "")

    @staticmethod
    def _add_unlogged(request: RequestErrors, answer: Answer) -> None:
        """A failure nobody logged is an error; what we refuse (balance, policy, input) is a notice."""
        if request.has_problem or answer.status < 400 or answer.status == 401:
            return
        capture_log(answer.message, source="answer", level="error" if answer.status >= 500 else "notice")
