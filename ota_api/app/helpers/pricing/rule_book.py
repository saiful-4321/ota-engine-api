"""
The pricing rules of one kind (supplier or agent), in precedence order and grouped by airline, so that a
fare reads only the rules that can match it: the rules naming one of its airlines, and the rules naming no
airline. With a few thousand rules this keeps a search fast.

A rule goes under its airlines only when it can match nothing else: AND rules with an "is in" airline
condition. Every other rule (OR rules, "is not in", no airline condition, numeric codes) is read for
every fare, so the result is always the same as reading all rules.
"""
from typing import Any, Dict, List, Optional, Set

from app.helpers.pricing.conditions import COMPARE_OPERATORS, NOT_IN_OPERATORS, coalesce, segments_of
from app.helpers.pricing.php_compat import as_list, is_empty, is_numeric, lower_trim, text

AIRLINE_CONDITIONS = ("airline", "airlines", "carrier", "carriers", "marketing_carrier")
SEARCH_CARRIER_KEYS = ("plating_carrier", "validating_carrier", "marketing_carrier", "airline", "marketing_airline")
SEGMENT_CARRIER_KEYS = ("marketing_carrier", "airline", "marketing_airline")


class RuleBook:
    def __init__(self, rules: List[Dict[str, Any]]):
        self.rules = rules
        self._any_airline: List[int] = []
        self._by_airline: Dict[str, List[int]] = {}
        for position, rule in enumerate(rules):
            airlines = only_airlines(rule)
            if airlines is None:
                self._any_airline.append(position)
            for airline in airlines or ():
                self._by_airline.setdefault(airline, []).append(position)

    def for_carriers(self, carriers: Optional[Set[str]]) -> List[Dict[str, Any]]:
        """The rules that can match a fare with these carriers, still in precedence order (None: all rules)."""
        if carriers is None:
            return self.rules
        positions = set(self._any_airline)
        for carrier in carriers:
            positions.update(self._by_airline.get(carrier, ()))
        return [self.rules[p] for p in sorted(positions)]


def only_airlines(rule: Dict[str, Any]) -> Optional[Set[str]]:
    """The only airlines this rule can match, or None when it may match any airline."""
    if text(rule.get("logical_operator") or "AND").upper() == "OR":
        return None
    for condition in rule.get("conditions") or []:
        if not isinstance(condition, dict) or condition.get("type") not in AIRLINE_CONDITIONS:
            continue
        operator = lower_trim(condition.get("operator") if condition.get("operator") is not None else "is_in")
        if operator in NOT_IN_OPERATORS or (operator in COMPARE_OPERATORS and operator != "="):
            continue
        expected = coalesce(condition, "values", "value")
        wanted = [lower_trim(v) for v in (list(expected.values()) if isinstance(expected, dict) else as_list(expected))]
        wanted = [w for w in wanted if w]
        if wanted and not any(is_numeric(w) for w in wanted):
            return set(wanted)
    return None


def carriers_of(search: Dict[str, Any]) -> Set[str]:
    """Every carrier code an airline condition could read from this search."""
    found = set()
    for key in SEARCH_CARRIER_KEYS:
        found.update(lower_trim(v) for v in as_list(search.get(key)) if not is_empty(v))
    for segment in segments_of(search):
        if isinstance(segment, dict):
            found.update(lower_trim(segment[k]) for k in SEGMENT_CARRIER_KEYS if not is_empty(segment.get(k)))
    return found
