"""
Rule conditions: does a search match a condition like {"type": "airline", "operator": "is_in", "values": ["EK"]}?

A port of the back office Policy matchers (app/Modules/Policy/Services/Conditions), which pricing
shares. Each matcher reads its value from the search (and its segments); `match()` compares it with
the condition's values. The parity tests keep this in step with the PHP.
"""
import re
from typing import Any, Callable, Dict, List, Optional

from app.helpers.pricing.php_compat import (
    as_list, filled, first, is_empty, is_numeric, lower_trim, text, to_float, to_int, unique,
)

NOT_IN_OPERATORS = ("is_not_in", "not_in", "!=", "not in")
COMPARE_OPERATORS = ("=", ">", "<", ">=", "<=")


def coalesce(data: Dict[str, Any], *keys: str) -> Any:
    """PHP `$a['x'] ?? $a['y'] ?? null`: the first key whose value is not None."""
    for key in keys:
        if data.get(key) is not None:
            return data[key]
    return None


def segments_of(search: Dict[str, Any]) -> List[Any]:
    segs = coalesce(search, "segments_data", "segments")
    return segs if isinstance(segs, list) else []


def loose_in(needle: str, haystack: List[str]) -> bool:
    """PHP in_array() on strings: numeric strings compare as numbers ("1" == "01")."""
    for item in haystack:
        if item == needle:
            return True
        if is_numeric(item) and is_numeric(needle) and to_float(item) == to_float(needle):
            return True
    return False


def one_or_many(values: List[Any]) -> Any:
    """A single value as itself, several as a list, none as None."""
    values = unique(filled(values))
    if len(values) == 1:
        return values[0]
    return values or None


def listed_values(expected: Any) -> List[str]:
    """A condition's values, lower case. "EK, QR" saved in one box counts as two values."""
    values = list(expected.values()) if isinstance(expected, dict) else as_list(expected)
    return [part.strip().lower() for value in values for part in text(value).split(",")]


# ── The base matcher ─────────────────────────────────────────────────────────

class Matcher:
    def actual_value(self, search: Dict[str, Any]) -> Any:
        raise NotImplementedError

    def match(self, condition: Dict[str, Any], search: Dict[str, Any]) -> bool:
        operator = lower_trim(condition.get("operator") if condition.get("operator") is not None else "is_in")
        is_not_in = operator in NOT_IN_OPERATORS

        value = self.actual_value(search)
        if value is None or value == "" or (isinstance(value, list) and not value):
            return is_not_in

        expected = coalesce(condition, "values", "value")
        wanted = listed_values([] if expected is None else expected)

        if operator in COMPARE_OPERATORS:
            target = wanted[0] if wanted else None
            if target is not None and is_numeric(target) and is_numeric(value):
                actual, goal = to_float(value), to_float(target)
                return {
                    ">": actual > goal, "<": actual < goal, ">=": actual >= goal, "<=": actual <= goal,
                }.get(operator, actual == goal)
            if operator == "=":
                if isinstance(value, list):
                    return bool(set(lower_trim(v) for v in value) & set(wanted))
                return loose_in(lower_trim(value), wanted)
            return False

        if isinstance(value, list):
            overlap = set(lower_trim(v) for v in value) & set(wanted)
            return not overlap if is_not_in else bool(overlap)

        matched = loose_in(lower_trim(value), wanted)
        return not matched if is_not_in else matched


def _with_mapped_values(condition: Dict[str, Any], mapper: Callable[[Any], Any], drop_empty: bool = False) -> Dict[str, Any]:
    """The condition with its value(s) passed through mapper, as the PHP normalising matchers do."""
    condition = dict(condition)
    for key in ("value", "values"):
        if condition.get(key) is not None:
            mapped = [mapper(v) for v in as_list(condition[key])]
            condition[key] = filled(mapped) if drop_empty else mapped
    return condition


# ── Carriers ─────────────────────────────────────────────────────────────────

class AirlineMatcher(Matcher):
    def actual_value(self, search):
        raw = coalesce(search, "marketing_carrier", "airline", "marketing_airline")
        airlines = filled(raw) if isinstance(raw, list) else ([raw] if not is_empty(raw) else [])
        for seg in segments_of(search):
            if isinstance(seg, dict):
                seg_airline = coalesce(seg, "marketing_carrier", "airline", "marketing_airline")
                if not is_empty(seg_airline):
                    airlines.append(seg_airline)
        return one_or_many(airlines)


class OperatingAirlineMatcher(Matcher):
    def actual_value(self, search):
        raw = coalesce(search, "operating_carrier", "operating_airline")
        airlines = filled(raw) if isinstance(raw, list) else ([raw] if not is_empty(raw) else [])
        for seg in segments_of(search):
            if isinstance(seg, dict):
                seg_airline = coalesce(seg, "operating_carrier", "operating_airline")
                if not is_empty(seg_airline):
                    airlines.append(seg_airline)
        return one_or_many(airlines)


class PlatingCarrierMatcher(Matcher):
    def actual_value(self, search):
        value = coalesce(search, "validating_carrier", "plating_carrier")
        if isinstance(value, list):
            return one_or_many(value)
        if not is_empty(value):
            return value
        carriers = []
        for seg in segments_of(search):
            if isinstance(seg, dict):
                carrier = coalesce(seg, "validating_carrier", "plating_carrier")
                if not is_empty(carrier):
                    carriers.append(carrier)
        if carriers:
            carriers = unique(filled(carriers))
            return carriers[0] if len(carriers) == 1 else carriers
        return None


class CodeshareMatcher(Matcher):
    @staticmethod
    def _yes(v):
        return v is True or v in ("Yes", "true", "1") or (type(v) is int and v == 1)

    @staticmethod
    def _no(v):
        return v is False or v in ("No", "false", "0") or (type(v) is int and v == 0)

    def actual_value(self, search):
        value = coalesce(search, "codeshare", "is_codeshare")
        if self._yes(value):
            return "Yes"
        for seg in segments_of(search):
            if isinstance(seg, dict) and self._yes(coalesce(seg, "codeshare", "is_codeshare")):
                return "Yes"
        if value is not None:
            return "No" if self._no(value) else text(value)
        return "No"


# ── Places ───────────────────────────────────────────────────────────────────

class PlaceMatcher(Matcher):
    """Countries and airports: origin, destination, transit, any, or (countries only) point of sale."""

    def __init__(self, kind: str, context: str):
        self.kind = kind          # "country" or "airport"
        self.context = context    # "origin", "destination", "transit", "any", "pos"

    def actual_value(self, search):
        if self.context == "pos":
            pos = search.get("pos_country")
            if isinstance(pos, list):
                return None if is_empty(first(pos)) else first(pos)
            return text(pos) if not is_empty(pos) else None
        if self.context == "transit":
            return self._transits(search)
        if self.context == "any":
            return self._all(search)

        key = f"{self.context}_{self.kind}"
        value = search.get(key)
        results = filled(value) if isinstance(value, list) else ([value] if not is_empty(value) else [])
        for seg in segments_of(search):
            if isinstance(seg, dict) and not is_empty(seg.get(key)):
                results.append(seg[key])
        return one_or_many(results)

    def _transits(self, search):
        raw = search.get(f"transit_{self.kind}s")
        if raw is None:
            raw = search.get(f"transit_{self.kind}")
        if raw is None:
            raw = []
        transits = list(raw) if isinstance(raw, list) else ([raw] if not is_empty(raw) else [])
        if not transits:
            segs = segments_of(search)
            if len(segs) > 1:
                for seg in segs[:-1]:
                    if isinstance(seg, dict) and not is_empty(seg.get(f"destination_{self.kind}")):
                        transits.append(seg[f"destination_{self.kind}"])
            origins = search.get(f"origin_{self.kind}")
            origins = [] if origins is None else origins
            dests = search.get(f"destination_{self.kind}")
            dests = [] if dests is None else dests
            if isinstance(origins, list) and isinstance(dests, list) and len(origins) > 1:
                for i in range(len(origins) - 1):
                    if i < len(dests) and not is_empty(dests[i]):
                        transits.append(dests[i])
        return unique(filled(transits))

    def _all(self, search):
        places = []
        for item in (search.get(f"origin_{self.kind}"), search.get(f"destination_{self.kind}")):
            if isinstance(item, list):
                places.extend(filled(item))
            elif not is_empty(item):
                places.append(item)
        for seg in segments_of(search):
            if isinstance(seg, dict):
                for key in (f"origin_{self.kind}", f"destination_{self.kind}"):
                    if not is_empty(seg.get(key)):
                        places.append(seg[key])
        return unique(filled(places))


class BetweenMatcher(Matcher):
    """Between two countries / airports, either direction: "BD-AE", or two codes, or one code at either end."""

    def __init__(self, kind: str):
        self.kind = kind  # "country" or "airport"

    def actual_value(self, search):
        return [search.get(f"origin_{self.kind}"), search.get(f"destination_{self.kind}")]

    def _routes(self, search):
        routes = []
        raw_orig = search.get(f"origin_{self.kind}")
        raw_dest = search.get(f"destination_{self.kind}")
        origs = list(raw_orig) if isinstance(raw_orig, list) else ([raw_orig] if not is_empty(raw_orig) else [])
        dests = list(raw_dest) if isinstance(raw_dest, list) else ([raw_dest] if not is_empty(raw_dest) else [])
        for i in range(min(len(origs), len(dests))):
            o, d = lower_trim(origs[i]), lower_trim(dests[i])
            if not is_empty(o) and not is_empty(d):
                routes.append((o, d))
        if origs and dests:
            o, d = lower_trim(origs[0]), lower_trim(dests[-1])
            if not is_empty(o) and not is_empty(d):
                routes.append((o, d))

        first_orig = last_dest = None
        for seg in segments_of(search):
            if isinstance(seg, dict):
                o = lower_trim(seg.get(f"origin_{self.kind}"))
                d = lower_trim(seg.get(f"destination_{self.kind}"))
                if not is_empty(o) and not is_empty(d):
                    routes.append((o, d))
                    if first_orig is None:
                        first_orig = o
                    last_dest = d
        if not is_empty(first_orig) and not is_empty(last_dest):
            routes.append((first_orig, last_dest))
        return routes

    def match(self, condition, search):
        expected = coalesce(condition, "values", "value")
        expected = [] if expected is None else expected
        wanted = [lower_trim(v) for v in as_list(expected)]

        operator = lower_trim(condition.get("operator") if condition.get("operator") is not None else "is_in")
        is_not_in = operator in NOT_IN_OPERATORS

        routes = self._routes(search)
        if not routes:
            return is_not_in

        pairs, codes = [], []
        for value in wanted:
            parts = re.split(r"[\s\-/]+", value)
            if len(parts) == 2 and not is_empty(parts[0]) and not is_empty(parts[1]):
                pairs.append((parts[0], parts[1]))
            elif not is_empty(value.strip()):
                codes.append(value.strip())
        codes = unique(codes)

        turnaround = search.get(f"turnaround_{self.kind}")
        matched = False
        for o, d in routes:
            if o == d and not is_empty(turnaround):
                d = lower_trim(turnaround)
            if any((o == p0 and d == p1) or (o == p1 and d == p0) for p0, p1 in pairs):
                matched = True
                break
            if codes:
                if len(codes) == 1:
                    if o == codes[0] or d == codes[0]:
                        matched = True
                        break
                elif o != d and loose_in(o, codes) and loose_in(d, codes):
                    matched = True
                    break

        return not matched if is_not_in else matched


# ── Fare and journey ─────────────────────────────────────────────────────────

class JourneyTypeMatcher(Matcher):
    @staticmethod
    def normalize(value):
        if isinstance(value, list):
            value = None if is_empty(first(value)) else first(value)
        if value is None:
            return None
        clean = text(value).replace("_", "").replace("-", "").strip().lower()
        return {"return": "roundtrip", "roundtrip": "roundtrip", "multicity": "multicity", "multi": "multicity",
                "oneway": "oneway", "one": "oneway"}.get(clean, clean)

    def actual_value(self, search):
        return self.normalize(search.get("journey_type"))

    def match(self, condition, search):
        return super().match(_with_mapped_values(condition, self.normalize), search)


class RbdMatcher(Matcher):
    def actual_value(self, search):
        raw = coalesce(search, "rbd", "booking_class")
        rbds = filled(raw) if isinstance(raw, list) else ([raw] if not is_empty(raw) else [])
        for seg in segments_of(search):
            if isinstance(seg, dict):
                seg_rbd = coalesce(seg, "rbd", "booking_class")
                if not is_empty(seg_rbd):
                    rbds.append(seg_rbd)
        return one_or_many(rbds)


class CabinClassMatcher(Matcher):
    @staticmethod
    def normalize(value):
        if value is None:
            return None
        clean = text(value).replace("_", " ").replace("-", " ").strip().lower()
        return {
            "biz": "business", "business class": "business", "business": "business",
            "eco": "economy", "economy class": "economy", "economy": "economy",
            "prem eco": "premium economy", "premium": "premium economy", "premium economy": "premium economy",
            "premium economy class": "premium economy",
            "first": "first", "first class": "first",
        }.get(clean, clean)

    def actual_value(self, search):
        raw = coalesce(search, "cabin_class", "cabin", "cabinClass", "class")
        cabins = []
        for c in (raw if isinstance(raw, list) else ([raw] if not is_empty(raw) else [])):
            norm = self.normalize(c)
            if not is_empty(norm):
                cabins.append(norm)
        for seg in segments_of(search):
            if isinstance(seg, dict):
                seg_cabin = coalesce(seg, "cabin_class", "cabin")
                if not is_empty(seg_cabin):
                    norm = self.normalize(seg_cabin)
                    if not is_empty(norm):
                        cabins.append(norm)
        return one_or_many(cabins)

    def match(self, condition, search):
        return super().match(_with_mapped_values(condition, self.normalize), search)


class FlightNumberMatcher(Matcher):
    @staticmethod
    def clean(value):
        if value is None or value == "":
            return None
        return text(value).strip().replace(" ", "").replace("-", "").lower()

    def actual_value(self, search):
        raw = coalesce(search, "flight_number", "flight_numbers")
        numbers = []
        for f in (raw if isinstance(raw, list) else ([raw] if not is_empty(raw) else [])):
            cleaned = self.clean(f)
            if not is_empty(cleaned):
                numbers.append(cleaned)
        for seg in segments_of(search):
            if isinstance(seg, dict) and not is_empty(seg.get("flight_number")):
                cleaned = self.clean(seg["flight_number"])
                if not is_empty(cleaned):
                    numbers.append(cleaned)
        return one_or_many(numbers)

    def match(self, condition, search):
        return super().match(_with_mapped_values(condition, self.clean, drop_empty=True), search)


class StopsMatcher(Matcher):
    def actual_value(self, search):
        raw = coalesce(search, "stops", "max_stops")
        if isinstance(raw, list):
            numbers = [to_int(v) for v in raw if v is not None and v != ""]
            if numbers:
                return text(max(numbers))
        elif raw is not None and raw != "":
            return text(raw)

        segs = segments_of(search)
        if segs:
            stops = [to_int(seg["stops"]) for seg in segs if isinstance(seg, dict) and seg.get("stops") is not None]
            if stops:
                return text(max(stops))
            return text(max(0, len(segs) - 1))
        return "0"


class FareTypeMatcher(Matcher):
    def actual_value(self, search):
        raw = search.get("fare_type")
        raw = "published" if raw is None else raw
        types = ["all"]
        if isinstance(raw, list):
            types.extend(lower_trim(ft) for ft in raw if not is_empty(ft))
        elif not is_empty(raw):
            types.append(lower_trim(raw))
        return unique(types)


# ── Factory ──────────────────────────────────────────────────────────────────

def _matchers() -> Dict[str, Matcher]:
    table = {}

    def add(names, matcher):
        for name in names:
            table[name] = matcher

    add(["airline", "airlines", "carrier", "carriers", "marketing_carrier"], AirlineMatcher())
    add(["operating_airline", "operating_airlines", "operating_carrier"], OperatingAirlineMatcher())
    add(["codeshare"], CodeshareMatcher())
    add(["plating_carrier"], PlatingCarrierMatcher())
    add(["origin_country"], PlaceMatcher("country", "origin"))
    add(["destination_country"], PlaceMatcher("country", "destination"))
    add(["transit_country"], PlaceMatcher("country", "transit"))
    add(["country", "countries"], PlaceMatcher("country", "any"))
    add(["pos_country"], PlaceMatcher("country", "pos"))
    add(["origin_airport"], PlaceMatcher("airport", "origin"))
    add(["destination_airport"], PlaceMatcher("airport", "destination"))
    add(["transit_airport"], PlaceMatcher("airport", "transit"))
    add(["airport", "airports"], PlaceMatcher("airport", "any"))
    add(["journey_type"], JourneyTypeMatcher())
    add(["rbd", "booking_class"], RbdMatcher())
    add(["cabin_class"], CabinClassMatcher())
    add(["flight_number", "flight_numbers"], FlightNumberMatcher())
    add(["stops"], StopsMatcher())
    add(["between_countries"], BetweenMatcher("country"))
    add(["between_airports", "route"], BetweenMatcher("airport"))
    add(["fare_type"], FareTypeMatcher())
    return table


MATCHERS = _matchers()


def matcher_for(condition_type: Any) -> Optional[Matcher]:
    """The matcher for a condition type (exact name, as in PHP), or None when unknown."""
    return MATCHERS.get(condition_type) if isinstance(condition_type, str) else None
