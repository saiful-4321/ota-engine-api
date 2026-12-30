"""
How flight operations (app/helpers/flight/operations.py) move money.

Before the supplier is called, money is reserved and refusals are raised (WalletError → HTTP 402 /
422), so nothing is booked or issued that the agency can't pay for. After the supplier acted, the
posting must not fail the request — the airline has already issued/voided/refunded — so it is
attempted once and, on any error, queued for retry (fin_posting_queue). The response says which
happened under "wallet".
"""

from typing import Any, Dict, Optional, Sequence

from app.helpers.common import write_log
from app.helpers.finance import booking, queue, residuals
from app.helpers.finance.journal import Context
from app.helpers.finance.store import local_now

_SOURCE = "finance.hooks"


def _after(event_type: str, queue_key: str, payload: Dict[str, Any], booking_id: Optional[int], post) -> Dict[str, Any]:
    try:
        return post()
    except Exception as exc:
        queue.enqueue(event_type, queue_key, payload, exc, booking_id=booking_id)
        return {"status": "queued", "message": "The supplier completed the action; the wallet posting is queued and "
                                               "will be retried automatically. Finance can see it in the posting queue.",
                "error": str(exc)}


# ── Retried by the posting-queue job ─────────────────────────────────────────

def _issue(p: Dict[str, Any]) -> Dict[str, Any]:
    return booking.settle_issue(p["booking_id"], p["agency_id"], p["amount"], p["currency"], Context.from_dict(p.get("ctx")),
                                pay_later=p.get("pay_later"))


def _void(p: Dict[str, Any]) -> Dict[str, Any]:
    return booking.reverse_tickets(p["booking_id"], p["tickets"], p.get("release_holds", False), Context.from_dict(p.get("ctx")))


def _refund(p: Dict[str, Any]) -> Dict[str, Any]:
    return booking.refund_tickets(p["booking_id"], p["tickets"], p["amount"], p["currency"], Context.from_dict(p.get("ctx")),
                                  reference=p.get("reference"), tax=p.get("tax"),
                                  airline_cancelled=bool(p.get("airline_cancelled")))


def _reissue(p: Dict[str, Any]) -> Dict[str, Any]:
    return booking.charge_extra(p["booking_id"], p["amount"], p["currency"], p["old_tickets"], p["reference"],
                                Context.from_dict(p.get("ctx")), fare_difference=p.get("fare_difference") or 0)


QUEUE_HANDLERS = {"ticket_issue": _issue, "void": _void, "refund": _refund, "reissue": _reissue,
                  residuals.QUEUE_EVENT: residuals.retry_from_queue}


# ── Called by operations ─────────────────────────────────────────────────────

def issued(booking_id: int, agency_id: int, amount: Any, currency: str, ctx: Context,
           pay_later: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload = {"booking_id": booking_id, "agency_id": agency_id, "amount": str(amount), "currency": currency,
               "ctx": ctx.to_dict(),
               "pay_later": {k: str(v) if v is not None else None for k, v in pay_later.items()} if pay_later else None}
    return _after("ticket_issue", f"ticket_issue:{booking_id}:{local_now().isoformat()}", payload, booking_id,
                  lambda: _issue(payload))


def voided(booking_id: int, tickets: Sequence[str], release_holds: bool, ctx: Context) -> Dict[str, Any]:
    payload = {"booking_id": booking_id, "tickets": list(tickets), "release_holds": release_holds, "ctx": ctx.to_dict()}
    return _after("void", f"void:{booking_id}:{','.join(sorted(tickets))}", payload, booking_id, lambda: _void(payload))


def refunded(booking_id: int, tickets: Sequence[str], amount: Any, currency: str, ctx: Context,
             reference: Optional[str] = None, tax: Any = None, airline_cancelled: bool = False) -> Dict[str, Any]:
    """
    `reference`: the airline's refund number, needed for a second refund of the same tickets.
    `tax`: the part of `amount` that is taxes, None when the airline doesn't say.
    `airline_cancelled`: our markup goes back too and no refund fee is taken.
    """
    payload = {"booking_id": booking_id, "tickets": list(tickets), "amount": str(amount), "currency": currency,
               "ctx": ctx.to_dict(), "reference": reference, "tax": None if tax is None else str(tax),
               "airline_cancelled": airline_cancelled}
    key = f"refund:{booking_id}:{','.join(sorted(tickets))}" + (f":{reference}" if reference else "")
    return _after("refund", key, payload, booking_id, lambda: _refund(payload))


def reissued(booking_id: int, amount: Any, currency: str, old_tickets: Sequence[str], reference: str,
             ctx: Context, fare_difference: Any = 0) -> Dict[str, Any]:
    payload = {"booking_id": booking_id, "amount": str(amount), "currency": currency, "old_tickets": list(old_tickets),
               "reference": reference, "ctx": ctx.to_dict(), "fare_difference": str(fare_difference or 0)}
    return _after("reissue", f"reissue:{booking_id}:{reference}", payload, booking_id, lambda: _reissue(payload))


def fee_preview(event: str, booking_id: int, agency_id: Optional[int], amount: Any, currency: str,
                tickets: int = 1) -> Optional[Dict[str, Any]]:
    """Our fee for a quote screen (refund / reissue), so the agent sees the full breakdown before confirming."""
    if not agency_id:
        return None
    try:
        from app.helpers.finance import fees
        from app.helpers.finance.money import D, q4
        from app.helpers.finance.pricing import billing_agency, agency, rate
        from app.helpers.finance.store import finance_transaction
        with finance_transaction() as s:
            payer = billing_agency(s, agency(s, int(agency_id)))
            base = q4(D(amount or 0) * rate(s, currency or "BDT", "BDT"))
            fee = fees.compute(s, event, int(payer["id"]), base, booking_id, tickets=tickets,
                               cap=base if event in (fees.VOID, fees.REFUND) else None)
            return {"event": event, "amount": str(fee.amount), "currency": "BDT", "name": fee.name}
    except Exception as exc:
        write_log(f"Fee preview failed ({event}, booking {booking_id}): {exc}", source=_SOURCE, type="warning")
        return None


class _PreviewOnly(Exception):
    """Ends the preview's transaction without saving it."""


def refund_preview(booking_id: int, agency_id: Optional[int], tickets: Sequence[str], amount: Any, currency: str,
                   ctx: Context, tax: Any = None, airline_cancelled: bool = False) -> Optional[Dict[str, Any]]:
    """
    What a refund would pay this agency: the real posting, rolled back. None when it can't be worked out.
    `to_wallet` is after our fee; `settles_pay_later` pays off an unpaid ticket instead of reaching the wallet.
    """
    from app.helpers.finance.money import D
    from app.helpers.finance.store import finance_transaction
    result: Dict[str, Any] = {}
    try:
        with finance_transaction() as s:
            result = booking.refund_tickets(booking_id, tickets, amount or 0, currency, ctx, store=s, tax=tax,
                                            airline_cancelled=airline_cancelled)
            raise _PreviewOnly()
    except _PreviewOnly:
        pass
    except Exception as exc:
        write_log(f"Refund preview failed (booking {booking_id}): {exc}", source=_SOURCE, type="warning")
        return None
    mine = next((t for t in result.get("tiers") or [] if str(t["agency_id"]) == str(agency_id)), {"amount": "0"})
    credited, fee = D(mine.get("to_wallet", mine["amount"])), D(mine.get("fee") or 0)
    return {"to_wallet": str(credited - fee), "settles_pay_later": str(D(mine["amount"]) - credited), "fee": str(fee),
            "commission_taken_back": str(D(mine.get("commission_recalled") or 0)),
            "markup_returned": str(D(mine.get("markup_returned") or 0)), "currency": "BDT"}


def is_unknown_outcome(exc: Exception) -> bool:
    """No clear answer from the supplier: the action may or may not have happened, so money must stay held."""
    import requests
    marked = getattr(exc, "outcome_unknown", None)
    if marked is not None:
        return marked
    if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    message = str(exc).upper()
    return "OUTCOME IS UNKNOWN" in message or "TIMED OUT" in message or "READ TIMEOUT" in message


def safely(action: str, fn, *args, **kwargs) -> None:
    """For follow-up steps that must never fail the request (releasing holds after a cancel, etc.)."""
    try:
        fn(*args, **kwargs)
    except Exception as exc:
        write_log(f"{action} failed: {exc}", source=_SOURCE, type="error")
