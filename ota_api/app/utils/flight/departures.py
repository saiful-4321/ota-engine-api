"""
app/utils/flight/departures.py

Has a flight departed? Booking segments store `departure_datetime` as the airline gives it: the local
time at the departure airport, without an offset. Comparing that with UTC (or with the server clock)
is wrong by the airport's UTC offset — a DAC 09:00 flight looked unflown until 15:00 Dhaka time.

Here the local departure is converted to UTC with the airport's time zone (`airports.timezone`, the
same table the back office reads) and compared with the current UTC time. An airport without a known
time zone falls back to the business time zone (Asia/Dhaka, the back office's app timezone), so the
engine and the back office decide the same way.
"""

import datetime
from typing import Any, Dict, Iterable, Optional

import pytz

DEFAULT_TZ = "Asia/Dhaka"


def _zone(name: Optional[str]):
    try:
        return pytz.timezone(str(name)) if name else pytz.timezone(DEFAULT_TZ)
    except Exception:
        return pytz.timezone(DEFAULT_TZ)


def departure_utc(departure_local: Optional[datetime.datetime], tz_name: Optional[str]) -> Optional[datetime.datetime]:
    """The airport-local departure as a naive UTC datetime (None when unknown)."""
    if not isinstance(departure_local, datetime.datetime):
        return None
    if departure_local.tzinfo is not None:
        return departure_local.astimezone(pytz.utc).replace(tzinfo=None)
    try:
        local = _zone(tz_name).localize(departure_local, is_dst=None)
    except Exception:          # ambiguous / non-existent local time around a DST change
        local = _zone(tz_name).localize(departure_local, is_dst=False)
    return local.astimezone(pytz.utc).replace(tzinfo=None)


def has_departed(departure_local: Optional[datetime.datetime], tz_name: Optional[str],
                 now_utc: Optional[datetime.datetime] = None) -> bool:
    """True when the flight's departure (airport-local) is in the past. Unknown departure → False."""
    dep = departure_utc(departure_local, tz_name)
    if dep is None:
        return False
    now = now_utc or datetime.datetime.utcnow()
    if now.tzinfo is not None:
        now = now.astimezone(pytz.utc).replace(tzinfo=None)
    return dep <= now


def airport_timezones(db: Any, codes: Iterable[Optional[str]]) -> Dict[str, str]:
    """IATA code → time zone name from `airports` (codes without one are left out). Never raises."""
    wanted = sorted({str(c).upper() for c in codes if c})
    if not wanted:
        return {}
    try:
        from sqlalchemy import bindparam, text
        rows = db.execute(text("SELECT iata_code, timezone FROM airports WHERE iata_code IN :codes")
                          .bindparams(bindparam("codes", expanding=True)), {"codes": wanted})
        return {str(r[0]).upper(): str(r[1]) for r in rows if r[0] and r[1]}
    except Exception:
        return {}
