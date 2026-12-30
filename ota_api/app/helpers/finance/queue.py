"""
Postings that could not be made at the time (the supplier already acted, but the money posting
failed — e.g. a database error, or the tickets weren't recorded yet). They are stored in
fin_posting_queue and retried with backoff by the posting-queue job; nothing is ever left only in
a log. After MAX_ATTEMPTS an item is marked `failed` and alerted; finance resolves it in the back
office (it stays visible until posted or written off with a reason).
"""

import datetime
import json
from typing import Any, Callable, Dict, Optional

from app.helpers.common import write_log
from app.helpers.finance.store import Store, finance_transaction, new_uuid

MAX_ATTEMPTS = 10
_SOURCE = "finance.queue"


def enqueue(event_type: str, idempotency_key: str, payload: Dict[str, Any], error: Any,
            booking_id: Optional[int] = None, session_factory=None) -> None:
    """Stores the event in its own transaction (the failed one was rolled back). Never raises."""
    try:
        with finance_transaction(session_factory) as s:
            now = s.now()
            found = s.row("SELECT id, attempts FROM fin_posting_queue WHERE idempotency_key = :k", k=idempotency_key)
            if found:
                s.update("fin_posting_queue", found["id"], {"last_error": str(error)[:2000], "status": "pending",
                                                            "next_attempt_at": now, "updated_at": now})
            else:
                s.insert("fin_posting_queue", {
                    "uuid": new_uuid(), "event_type": event_type, "idempotency_key": idempotency_key,
                    "payload": json.dumps(payload, default=str), "status": "pending", "attempts": 0,
                    "last_error": str(error)[:2000], "next_attempt_at": now, "booking_id": booking_id,
                    "created_at": now, "updated_at": now,
                })
        write_log(f"Finance posting queued ({event_type} {idempotency_key}): {error}", source=_SOURCE, type="error")
    except Exception as exc:  # the database itself is down: the log is all that is left
        write_log(f"FINANCE POSTING LOST — could not queue {event_type} {idempotency_key} "
                  f"payload={json.dumps(payload, default=str)} error={error} queue_error={exc}",
                  source=_SOURCE, type="critical")


def _backoff(attempts: int) -> datetime.timedelta:
    return datetime.timedelta(minutes=min(2 ** attempts, 360))


def run_due(handlers: Dict[str, Callable[[Dict[str, Any]], Any]], limit: int = 50, session_factory=None) -> Dict[str, int]:
    """Retries due items. Each handler posts idempotently, so a retry after a partial success is safe."""
    stats = {"posted": 0, "retry": 0, "failed": 0}
    with finance_transaction(session_factory) as s:
        due = s.rows("SELECT id, event_type, idempotency_key, payload, attempts FROM fin_posting_queue "
                     "WHERE status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= :now) "
                     "ORDER BY id LIMIT :lim", now=s.now(), lim=limit)
    for item in due:
        payload = item["payload"] if isinstance(item["payload"], dict) else json.loads(item["payload"])
        handler = handlers.get(item["event_type"])
        try:
            if handler is None:
                raise LookupError(f"No handler for {item['event_type']}")
            result = handler(payload) or {}
            _finish(item["id"], result, session_factory)
            stats["posted"] += 1
        except Exception as exc:
            attempts = int(item["attempts"]) + 1
            failed = attempts >= MAX_ATTEMPTS
            with finance_transaction(session_factory) as s:
                now = s.now()
                s.update("fin_posting_queue", item["id"], {
                    "attempts": attempts, "last_error": str(exc)[:2000], "updated_at": now,
                    "status": "failed" if failed else "pending",
                    "next_attempt_at": None if failed else now + _backoff(attempts)})
            stats["failed" if failed else "retry"] += 1
            write_log(f"Finance posting {item['idempotency_key']} attempt {attempts} failed: {exc}",
                      source=_SOURCE, type="critical" if failed else "error")
    return stats


def _finish(item_id: int, result: Dict[str, Any], session_factory) -> None:
    with finance_transaction(session_factory) as s:
        entry_no = next((t.get("entry_no") for t in result.get("tiers", []) if t.get("entry_no")), result.get("entry_no"))
        entry_id = s.scalar("SELECT id FROM fin_journal_entries WHERE entry_no = :n", n=entry_no) if entry_no else None
        s.update("fin_posting_queue", item_id, {"status": "posted", "posted_entry_id": entry_id,
                                                "next_attempt_at": None, "updated_at": s.now()})


def tickets_waiting_for(store: Store, event_type: str, booking_id: int) -> set:
    """Ticket numbers of a booking whose posting of this kind is still to be made (pending or failed)."""
    rows = store.rows("SELECT payload FROM fin_posting_queue WHERE event_type = :e AND booking_id = :b "
                      "AND status IN ('pending', 'failed')", e=event_type, b=booking_id)
    payloads = [r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"]) for r in rows]
    return {number for p in payloads for number in p.get("tickets") or []}


def open_count(store: Store) -> int:
    return int(store.scalar("SELECT COUNT(*) FROM fin_posting_queue WHERE status IN ('pending', 'failed')") or 0)
