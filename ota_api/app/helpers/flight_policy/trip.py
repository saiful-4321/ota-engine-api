"""
A trip as the policies read it: where it starts, where it goes, where it changes plane.

The back office has the same class in app/Modules/Policy/Support/Trip.php. Both run the cases in
tests/fixtures/flight-policy/cases.json: change them together.
"""

import datetime
import re
from typing import Any, Callable, Dict, List, Optional

FROM_HOME = "from_bd"
TO_HOME = "to_bd"
SOTO = "soto"

STOPOVER_HOURS = 24

CABINS = {
    "y": "economy", "m": "economy", "eco": "economy", "economy class": "economy",
    "s": "premium economy", "w": "premium economy", "prem eco": "premium economy",
    "premium": "premium economy", "premium economy class": "premium economy",
    "c": "business", "j": "business", "d": "business", "biz": "business", "business class": "business",
    "f": "first", "p": "first", "first class": "first",
}

JOURNEYS = {"return": "roundtrip", "roundtrip": "roundtrip", "multi": "multicity", "multicity": "multicity",
            "one": "oneway", "oneway": "oneway"}

Segment = Dict[str, Any]
Leg = List[Segment]


# ── One spelling for every value ─────────────────────────────────────────────

def code(value: Any) -> Optional[str]:
    return str(value).strip().upper() or None if isinstance(value, (str, int)) else None


def cabin(value: Any) -> str:
    name = str(value).replace("_", " ").replace("-", " ").strip().lower()
    return CABINS.get(name, name)


def flight_number(value: Any) -> str:
    """"SV-0803" and "SV 803" are the same flight."""
    number = re.sub(r"[^A-Z0-9]", "", str(value).upper())
    if number.isdigit():
        return number.lstrip("0") or "0"
    parts = re.match(r"^([A-Z][A-Z0-9]|[0-9][A-Z])0*(\d.*)$", number)
    return parts.group(1) + parts.group(2) if parts else number


def _airline_and_digits(number: str):
    """ "SV803" → ("SV", "803"); "803" → (None, "803"); anything else is kept whole."""
    if number.isdigit():
        return None, number
    parts = re.match(r"^([A-Z][A-Z0-9]|[0-9][A-Z])(\d+[A-Z]?)$", number)
    return (parts.group(1), parts.group(2)) if parts else (None, number)


def journey(value: Any) -> Optional[str]:
    value = (value[0] if value else None) if isinstance(value, list) else value
    name = re.sub(r"[_\- ]", "", str(value or "")).lower()
    return JOURNEYS.get(name, name) or None


def as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def clean(values: List[Any]) -> List[Any]:
    """Without blanks and repeats, in the same order."""
    return list(dict.fromkeys(v for v in values if v is not None and v != ""))


def _time(value: Any) -> Optional[datetime.datetime]:
    if not value:
        return None
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.datetime.fromisoformat(str(value).replace("Z", "")[:19].strip())
    except ValueError:
        return None


class Trip:
    def __init__(self, search: Dict[str, Any], country_of: Callable[[str], Optional[str]], home: str = "BD"):
        self._search = search
        self._country_of = country_of
        self._home = home
        self._segments = [self._with_countries(s) for s in self._raw_segments()]
        self._legs = self._split_into_legs()

    # ── What the conditions ask for ──────────────────────────────────────

    def values(self, kind: str) -> List[Any]:
        """The trip's values for one condition type."""
        read = {
            "airline": self._marketing_airlines,
            "operating_airline": self._operating_airlines,
            "plating_carrier": self._plating_carriers,
            "any_airline": lambda: self._marketing_airlines() + self._operating_airlines() + self._plating_carriers(),
            "codeshare": lambda: ["yes" if self._is_codeshare() else "no"],
            "flight_number": self._flight_numbers,
            "trip_group": lambda: [self.group()],
            "origin_country": lambda: [self._start("country")],
            "origin_airport": lambda: [self._start("airport")],
            "destination_country": lambda: self._destinations("country"),
            "destination_airport": lambda: self._destinations("airport"),
            "transit_country": lambda: self._transits("country"),
            "transit_airport": lambda: self._transits("airport"),
            "country": lambda: self._anywhere("country"),
            "airport": lambda: self._anywhere("airport"),
            "between_countries": lambda: self._leg_pairs("country"),
            "between_airports": lambda: self._leg_pairs("airport"),
            "cabin_class": lambda: [cabin(c) for c in self._listed("cabin_class", "cabin")],
            "rbd": lambda: self._listed("rbd", "booking_class"),
            "stops": lambda: [self._stops()],
        }[kind]
        return clean(read())

    def group(self) -> Optional[str]:
        start = self._start("country")
        if not start:
            return None
        if start == self._home:
            return FROM_HOME
        return TO_HOME if self._home in self._anywhere("country") else SOTO

    def journey_type(self) -> Optional[str]:
        given = journey(self._search.get("journey_type"))
        if given or not self._legs:
            return given
        if len(self._legs) == 1:
            return "oneway"
        return "roundtrip" if len(self._legs) == 2 and self._goes_home(1) and self._turns_back_where_it_went() else "multicity"

    def summary(self) -> Dict[str, Any]:
        def places(read):
            return {"airport": read("airport"), "country": read("country")}

        return {
            "group": self.group(), "starts": places(self._start), "destinations": places(self._destinations),
            "transits": places(self._transits), "journey_type": self.journey_type(), "stops": self._stops(),
        }

    # ── Places ───────────────────────────────────────────────────────────

    def _start(self, kind: str) -> Optional[str]:
        return self._legs[0][0][f"origin_{kind}"] if self._legs else None

    def _destinations(self, kind: str) -> List[str]:
        """Where the traveller is going: the end of every leg, without the flight back home."""
        away = [leg for i, leg in enumerate(self._legs) if not self._goes_home(i)]
        return clean([leg[-1][f"destination_{kind}"] for leg in away or self._legs])

    def _transits(self, kind: str) -> List[str]:
        """Where the traveller changes plane, or the plane stops on the way."""
        places = [] if self._segments else self._given_transits(kind)
        for leg in self._legs:
            for index, segment in enumerate(leg):
                if index:
                    places += [segment[f"origin_{kind}"], leg[index - 1][f"destination_{kind}"]]
                places += self._stop_points(segment, kind)
        return clean(places)

    def _anywhere(self, kind: str) -> List[str]:
        ends = [place for leg in self._legs for place in (leg[0][f"origin_{kind}"], leg[-1][f"destination_{kind}"])]
        return clean(self._transits(kind) + ends)

    def _leg_pairs(self, kind: str) -> List[str]:
        """"BD-AE" for every leg."""
        ends = [(leg[0][f"origin_{kind}"], leg[-1][f"destination_{kind}"]) for leg in self._legs]
        return [f"{start}-{end}" for start, end in ends if start and end]

    def _turns_back_where_it_went(self) -> bool:
        """The way back starts where the way out ended (same airport or country). DAC-DXB then DOH-DAC is an open jaw."""
        out_end, back_start = self._legs[0][-1], self._legs[1][0]
        airport = out_end["destination_airport"]
        if airport and airport == back_start["origin_airport"]:
            return True
        country = out_end["destination_country"]
        return bool(country) and country == back_start["origin_country"]

    def _goes_home(self, index: int) -> bool:
        if index == 0:
            return False
        leg = self._legs[index]
        airport = leg[-1]["destination_airport"]
        if airport and airport == self._start("airport"):
            return True
        country = leg[-1]["destination_country"]
        return bool(country) and country == self._start("country") and leg[0]["origin_country"] != country

    # ── Airlines, cabins, stops ──────────────────────────────────────────

    def _marketing_airlines(self) -> List[str]:
        return self._listed("marketing_carrier", "airline")

    def _operating_airlines(self) -> List[str]:
        return self._listed("operating_carrier", "operating_airline") or self._marketing_airlines()

    def _plating_carriers(self) -> List[str]:
        return self._listed("plating_carrier", "validating_carrier") or self._marketing_airlines()

    def _is_codeshare(self) -> bool:
        given = self._search.get("codeshare")
        if given not in (None, ""):
            return str(given).lower() in ("1", "yes", "true")
        for segment in self._segments or [self._search]:
            marketing = code(segment.get("marketing_carrier") or segment.get("airline"))
            operating = code(segment.get("operating_carrier") or segment.get("operating_airline"))
            if marketing and operating and marketing != operating:
                return True
        return False

    def _flight_numbers(self) -> List[str]:
        """
        Both "203" and "SV203", so a policy may be written either way, whether the supplier sends
        "203" or "SV-0203".
        """
        numbers = []
        for segment in self._segments or [self._search]:
            for raw in as_list(segment.get("flight_number")):
                number = flight_number(raw)
                prefix, digits = _airline_and_digits(number)
                airline = prefix or code(segment.get("marketing_carrier") or segment.get("airline"))
                numbers += [digits, f"{airline}{digits}" if airline else None]
        return numbers

    def _stops(self) -> int:
        """The most stops on any one leg."""
        if not self._segments:
            return max([0] + [int(s) for s in as_list(self._search.get("stops")) if str(s).isdigit()])
        return max(len(leg) - 1 + sum(len(self._stop_points(s, "airport")) for s in leg) for leg in self._legs)

    # ── Reading the input ────────────────────────────────────────────────

    def _raw_segments(self) -> List[Segment]:
        return [s for s in self._search.get("segments") or []
                if isinstance(s, dict) and (s.get("origin_airport") or s.get("origin_country"))]

    def _with_countries(self, segment: Segment) -> Segment:
        segment = dict(segment)
        for side in ("origin", "destination"):
            airport = code(segment.get(f"{side}_airport"))
            segment[f"{side}_airport"] = airport
            segment[f"{side}_country"] = code(segment.get(f"{side}_country")) or (
                self._country_of(airport) if airport else None)
        return segment

    def _split_into_legs(self) -> List[Leg]:
        """A leg ends where the supplier says so, where the route breaks, or where the stay is a day or more."""
        if not self._segments:
            return self._legs_from_places()
        legs: List[Leg] = []
        for index, segment in enumerate(self._segments):
            if index == 0 or self._starts_new_leg(self._segments[index - 1], segment):
                legs.append([])
            legs[-1].append(segment)
        return self._split_return(legs[0]) if len(legs) == 1 else legs

    def _starts_new_leg(self, before: Segment, after: Segment) -> bool:
        wait = self._wait_hours(before, after)
        return (before.get("leg") != after.get("leg")
                or before["destination_airport"] != after["origin_airport"]
                or (wait is not None and wait >= STOPOVER_HOURS))

    def _split_return(self, leg: Leg) -> List[Leg]:
        """There and back in one piece: it turns around at the longest wait, or halfway when the times are unknown."""
        start = leg[0]["origin_airport"]
        if len(leg) < 2 or not start or start != leg[-1]["destination_airport"]:
            return [leg]
        waits = [self._wait_hours(before, after) for before, after in zip(leg, leg[1:])]
        turn = (len(leg) + 1) // 2 if None in waits else waits.index(max(waits)) + 1
        return [leg[:turn], leg[turn:]]

    @staticmethod
    def _wait_hours(before: Segment, after: Segment) -> Optional[float]:
        arrived, leaves = _time(before.get("arrival_at")), _time(after.get("departure_at"))
        return (leaves - arrived).total_seconds() / 3600 if arrived and leaves else None

    def _legs_from_places(self) -> List[Leg]:
        """No segments: one leg for each from/to pair."""
        places = {f"{side}_{kind}": [code(v) for v in as_list(self._search.get(f"{side}_{kind}"))]
                  for side in ("origin", "destination") for kind in ("airport", "country")}
        return [[self._with_countries({k: v[i] if i < len(v) else None for k, v in places.items()})]
                for i in range(max(len(v) for v in places.values()))]

    def _given_transits(self, kind: str) -> List[str]:
        plural = "countries" if kind == "country" else "airports"
        places = as_list(self._search.get(f"transit_{plural}") or self._search.get(f"transit_{kind}"))
        if not places and kind == "country":
            places = [self._country_of(airport) for airport in self._given_transits("airport")]
        return clean([code(p) for p in places])

    def _stop_points(self, segment: Segment, kind: str) -> List[str]:
        """Where this flight lands on the way without a plane change."""
        stops = segment.get("stops") if isinstance(segment.get("stops"), list) else []
        airports = clean([code(s.get("code") or s.get("airport") if isinstance(s, dict) else s) for s in stops])
        return airports if kind == "airport" else clean([self._country_of(a) for a in airports])

    def _listed(self, *keys: str) -> List[str]:
        """A field of every segment; without segments, or when they do not carry it, the one given for the whole trip."""
        def read(source: Dict[str, Any]) -> List[Optional[str]]:
            value = next((source[key] for key in keys if source.get(key)), None)
            return [code(v) for v in as_list(value)]

        from_segments = clean([value for segment in self._segments for value in read(segment)])
        return from_segments or clean(read(self._search))
