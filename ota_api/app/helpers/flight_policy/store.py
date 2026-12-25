"""
The saved policies (at_flight_policies, written by the back office), kept in memory.

A search may use a copy up to CHECK_SECONDS old. Booking and issuing always read the live table. When the
table cannot be read the last good copy is used; with none, PoliciesUnavailable is raised: nothing is sold
without knowing the policies.
"""

import json
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import text

from app.helpers.common import write_log
from app.helpers.flight_policy.evaluator import Policy, load_policies
from databases.database import OtaDbSession

CHECK_SECONDS = 15.0
JSON_FIELDS = ("supplier_ids", "agency_ids", "journey_types", "conditions", "substitute_airlines")


class PoliciesUnavailable(RuntimeError):
    """The policies could not be read and there is no earlier copy."""


def _read_rows() -> List[Dict[str, Any]]:
    db = OtaDbSession()
    try:
        rows = db.execute(text(
            "SELECT id, name, priority, firewall_action, is_active, context_type, context_id, supplier_ids, agency_ids, "
            "logical_operator, journey_types, conditions, substitute_airlines, valid_from, valid_to "
            "FROM at_flight_policies WHERE is_active = 1 AND deleted_at IS NULL"
        )).fetchall()
        return [_decoded(dict(row._mapping)) for row in rows]
    finally:
        db.close()


def _decoded(row: Dict[str, Any]) -> Dict[str, Any]:
    for name in JSON_FIELDS:
        if isinstance(row[name], (str, bytes)):
            row[name] = json.loads(row[name])
    return row


class PolicyStore:
    def __init__(self, read_rows: Callable[[], List[Dict[str, Any]]] = _read_rows):
        self._read_rows = read_rows
        self._policies: Optional[List[Policy]] = None
        self._loaded_at = 0.0
        self._lock = threading.Lock()

    def get(self, fresh: bool = False) -> List[Policy]:
        with self._lock:
            is_old = time.monotonic() - self._loaded_at > CHECK_SECONDS
            if fresh or is_old or self._policies is None:
                self._reload()
            return self._policies

    def _reload(self) -> None:
        try:
            self._policies = load_policies(self._read_rows())
            self._loaded_at = time.monotonic()
        except Exception as exc:
            write_log(f"[Policy] Policies could not be read: {exc}", source="flight_policy.store", type="error")
            if self._policies is None:
                raise PoliciesUnavailable("The sales policies could not be read") from exc


policy_store = PolicyStore()
