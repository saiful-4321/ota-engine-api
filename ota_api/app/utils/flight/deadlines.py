"""
app/utils/flight/deadlines.py

Finds the ticketing deadline of a PNR in a supplier response, for any supplier:

  1. structured fields (Travelport Reservation.TicketingDeadline, ticketingTimeLimit, …)
  2. airline messages in SSR / OSI / remark text — airlines rarely use a field; they add
     "SSR ADTK … TKT BY 12NOV 2359 OTHERWISE WILL BE XXLD", "TKTL 12NOV/1800", "TTL 14NOV25 1200" …

Airline times are local to the airline's office and seldom carry a time zone, so a text deadline is
reported as written (naive local time) with `time_reference` saying so. Some do say it is UTC
("TTL FOR AUTO CANX FIXED FOR 24DEC26 AT 0154 GMT"); `in_local_time` turns those into local time.
"""

import datetime
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

_STRUCTURED_KEYS = (
    "TicketingDeadline", "ticketingDeadline", "ticketingTimeLimit", "TicketingTimeLimit", "TKT_TimeLimit",
    "PaymentTimeLimit", "paymentTimeLimit", "PaymentTimeLimitAir", "timeLimit", "TimeLimit",
)
_TEXT_KEYS = ("message", "text", "Text", "freeText", "FreeText", "value", "content", "remark", "Remark")
_MONTHS = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}
# Words that make a dated message a ticketing deadline (not e.g. a date of birth or a flight date)
_DEADLINE_WORDS = re.compile(r"\b(ADTK|TKTL|TKT\s*TL|TTL|TKT|TICKET(?:ING|ED)?|ISSUE[D]?|XXLD|XLD|AUTO\s*CXL|CANCEL+ED|OTHERWISE|PLS\s+TKT)\b")
_DATE = re.compile(
    r"(?<![A-Z0-9])(?P<day>\d{1,2})\s?(?P<mon>JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(?P<year>\d{2}(?:\d{2})?)?"
    r"(?:(?:\s*[/ ]\s*|\s+AT\s+|\s*)(?P<time>(?:[01]\d|2[0-3]):?[0-5]\d))?(?![0-9])"
)

_UTC_AFTER = re.compile(r"\s*(?:GMT|UTC|Z)\b")


def _parse_iso(value: str) -> Optional[datetime.datetime]:
    v = str(value).strip().replace("Z", "+00:00")
    for candidate in (v, v[:19], v[:16], v[:10]):
        try:
            dt = datetime.datetime.fromisoformat(candidate)
            return dt.astimezone(datetime.timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            continue
    return None


def _walk(obj: Any) -> Iterable[tuple]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk(item)


def _text_date(match: "re.Match", today: datetime.date) -> Optional[datetime.datetime]:
    day, month = int(match.group("day")), _MONTHS[match.group("mon")]
    year_txt = match.group("year")
    hhmm = (match.group("time") or "2359").replace(":", "")
    try:
        hour, minute = int(hhmm[:2]), int(hhmm[2:])
        if year_txt:
            year = int(year_txt) if len(year_txt) == 4 else 2000 + int(year_txt)
            return datetime.datetime(year, month, day, hour, minute)
        # No year: the nearest such date that is not long past (deadlines are near the booking date)
        candidate = datetime.datetime(today.year, month, day, hour, minute)
        if candidate.date() < today - datetime.timedelta(days=60):
            candidate = candidate.replace(year=today.year + 1)
        return candidate
    except ValueError:
        return None


def deadlines_from_text(text: str, today: Optional[datetime.date] = None) -> List[Tuple[datetime.datetime, bool]]:
    """(deadline, is it UTC) for each one stated in an airline message (empty when it is not a deadline message)."""
    upper = " ".join(str(text or "").upper().split())
    if not upper or not _DEADLINE_WORDS.search(upper):
        return []
    today = today or datetime.date.today()
    found = [(_text_date(m, today), bool(m.group("time") and _UTC_AFTER.match(upper, m.end()))) for m in _DATE.finditer(upper)]
    return [(deadline, is_utc) for deadline, is_utc in found if deadline]


def find_deadlines(response: Any, today: Optional[datetime.date] = None) -> List[Dict[str, Any]]:
    """
    Every ticketing deadline found in a supplier PNR response, earliest first:
    [{"deadline": datetime, "source": "supplier_field" | "airline_message", "field" | "text": …}]
    """
    found: List[Dict[str, Any]] = []
    seen = set()
    for key, value in _walk(response):
        if key in _STRUCTURED_KEYS and isinstance(value, str):
            dt = _parse_iso(value)
            if dt and ("field", dt) not in seen:
                seen.add(("field", dt))
                found.append({"deadline": dt, "source": "supplier_field", "field": key,
                              "time_reference": "UTC" if value.endswith("Z") or "+" in value[10:] else "as returned by the supplier"})
        elif key in _TEXT_KEYS and isinstance(value, str):
            for dt, is_utc in deadlines_from_text(value, today):
                if ("text", dt, value) not in seen:
                    seen.add(("text", dt, value))
                    found.append({"deadline": dt, "source": "airline_message", "text": value.strip()[:200],
                                  "time_reference": "UTC" if is_utc else "airline local time"})
    return sorted(found, key=lambda d: d["deadline"])


def in_local_time(found: Dict[str, Any], utc_offset: datetime.timedelta) -> datetime.datetime:
    """One result of find_deadlines as local time."""
    return found["deadline"] + utc_offset if found.get("time_reference") == "UTC" else found["deadline"]


def parse_duration_minutes(value: Any) -> Optional[int]:
    """'90', '90m', '2h', '1d', '1 day', '24 hours' → minutes. None when empty or unreadable."""
    if value in (None, ""):
        return None
    m = re.match(r"^\s*(\d+)\s*(m|min|mins|minutes?|h|hr|hrs|hours?|d|days?)?\s*$", str(value).strip().lower())
    if not m:
        return None
    n, unit = int(m.group(1)), (m.group(2) or "m")[0]
    return n * {"m": 1, "h": 60, "d": 1440}[unit]
