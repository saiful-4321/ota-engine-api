"""
Finance jobs of the OTA engine (the only writer of money). Meant for the back office scheduler,
which calls them with its system account and no acting user (a background call), or for engine staff.

  POST /finance/postings             money events that start in the back office (approved deposit /
                                     withdrawal / adjustment, manual holds) — back office system account only
  POST /finance/jobs/expire-holds          release wallet holds whose time limit passed
  POST /finance/jobs/posting-queue         retry postings that failed after the supplier acted
  POST /finance/jobs/recover-loans         recover agency loans on their due date
  POST /finance/jobs/pay-later-deadlines   collect, or void / refund, unpaid tickets past their deadline
  POST /finance/jobs/verify                nightly books check (balances, caches, hash chain)
  GET  /finance/posting-queue              how many postings are waiting / failed
"""

from typing import Any, Dict

from fastapi import APIRouter, Body, Query, Request

from app.helpers.finance import booking, integrity, limits, paylater, postings, queue
from app.helpers.finance.hooks import QUEUE_HANDLERS
from app.helpers.finance.journal import Context
from app.helpers.finance.store import finance_transaction
from app.helpers.flight.access import SYSTEM_ROLE, can_run_jobs, get_caller
from app.helpers.flight.responses import handle_errors

router = APIRouter()

BACKOFFICE_CHANNEL = "backoffice"


def _require_job_caller(http_request: Request) -> None:
    if not can_run_jobs(get_caller(http_request)):
        raise PermissionError("Only a system job or engine staff can run finance jobs")


def _require_backoffice(http_request: Request):
    """Only the back office's system account may post its own money events (approvals are done there)."""
    token_user = getattr(http_request.state, "user", None)
    role = str(getattr(token_user, "users_roles", "") or "").strip().lower()
    channel = str(http_request.headers.get("X-Channel") or "").strip().lower()
    if role != SYSTEM_ROLE or channel != BACKOFFICE_CHANNEL:
        raise PermissionError("Finance postings are accepted only from the back office system account")
    return get_caller(http_request)


@router.post("/postings", summary="Post a back office money event")
@handle_errors
def create_posting(http_request: Request, body: Dict[str, Any] = Body(...)):
    caller = _require_backoffice(http_request)
    ctx = Context.from_caller(caller, channel=BACKOFFICE_CHANNEL)
    event = str(body.get("event") or "")
    return {"status": "success", "event": event, "result": postings.post_event(event, body.get("data") or {}, ctx)}


@router.post("/jobs/expire-holds", summary="Release expired wallet holds")
@handle_errors
def expire_holds(http_request: Request):
    _require_job_caller(http_request)
    return {"status": "success", "released": booking.expire_holds()}


@router.post("/jobs/posting-queue", summary="Retry queued finance postings")
@handle_errors
def run_posting_queue(http_request: Request, limit: int = Query(50, ge=1, le=500)):
    _require_job_caller(http_request)
    return {"status": "success", **queue.run_due(QUEUE_HANDLERS, limit=limit)}


@router.post("/jobs/recover-loans", summary="Recover agency loans due today")
@handle_errors
def recover_loans(http_request: Request):
    _require_job_caller(http_request)
    return {"status": "success", **limits.recover_loans()}


@router.post("/jobs/pay-later-deadlines", summary="Collect or cancel unpaid tickets past their deadline")
@handle_errors
def pay_later_deadlines(http_request: Request, limit: int = Query(50, ge=1, le=500)):
    _require_job_caller(http_request)
    from app.helpers.flight.operations import cancel_unpaid
    return {"status": "success", **paylater.run_deadlines(cancel_unpaid, limit=limit)}


@router.post("/jobs/verify", summary="Check the books: balanced entries, cached balances, hash chain")
@handle_errors
def verify_books(http_request: Request):
    _require_job_caller(http_request)
    report = integrity.verify()
    if not report["ok"]:
        from app.helpers.common import write_log
        write_log(f"FINANCE INTEGRITY CHECK FAILED: {report}", source="finance.integrity", type="critical")
    return {"status": "success", "report": report}


@router.get("/posting-queue", summary="Queued finance postings")
@handle_errors
def posting_queue_summary(http_request: Request):
    _require_job_caller(http_request)
    with finance_transaction() as s:
        rows = s.rows("SELECT status, COUNT(*) AS n FROM fin_posting_queue GROUP BY status")
    return {"status": "success", "counts": {r["status"]: int(r["n"]) for r in rows}}
