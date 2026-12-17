"""
One condition of a policy: {"type": "airline", "operator": "is_in", "value": ["SV", "KU"]}.
The back office has the same rules in app/Modules/Policy/Support/Condition.php.
"""

import operator
import re
from typing import Any, Dict, List, Optional

from app.helpers.flight_policy.trip import Trip, as_list, cabin, clean, flight_number

KNOWN_TYPES = (
    "trip_group", "any_airline", "airline", "operating_airline", "plating_carrier", "codeshare", "flight_number",
    "origin_country", "origin_airport", "destination_country", "destination_airport", "between_countries",
    "between_airports", "transit_country", "transit_airport", "country", "airport", "rbd", "cabin_class", "stops",
)
BETWEEN_TYPES = ("between_countries", "between_airports")
LIST_OPERATORS = ("is_in", "is_not_in")
NUMBER_OPERATORS = {">=": operator.ge, "=": operator.eq, "<=": operator.le, ">": operator.gt, "<": operator.lt}


def _yes_or_no(value: Any) -> str:
    return "yes" if str(value).strip().lower() in ("yes", "true", "1") else "no"


NORMALISE = {
    "cabin_class": cabin,
    "flight_number": flight_number,
    "codeshare": _yes_or_no,
    "trip_group": lambda value: str(value).strip().lower(),
    "between_countries": lambda value: re.sub(r"[\s\-/]+", "-", str(value).strip().upper()),
    "between_airports": lambda value: re.sub(r"[\s\-/]+", "-", str(value).strip().upper()),
}


class Condition:
    def __init__(self, row: Dict[str, Any]):
        self.type = str(row.get("type") or "")
        operators = NUMBER_OPERATORS if self.type == "stops" else LIST_OPERATORS
        self.operator = str(row.get("operator") or next(iter(operators)))
        self._known_operator = self.operator in operators
        normalise = NORMALISE.get(self.type, lambda value: str(value).strip().upper())
        raw = row.get("value") if row.get("value") is not None else row.get("values")
        self.values: List[str] = clean([normalise(v) for v in as_list(raw) if isinstance(v, (str, int, float))])

    def problem(self) -> Optional[str]:
        """Why this condition cannot be used, or None when it is fine."""
        if self.type not in KNOWN_TYPES:
            return f'"{self.type}" is not a known condition'
        if not self.values:
            return f'"{self.type}" has no value'
        if not self._known_operator:
            return f'"{self.type}" cannot use "{self.operator}"'
        if self.type == "stops" and (len(self.values) > 1 or not self.values[0].isdigit()):
            return '"stops" needs one number'
        return None

    def matches(self, trip: Trip) -> bool:
        actual = trip.values(self.type)
        if self.type == "stops":
            return NUMBER_OPERATORS[self.operator](actual[0], int(self.values[0]))
        found = self._connects(actual) if self.type in BETWEEN_TYPES else bool(set(actual) & set(self.values))
        return not found if self.operator == "is_not_in" else found

    def _connects(self, pairs: List[str]) -> bool:
        """"BD-AE" joins those two, either way round. Single codes: one is either end, several are both ends."""
        codes = [value for value in self.values if "-" not in value]
        for pair in pairs:
            start, end = pair.split("-")
            if f"{start}-{end}" in self.values or f"{end}-{start}" in self.values:
                return True
            if len(codes) == 1 and codes[0] in (start, end):
                return True
            if start != end and start in codes and end in codes:
                return True
        return False
