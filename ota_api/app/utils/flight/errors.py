"""
app/utils/flight/errors.py

Typed exceptions for the flight stack. The controller maps each type to an HTTP status:

  ValueError                  → 400  (bad input from the caller)
  PriceChangedError           → 409  (fare moved since the customer confirmed it)
  ExchangeInProgressError     → 409  (the same exchange quote is being confirmed by another request)
  BookingBusyError            → 409  (another request works on the PNR, or its last ticket request is being checked)
  PolicyBlockedError          → 403  (closed for sale by a sales policy)
  OperationNotSupportedError  → 501  (provider integration does not support the operation)
  SupplierError               → 502  (provider rejected / failed the call)
  anything else               → 500  (bug in our code)
"""

from contextlib import contextmanager
from typing import Any, Dict, List, Optional

import requests
from urllib3.exceptions import NewConnectionError


class SupplierError(Exception):
    """
    The supplier (Sabre / Travelport / ...) rejected or failed the request.

    `outcome_unknown` is read by finance.hooks.is_unknown_outcome: True when the action may have happened,
    False when it certainly did not, None when nobody said (the message decides).
    """

    def __init__(self, message: str = "", outcome_unknown: Optional[bool] = None):
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


@contextmanager
def no_ticket_yet():
    """For steps before the call that makes the ticket (login, price, payment): a failure here is never unknown."""
    try:
        yield
    except Exception as exc:
        exc.outcome_unknown = False
        raise


def may_have_arrived(exc: requests.exceptions.RequestException) -> bool:
    """False only when no connection was opened, so the supplier never got the request."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return False
    cause = exc.args[0] if exc.args else None
    return not isinstance(getattr(cause, "reason", None), NewConnectionError)


class OperationNotSupportedError(Exception):
    """The operation is not available for this supplier integration."""


class PartialExchangeError(SupplierError):
    """
    The itinerary was changed and the reissue price record (PQR) stored, but the new ticket was
    not issued. `pqr_number` lets the confirm step retry only the reissue — never the exchange.
    """

    def __init__(self, message: str, pqr_number: Any = None, outcome_unknown: Optional[bool] = None):
        super().__init__(message, outcome_unknown)
        self.pqr_number = pqr_number


class PolicyBlockedError(Exception):
    """A sales policy of the back office closes this flight for the agency (app/helpers/flight_policy)."""

    def __init__(self, message: str, policy_id: Optional[int] = None, suggested_airlines: Optional[List[str]] = None):
        super().__init__(message)
        self.policy_id = policy_id
        self.suggested_airlines = suggested_airlines or []


class PriceChangedError(Exception):
    """
    Raised by the price guard when the live supplier price differs from the amount
    the customer confirmed. `quote` carries the fresh price so the client can ask the
    customer to accept it and resend with the new confirmed amount.
    """

    def __init__(self, message: str, quote: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.quote = quote or {}


class BookingBusyError(Exception):
    """Another request is working on this booking, or its last ticket request has no clear answer yet."""


class ExchangeInProgressError(Exception):
    """A second confirm of the same exchange quote arrived while the first one is still running (double submit)."""
