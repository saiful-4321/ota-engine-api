"""One clock for everything we store: Dhaka time, the time zone the back office reads the same tables in."""

import datetime

import pytz

LOCAL_TZ = pytz.timezone("Asia/Dhaka")


def local_now() -> datetime.datetime:
    return datetime.datetime.now(LOCAL_TZ).replace(tzinfo=None, microsecond=0)


def to_utc(local: datetime.datetime) -> datetime.datetime:
    """A stored (Dhaka) time in UTC."""
    return LOCAL_TZ.localize(local).astimezone(pytz.utc).replace(tzinfo=None)
