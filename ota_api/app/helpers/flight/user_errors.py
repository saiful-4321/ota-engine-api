"""
app/helpers/flight/user_errors.py

Turns a supplier / internal error into what an agent should see, without losing the detail:

  user_message  plain words: what happened, what state the booking is in, what to do next
  error_code    stable code the UI can switch on (e.g. TICKETING_NOT_AUTHORISED)
  reference     short id (e.g. TP-4228-7F3A9C) the agent quotes to an admin; the same id is
                written to the engine log with the raw error, so the admin can find it
  raw_detail    the full technical text (supplier URL, error, response), for the "copy details" button

The original `message` field is left untouched by the caller: existing clients still match on it.
"""

import re
import uuid
from typing import Any, Dict, Optional

RAW_DETAIL_LIMIT = 8000

# "[VALIDATION #4228] ELECTRONIC DOCUMENT ISSUANCE …" (Travelport / 1G style)
_CODED = re.compile(r"\[([A-Z_ ]+?)\s*#(\d+)\]\s*([^|{]+)")

# Known supplier codes → (error_code, message). {state} is filled from the operation.
KNOWN_SUPPLIER_ERRORS: Dict[tuple, tuple] = {
    ("travelport", "4228"): (
        "TICKETING_NOT_AUTHORISED",
        "Ticketing isn't enabled for this supplier account yet, so the ticket couldn't be issued. "
        "{state} Please send the error details to your admin.",
    ),
    ("travelport", "3474"): (
        "FARE_NOT_REPRICEABLE",
        "This fare can no longer be priced from the original search. Use Re-price to get the current fare. {state}",
    ),
}

# Plain answers of the airline that come under general codes: known by their words.
KNOWN_SUPPLIER_WORDS = (
    ("AVAIL/WL CLOSED", "FARE_SOLD_OUT", "This fare is sold out. {state} Please choose another flight or fare."),
    ("NO OFFERS FOUND", "NO_FLIGHTS", "No flights were found for this trip. Try another date or airport."),
)

# What the agent should know about the booking after a failed operation.
_STATE_BY_OPERATION = {
    "issue":    "The booking is still on hold and nothing was charged.",
    "book":     "No booking was made and nothing was charged.",
    "void":     "The ticket was not voided.",
    "refund":   "No refund was made.",
    "exchange": "The ticket was not changed.",
    "cancel":   "The booking was not cancelled.",
    "price":    "Nothing was changed.",
    "search":   "",
}

_ACTION_BY_OPERATION = {
    "issue":    "the ticket couldn't be issued",
    "book":     "the booking couldn't be made",
    "void":     "the ticket couldn't be voided",
    "refund":   "the refund couldn't be processed",
    "exchange": "the ticket couldn't be changed",
    "cancel":   "the booking couldn't be cancelled",
    "price":    "the fare couldn't be checked",
    "search":   "the search couldn't be completed",
}

_PREFIX = {"travelport": "TP", "sabre": "SB", "verteil": "VT"}


def operation_from_name(name: Optional[str]) -> Optional[str]:
    """Endpoint function name → operation key (issue_ticket → issue, reprice_pnr → price, …)."""
    n = (name or "").lower()
    if "deadline" in n:  # pnr_ticketing_deadline reads a date; it issues nothing
        return None
    for key, words in (("void", ("void",)), ("refund", ("refund",)), ("exchange", ("exchange", "reissue")),
                       ("cancel", ("cancel",)), ("issue", ("issue", "ticket")), ("price", ("price", "fare")),
                       ("book", ("book",)), ("search", ("search",))):
        if any(w in n for w in words):
            return key
    return None


def _supplier_of(text: str) -> Optional[str]:
    t = text.lower()
    if "travelport" in t:
        return "travelport"
    if "sabre" in t:
        return "sabre"
    if "verteil" in t:
        return "verteil"
    return None


def outcome_of(exc: Exception) -> str:
    """
    What state the booking is in after the error:
      partial  the itinerary changed but the ticket wasn't reissued — retry the same reissue (same quote)
      unknown  the supplier gave no clear answer — the action may or may not have happened; check before retrying
      failed   nothing happened
    """
    from app.helpers.finance.hooks import is_unknown_outcome   # lazy: hooks imports the finance stack
    from app.utils.flight.errors import PartialExchangeError
    if is_unknown_outcome(exc):
        return "unknown"
    if isinstance(exc, PartialExchangeError):
        return "partial"
    return "failed"


# Distinct agent messages for the two states that are NOT "nothing happened"
_OUTCOME_MESSAGES = {
    "partial": ("EXCHANGE_PARTIAL",
                "The itinerary was changed, but the new ticket was not issued yet. The ticket is not reissued — "
                "retry the same reissue (do not request a new quote), or send the error details to your admin."),
    "unknown": ("OUTCOME_UNKNOWN",
                "The airline system gave no clear answer, so {action} may or may not have gone through. {next_step}"),
}
_UNKNOWN_ACTION = {"issue": "the ticket issue", "exchange": "the reissue", "void": "the void", "refund": "the refund",
                   "cancel": "the cancellation", "book": "the booking"}
# Issue, reissue, void and refund are asked again by the resolver job (outcomes.py)
_CHECKED_BY_US = ("We are checking the result with the airline: do not try again until it is confirmed. "
                  "The wallet hold is kept until then.")
_VOID_CHECKED_BY_US = ("We are checking the result with the airline. The money is given back once the void is confirmed. "
                       "If the void time is about to end, contact support now.")
_REFUND_CHECKED_BY_US = ("We are checking the result with the airline: do not refund again. "
                         "The money reaches the wallet once the refund is confirmed.")
_BOOKING_CHECKED_BY_US = ("Our team is checking it with the airline: do not book these passengers again until you hear from "
                          "us. The wallet hold is kept until then.")
_CHECK_YOURSELF = "Check the booking before trying again."


def _known_error(supplier: Optional[str], code: Optional[str], words: str) -> Optional[tuple]:
    for part, error_code, message in KNOWN_SUPPLIER_WORDS:
        if part in words.upper():
            return error_code, message
    return KNOWN_SUPPLIER_ERRORS.get((supplier, code))


def describe(exc: Exception, operation: Optional[str] = None, internal: bool = False) -> Dict[str, Any]:
    raw = str(exc) or exc.__class__.__name__
    supplier = None if internal else _supplier_of(raw)
    coded = _CODED.search(raw)
    supplier_code = coded.group(2) if coded else None

    prefix = "ENG" if internal else _PREFIX.get(supplier or "", "SUP")
    reference = "-".join(p for p in (prefix, supplier_code, uuid.uuid4().hex[:6].upper()) if p)

    state = _STATE_BY_OPERATION.get(operation or "", "Nothing was changed.")
    known = _known_error(supplier, supplier_code, coded.group(3) if coded else "")
    outcome = outcome_of(exc)
    if outcome in _OUTCOME_MESSAGES:
        error_code, template = _OUTCOME_MESSAGES[outcome]
        user_message = template.format(action=_UNKNOWN_ACTION.get(operation or "", "the request"),
                                       next_step=_CHECKED_BY_US if operation in ("issue", "exchange") else
                                       _VOID_CHECKED_BY_US if operation == "void" else
                                       _REFUND_CHECKED_BY_US if operation == "refund" else
                                       _BOOKING_CHECKED_BY_US if operation == "book" else _CHECK_YOURSELF)
    elif known:
        error_code, template = known
        user_message = template.format(state=state).strip()
    elif internal:
        error_code = "ENGINE_ERROR"
        user_message = (f"Something went wrong on our side and {_ACTION_BY_OPERATION.get(operation or '', 'the request could not be completed')}. "
                        f"{state} Please try again, or send the error details to your admin.")
    else:
        error_code = "SUPPLIER_ERROR"
        user_message = (f"The airline system rejected the request, so {_ACTION_BY_OPERATION.get(operation or '', 'it could not be completed')}. "
                        f"{state} Please try again later, or send the error details to your admin.")

    # Internal errors can expose code internals, and the engine also serves agent-portal / white-label
    # channels: the client gets only the type + reference, the full text goes to the engine log.
    client_detail = (f"{exc.__class__.__name__}: internal engine error. The full error is in the engine log "
                     f"under reference {reference}.") if internal else raw[:RAW_DETAIL_LIMIT]

    return {
        "error_code": error_code,
        "outcome": outcome,
        "user_message": " ".join(user_message.split()),
        "reference": reference,
        "supplier": supplier,
        "supplier_error_code": supplier_code,
        "supplier_error": coded.group(3).strip() if coded else None,
        "raw_detail": client_detail,
        "_log_detail": raw[:RAW_DETAIL_LIMIT],
    }
