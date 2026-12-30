"""
app/helpers/flight/booking_lock.py

One job at a time per PNR. Two clicks, two tabs or two users must never issue the same booking twice, or cancel
it while its ticket is being made.
"""

import functools
from contextlib import contextmanager

from app.helpers.common import write_log
from app.helpers.flight import outcomes
from app.utils.flight.errors import BookingBusyError
from app.utils.redis_utils import redis_helper

LOCK_KEY = "flight_booking_lock:{pnr}"
LOCK_SECONDS = 15 * 60      # longer than the slowest job; it only matters when the engine stops half-way


@contextmanager
def only_one(key: str, busy_message: str):
    """Runs the block unless another request is inside it with the same key."""
    if not redis_helper.set_if_absent(key, 1, LOCK_SECONDS):
        raise BookingBusyError(busy_message)
    try:
        yield
    finally:
        _unlock(key)


def one_at_a_time(job):
    """For a workflow whose first argument is a request with a `pnr`: refused while another one runs on that PNR."""
    @functools.wraps(job)
    def locked(request, *args, **kwargs):
        with only_one(_lock_key(request.pnr), f"Another request is already working on PNR {request.pnr}. Wait for it to finish, "
                           f"then check the booking before trying again."):
            return job(request, *args, **kwargs)
    return locked


def is_busy(pnr: str) -> bool:
    """A job is running on this PNR now."""
    return redis_helper.get_data(_lock_key(pnr)) is not None


def _lock_key(pnr: str) -> str:
    return LOCK_KEY.format(pnr=str(pnr).strip().upper())


def _unlock(key: str) -> None:
    """The job is done, so a failure here must not hide its result: the lock then ends by itself."""
    try:
        redis_helper.delete_key(key)
    except Exception as exc:
        write_log(f"Could not remove {key}: {exc}", source="flight.booking_lock", type="warning")


def refuse_while_checking(snapshot) -> None:
    """An earlier issue or reissue has no clear answer yet: a ticket may exist, so nothing may be built on top of it."""
    if snapshot and snapshot.get("booking_id") and outcomes.is_open(int(snapshot["booking_id"])):
        raise BookingBusyError("The last ticket request on this booking is still being checked with the airline, so "
                               "nothing was changed. Wait until the result is confirmed. Our staff can see it in "
                               "Pending Outcomes.")
