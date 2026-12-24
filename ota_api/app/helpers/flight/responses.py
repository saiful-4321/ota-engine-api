"""
app/helpers/flight/responses.py

HTTP error mapping for the flight endpoints:

  PermissionError             → 403  (caller may not act on this PNR — see access.py)
  WalletError                 → its status: 402 insufficient funds, 422 frozen / no wallet / no rate …
                                (error_code=WALLET_<REASON>, plus available / required for 402)
  ValueError                  → 400
  PriceChangedError           → 409  (body carries error_code=PRICE_CHANGED and the fresh `quote`)
  ExchangeInProgressError     → 409  (error_code=EXCHANGE_IN_PROGRESS — the same quote is already being confirmed)
  PolicyBlockedError          → 403  (error_code=POLICY_BLOCKED, policy_id, suggested_airlines)
  OperationNotSupportedError  → 501
  SupplierError               → 502
  anything else               → 500  (logged; internals are not leaked)
"""

import functools

from fastapi.responses import JSONResponse

from app.helpers.common import write_log
from app.helpers.finance.wallets import WalletError
from app.helpers.flight import user_errors
from app.utils.flight.errors import (
    BookingBusyError, ExchangeInProgressError, OperationNotSupportedError, PolicyBlockedError, PriceChangedError,
    SupplierError,
)
from app.utils.flight import format_error_response


def _with_user_error(body: dict, exc: Exception, operation, internal: bool = False) -> dict:
    """Adds user_message / error_code / reference / raw_detail; `message` stays as it was (clients match on it)."""
    info = user_errors.describe(exc, operation, internal=internal)
    log_detail = info.pop("_log_detail")
    write_log(f"[{info['reference']}] {info['error_code']} op={operation or '-'} | {log_detail}",
              source="ApiController", type="error")
    body.update(info)
    return body


def error_response(exc: Exception, operation: str = None) -> JSONResponse:
    if isinstance(exc, PriceChangedError):
        body = format_error_response(exc)
        body.update({"error_code": "PRICE_CHANGED", "quote": exc.quote})
        return JSONResponse(status_code=409, content=body)
    if isinstance(exc, ExchangeInProgressError):
        body = format_error_response(exc)
        body.update({"error_code": "EXCHANGE_IN_PROGRESS",
                     "user_message": "This exchange is already being processed. Wait for it to finish and check "
                                     "the booking before trying again."})
        return JSONResponse(status_code=409, content=body)
    if isinstance(exc, BookingBusyError):
        body = format_error_response(exc)
        body.update({"error_code": "BOOKING_BUSY", "user_message": str(exc)})
        return JSONResponse(status_code=409, content=body)
    if isinstance(exc, PolicyBlockedError):
        body = format_error_response(exc)
        body.update({"error_code": "POLICY_BLOCKED", "user_message": str(exc), "policy_id": exc.policy_id,
                     "suggested_airlines": exc.suggested_airlines})
        return JSONResponse(status_code=403, content=body)
    if isinstance(exc, PermissionError):
        return JSONResponse(status_code=403, content=format_error_response(exc))
    if isinstance(exc, WalletError):
        body = format_error_response(exc)
        body.update({"error_code": f"WALLET_{exc.code.upper()}", **exc.details})
        return JSONResponse(status_code=exc.http_status, content=body)
    if isinstance(exc, ValueError):
        # Our own refusal (eligibility, bad input): already worded for the agent
        body = format_error_response(exc)
        body.setdefault("user_message", str(exc))
        return JSONResponse(status_code=400, content=body)
    if isinstance(exc, OperationNotSupportedError):
        return JSONResponse(status_code=501, content=format_error_response(exc))
    if isinstance(exc, SupplierError):
        return JSONResponse(status_code=502, content=_with_user_error(format_error_response(exc), exc, operation))
    # Shared by the flight and finance endpoints, so the public message names neither.
    body = format_error_response(Exception("Internal error in the OTA engine while processing the request. "
                                           "Nothing was changed; please try again or contact support."))
    return JSONResponse(status_code=500, content=_with_user_error(body, exc, operation, internal=True))


def handle_errors(func):
    """Endpoint decorator: turns any exception into the mapped JSON error response."""
    operation = user_errors.operation_from_name(func.__name__)

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            return error_response(exc, operation)
    return wrapper
