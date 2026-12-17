"""
Decides whether a trip may be sold. No policy matches: it is open.

Order: "never" (always block) first, then the highest priority; at equal priority the stricter action, then
the newest policy. The first policy that matches decides.

The back office simulator makes the same decision in
app/Modules/Policy/Services/FlightPolicyEvaluationEngine.php.
"""

import datetime
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.helpers.flight_policy.conditions import Condition
from app.helpers.flight_policy.trip import Trip, as_list, clean, journey

NEVER, BLOCK, SUBSTITUTE, OPEN = "never", "block", "substitute", "open"
RANK = {NEVER: 0, BLOCK: 1, SUBSTITUTE: 2, OPEN: 3}   # at equal priority the lower rank wins


@dataclass
class Policy:
    """A saved policy, ready to check."""
    id: int
    name: str
    action: str
    priority: int
    match_any: bool
    conditions: List[Condition]
    supplier_only: bool
    supplier_ids: List[int]
    agency_ids: List[int]
    journey_types: List[str]
    valid_from: Optional[str]
    valid_to: Optional[str]
    suggested_airlines: List[str]

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "Policy":
        action = row.get("firewall_action")
        return cls(
            id=int(row.get("id") or 0),
            name=str(row.get("name") or ""),
            action=action if action in RANK else BLOCK,
            priority=int(row.get("priority") or 0),
            match_any=str(row.get("logical_operator") or "").upper() == "OR",
            conditions=[Condition(c if isinstance(c, dict) else {}) for c in as_list(row.get("conditions"))],
            supplier_only=row.get("context_type") == "supplier",
            supplier_ids=[int(s) for s in as_list(row.get("supplier_ids")) or as_list(row.get("context_id"))],
            agency_ids=[int(a) for a in as_list(row.get("agency_ids"))],
            journey_types=clean([journey(j) for j in as_list(row.get("journey_types"))]),
            valid_from=str(row["valid_from"])[:10] if row.get("valid_from") else None,
            valid_to=str(row["valid_to"])[:10] if row.get("valid_to") else None,
            suggested_airlines=as_list(row.get("substitute_airlines")) if action == SUBSTITUTE else [],
        )

    def is_usable(self) -> bool:
        """A policy with nothing to check, or with a condition we cannot read, must never decide."""
        return bool(self.conditions or self.journey_types) and not any(c.problem() for c in self.conditions)

    def applies(self, supplier_id: Optional[int], agency_id: Optional[int], today: str) -> bool:
        return not (
            (self.valid_from and self.valid_from > today)
            or (self.valid_to and self.valid_to < today)
            or (self.supplier_only and supplier_id not in self.supplier_ids)
            or (self.agency_ids and agency_id not in self.agency_ids)
        )

    def matches(self, trip: Trip) -> bool:
        if self.journey_types and trip.journey_type() not in self.journey_types:
            return False
        if not self.conditions:
            return True
        return (any if self.match_any else all)(c.matches(trip) for c in self.conditions)


@dataclass
class Decision:
    allowed: bool = True
    action: str = OPEN
    policy_id: Optional[int] = None
    policy_name: Optional[str] = None
    suggested_airlines: List[str] = field(default_factory=list)


def load_policies(rows: List[Dict[str, Any]]) -> List[Policy]:
    """The usable policies among these rows, strongest first."""
    policies = [Policy.from_row(row) for row in rows if row.get("is_active") in (None, True, 1)]
    return sorted((p for p in policies if p.is_usable()),
                  key=lambda p: (p.action != NEVER, -p.priority, RANK[p.action], -p.id))


def decide(policies: List[Policy], trip: Trip, supplier_id: Optional[int], agency_id: Optional[int],
           today: Optional[str] = None) -> Decision:
    today = today or datetime.date.today().isoformat()
    for policy in policies:
        if policy.applies(supplier_id, agency_id, today) and policy.matches(trip):
            return Decision(policy.action == OPEN, policy.action, policy.id, policy.name, policy.suggested_airlines)
    return Decision()
