"""
Passenger checks made before a booking reaches the airline, so the airline never sends us an ADM for them:

  age          an adult is 12 or older and a child 2 to 11 on the first flight; an infant is under 2 on the last.
               Who turns 2 during the trip flies as a child: a lap infant needs a seat from that day
  passport     a trip that leaves Bangladesh needs a passport, valid 6 months after the first flight and
               until the last one
  once         the same person or passport can't be in a booking twice: airlines cancel duplicate names
"""

import datetime
from typing import Any, Callable, Dict, List, Optional

from app.helpers.flight_policy.service import trip_moment
from app.helpers.pricing.flight_fare import airport_countries, read_segment

HOME_COUNTRY = "BD"
ADULT_AGE = 12
CHILD_AGE = 2
PASSPORT_MONTHS = 6
AGE_LIMITS = {"ADT": (ADULT_AGE, None), "CNN": (CHILD_AGE, ADULT_AGE), "CHD": (CHILD_AGE, ADULT_AGE)}
TYPE_NAMES = {"ADT": "an adult", "CNN": "a child", "CHD": "a child", "INF": "an infant"}


def check_passengers(passengers: List[Any], segments: List[Dict[str, Any]],
                     country_of: Callable[[Optional[str]], Optional[str]] = airport_countries.country_of) -> None:
    """Raises ValueError, naming the passenger, for the first passenger who can't fly as booked."""
    first_day, last_day = _travel_days(segments)
    abroad = _leaves_home(segments, country_of)
    _check_nobody_is_twice(passengers)
    for pax in passengers:
        name = f"{pax.first_name} {pax.last_name}"
        _check_age(name, pax, first_day, last_day)
        if abroad:
            _check_passport(name, pax, first_day, last_day)


def _check_nobody_is_twice(passengers: List[Any]) -> None:
    seen = set()
    for pax in passengers:
        name = f"{pax.first_name} {pax.last_name}"
        person = (" ".join(name.upper().split()), str(pax.date_of_birth)[:10])
        passport = (pax.document_number or "").strip().upper()
        if person in seen or (passport and passport in seen):
            raise ValueError(f"{name} is in this booking twice. Every passenger needs their own name and passport.")
        seen.update({person, passport})


def age_on(birth: datetime.date, day: datetime.date) -> int:
    """Whole years: a passenger born on 2014-06-15 is 11 on 2026-06-14 and 12 on 2026-06-15."""
    return day.year - birth.year - ((day.month, day.day) < (birth.month, birth.day))


def _check_age(name: str, pax: Any, first_day: datetime.date, last_day: datetime.date) -> None:
    birth = _date(pax.date_of_birth)
    if pax.passenger_type == "INF":
        if age_on(birth, last_day) >= CHILD_AGE:
            raise ValueError(f"{name} is 2 or older on {last_day}, so can't fly as an infant. Book a child seat.")
        return
    low, high = AGE_LIMITS[pax.passenger_type]
    age = age_on(birth, first_day)
    if pax.passenger_type != "ADT" and age_on(birth, last_day) == CHILD_AGE:
        return
    if age < low or (high is not None and age >= high):
        right = "an adult" if age >= ADULT_AGE else "a child" if age >= CHILD_AGE else "an infant"
        raise ValueError(f"{name} is {age} on {first_day}, so must be booked as {right}, "
                         f"not {TYPE_NAMES[pax.passenger_type]}.")


def _check_passport(name: str, pax: Any, first_day: datetime.date, last_day: datetime.date) -> None:
    if not pax.document_number:
        raise ValueError(f"{name} needs a passport number: the trip leaves Bangladesh.")
    expiry = _date(pax.document_expiry)
    needed = max(_add_months(first_day, PASSPORT_MONTHS), last_day)
    if expiry < needed:
        raise ValueError(f"{name}'s passport expires on {expiry}. For this trip it must be valid until {needed} "
                         f"(6 months after the first flight).")


def _travel_days(segments: List[Dict[str, Any]]):
    """First and last flight dates; today when the segments carry no date."""
    days = [_date(moment) for moment in (trip_moment(seg, "departure") for seg in segments) if moment]
    today = datetime.date.today()
    return (min(days), max(days)) if days else (today, today)


def _leaves_home(segments: List[Dict[str, Any]], country_of) -> bool:
    """True when any airport is outside Bangladesh, or its country is unknown."""
    for seg in segments:
        flight = read_segment(seg)
        for airport in (flight["origin_airport"], flight["destination_airport"]):
            if country_of(airport) != HOME_COUNTRY:
                return True
    return False


def _date(value: Any) -> datetime.date:
    return datetime.date.fromisoformat(str(value)[:10])


def _add_months(day: datetime.date, months: int) -> datetime.date:
    month = day.month - 1 + months
    year, month = day.year + month // 12, month % 12 + 1
    last_of_month = (datetime.date(year + month // 12, month % 12 + 1, 1) - datetime.timedelta(days=1)).day
    return datetime.date(year, month, min(day.day, last_of_month))
