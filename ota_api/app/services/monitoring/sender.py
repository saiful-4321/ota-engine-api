import atexit
import glob
import json
import os
import queue
import threading
import time
from typing import Any, Dict, List

import requests

from config import MONITORING_TOKEN, MONITORING_URL

Event = Dict[str, Any]
MAX_BATCH_EVENTS = 50
MAX_BATCH_BYTES = 700 * 1024       # web servers often refuse more than 1 MB
PAUSE_SECONDS = 30
LEFT_BEHIND_SECONDS = 3600
TIMEOUT = (3, 7)      # connect + answer: 10 seconds at most, and only this thread waits


def in_batches(events: List[Event]) -> List[List[Event]]:
    batches, size = [], 0
    for event in events:
        length = len(json.dumps(event, default=str))
        if not batches or size + length > MAX_BATCH_BYTES or len(batches[-1]) >= MAX_BATCH_EVENTS:
            batches.append([])
            size = 0
        batches[-1].append(event)
        size += length
    return batches


class ErrorSender:
    """Posts errors from its own thread. Must not log: a log line would be a new error to send."""

    PATH, FIELD = "errors", "events"
    MAX_QUEUE = 1000
    MAX_WAITING_BYTES = 10 * 1024 * 1024

    def __init__(self, url: str, token: str, waiting_file: str = "log/monitoring_waiting.log"):
        self.url, self.token, self.waiting_file = url.rstrip("/"), token, waiting_file
        self._queue: "queue.Queue[Event]" = queue.Queue(maxsize=self.MAX_QUEUE)
        self._thread = None
        self._lock = threading.Lock()
        self._paused_until = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def send(self, events: List[Event]) -> None:
        if not self.enabled:
            return
        self.start()
        for event in events:
            try:
                self._queue.put_nowait(event)
            except queue.Full:
                self._keep([self.prepare(event)])

    def prepare(self, event: Event) -> Event:
        """Slow work on an event, done in this thread and not in the request."""
        return event

    def start(self) -> None:
        """Each server process has its own thread, so it starts inside the process, not at import."""
        with self._lock:
            if self.enabled and (self._thread is None or not self._thread.is_alive()):
                self._thread = threading.Thread(target=self._run, name="monitoring", daemon=True)
                self._thread.start()
                atexit.register(lambda: self._keep(self._prepared(self._take_all())))

    def _run(self) -> None:
        while True:
            try:
                first = self._queue.get(timeout=PAUSE_SECONDS)
                self.deliver(self._prepared([first] + self._take_all(MAX_BATCH_EVENTS - 1)))
            except queue.Empty:
                self.send_waiting()
            except Exception:
                time.sleep(1)       # never let the thread die

    def _prepared(self, events: List[Event]) -> List[Event]:
        return [self.prepare(event) for event in events]

    def deliver(self, events: List[Event]) -> None:
        for batch in in_batches(events):
            if time.monotonic() < self._paused_until or not self._post(batch):
                self._keep(batch)
        if time.monotonic() >= self._paused_until and os.path.exists(self.waiting_file):
            self.send_waiting()

    def send_waiting(self) -> int:
        """Errors kept in the file. Renaming it first lets only one server process send them."""
        self._take_back_from_stopped_processes()
        sending = f"{self.waiting_file}.{os.getpid()}"
        try:
            os.rename(self.waiting_file, sending)
        except OSError:
            return 0
        with open(sending, encoding="utf-8") as file:
            events = [event for event in map(self._parse, file) if event]
        sent = 0
        for batch in in_batches(events):
            if not self._post(batch):
                self._keep(events[sent:])
                break
            sent += len(batch)
        os.remove(sending)
        return sent

    def _take_back_from_stopped_processes(self) -> None:
        """A process that stopped while sending leaves its file behind. Sending takes seconds, so an old file has no owner."""
        for left in glob.glob(f"{glob.escape(self.waiting_file)}.*"):
            try:
                if time.time() - os.path.getmtime(left) < LEFT_BEHIND_SECONDS:
                    continue
                mine = f"{self.waiting_file}.{os.getpid()}.left"
                os.rename(left, mine)       # only one process gets it
                with open(mine, encoding="utf-8") as file:
                    self._keep([event for event in map(self._parse, file) if event])
                os.remove(mine)
            except OSError:
                continue

    def _post(self, events: List[Event]) -> bool:
        try:
            response = requests.post(f"{self.url}/api/v1/monitoring/{self.PATH}", timeout=TIMEOUT,
                                     data=json.dumps({self.FIELD: events}, default=str),
                                     headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json",
                                              "Content-Type": "application/json"})
            ok = response.status_code == 200
        except requests.RequestException:
            ok = False
        if not ok:
            self._paused_until = time.monotonic() + PAUSE_SECONDS
        return ok

    def _keep(self, events: List[Event]) -> None:
        try:
            if not events or (os.path.exists(self.waiting_file) and os.path.getsize(self.waiting_file) > self.MAX_WAITING_BYTES):
                return
            os.makedirs(os.path.dirname(self.waiting_file) or ".", exist_ok=True)
            with open(self.waiting_file, "a", encoding="utf-8") as file:
                file.write("".join(json.dumps(event, default=str) + "\n" for event in events))
        except OSError:
            pass

    def _take_all(self, limit: int = 1000) -> List[Event]:
        events = []
        while len(events) < limit:
            try:
                events.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return events

    @staticmethod
    def _parse(line: str):
        try:
            return json.loads(line)
        except ValueError:
            return None


sender = ErrorSender(MONITORING_URL, MONITORING_TOKEN)
