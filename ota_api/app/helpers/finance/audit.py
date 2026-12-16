"""
The audit log of the finance module: who did what, when and from where, for every money event.

Rows go to `activity_log`, the same table and format as the back office's own log (Finance → Audit Trail shows
both), in the same database transaction as the money: neither can be saved without the other.
"""

import json
from typing import Any, Dict, Optional

from app.helpers.finance.store import Store

CREATED, UPDATED = "CREATED", "UPDATED"
USER_MODEL = "App\\Models\\User"
TRANSACTION_MODEL = "App\\Modules\\Finance\\Models\\Transaction"
ENTRY_MODEL = "App\\Modules\\Finance\\Models\\FinJournalEntry"


def record(store: Store, action: str, subject_type: str, subject_id: int, description: str, data: Dict[str, Any],
           ctx: Optional[Any] = None) -> None:
    """`data`: {field: value} for a new row, {field: {"old": …, "new": …}} for a change. `ctx`: who caused it
    (journal.Context); without one, the caller of the current transaction (Store.actor)."""
    ctx = ctx or store.actor
    actor_id = getattr(ctx, "actor_id", None)
    agent = {key: getattr(ctx, key, None) for key in ("channel", "acting_agency_id", "request_id")}
    now = store.now()
    store.insert("activity_log", {
        "log_name": action, "description": description, "subject_type": subject_type, "subject_id": subject_id,
        "causer_type": USER_MODEL if actor_id else None, "causer_id": actor_id,
        "properties": json.dumps({"data": data, "agent": {k: v for k, v in agent.items() if v is not None}}, default=str),
        "created_at": now, "updated_at": now,
    })
