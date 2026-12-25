"""
The agent portal's own endpoints (rules and access: app/helpers/agency). Each user sees the bookings of their
agency and its sub agencies, by the token they signed in with.

  GET  /agency/profile                      the user, the agency, its rights and wallet
  PUT  /agency/profile                      change the user's own name and phone
  PUT  /agency/password                     change the user's own password
  GET  /agency/bookings                     bookings, with search and filters
  GET  /agency/bookings/{id}                one booking, its tickets and requests
  POST /agency/bookings/{id}/requests       ask for an issue, void, refund or reissue
  GET  /agency/requests                     the agency's requests
  POST /agency/requests/{uuid}/accept       agree to the price of a reissue
  POST /agency/requests/{uuid}/cancel       take a request back
  GET  /agency/wallet/statement             the wallet's movements
  GET  /agency/wallet/deposits              the deposits the agency reported
  POST /agency/wallet/deposits              report a deposit, with its slip
  GET  /agency/notices                      the user's notices
  POST /agency/notices/{id}/read            mark one as read
  POST /agency/notices/read-all             mark all as read
"""

import datetime
from decimal import Decimal
from typing import List, Literal, Optional

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from pydantic import BaseModel, Field

from app.helpers.agency import account, bookings, notices, profile, requests, wallet
from app.helpers.agency.access import BOOK, DEPOSIT, VIEW, WALLET, agency_user, has_permission
from app.helpers.common import common_response
from app.helpers.flight.responses import handle_errors

router = APIRouter()


class ProfileChange(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    phone: str = Field(regex=r"^\+?[0-9]{8,15}$")


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=72)
    password: str = Field(min_length=8, max_length=72)


class TicketRequest(BaseModel):
    type: Literal["issue", "void", "refund", "reissue"]
    tickets: List[str] = Field(default_factory=list, max_length=9)
    note: Optional[str] = Field(default=None, max_length=500)


@router.get("/profile", summary="Who is signed in")
@handle_errors
def show_profile(http_request: Request):
    caller = agency_user(http_request)
    rights = {"wallet": has_permission(caller, WALLET), "deposit": has_permission(caller, DEPOSIT)}
    return common_response(data={**profile.profile(caller), "rights": rights})


@router.put("/profile", summary="Change the user's own name and phone")
@handle_errors
def update_profile(http_request: Request, change: ProfileChange):
    account.update(agency_user(http_request), change.name.strip(), change.phone)
    return common_response(message="Your details were saved.")


@router.put("/password", summary="Change the user's own password")
@handle_errors
def change_password(http_request: Request, change: PasswordChange):
    token = http_request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    account.change_password(agency_user(http_request), change.current_password, change.password, token)
    return common_response(message="Your password was changed.")


@router.get("/bookings", summary="The agency's bookings")
@handle_errors
def list_bookings(http_request: Request, search: str = Query("", max_length=60), status: str = Query("", max_length=30),
                  airline: str = Query("", max_length=3), upcoming: bool = False, page: int = Query(1, ge=1),
                  per_page: int = Query(10, ge=1, le=100)):
    caller = agency_user(http_request, VIEW)
    return common_response(data=bookings.page(caller, search, status, airline, upcoming, page, per_page))


@router.get("/bookings/{booking_id}", summary="One booking")
@handle_errors
def show_booking(http_request: Request, booking_id: int):
    return common_response(data={"booking": bookings.details(agency_user(http_request, VIEW), booking_id)})


@router.post("/bookings/{booking_id}/requests", summary="Ask for an issue, void, refund or reissue")
@handle_errors
def create_request(http_request: Request, booking_id: int, body: TicketRequest):
    caller = agency_user(http_request, BOOK)
    created = requests.create(caller, booking_id, body.type, body.tickets, body.note)
    return common_response(201, "Request sent. You will get a notice when our team answers.", {"request": created})


@router.get("/requests", summary="The agency's requests")
@handle_errors
def list_requests(http_request: Request, show: Literal["open", "closed"] = "open",
                  type: Literal["", "issue", "void", "refund", "reissue"] = "", page: int = Query(1, ge=1),
                  per_page: int = Query(20, ge=1, le=100)):
    return common_response(data=requests.page(agency_user(http_request, VIEW), show, type, page, per_page))


@router.post("/requests/{request_uuid}/accept", summary="Agree to the price of a reissue")
@handle_errors
def accept_request(http_request: Request, request_uuid: str):
    accepted = requests.accept(agency_user(http_request, BOOK), request_uuid)
    return common_response(message="Price accepted. Our team will reissue it.", data={"request": accepted})


@router.post("/requests/{request_uuid}/cancel", summary="Take a request back")
@handle_errors
def cancel_request(http_request: Request, request_uuid: str):
    return common_response(message="Request cancelled.",
                           data={"request": requests.cancel(agency_user(http_request, BOOK), request_uuid)})


@router.get("/wallet/statement", summary="The wallet's movements")
@handle_errors
def wallet_statement(http_request: Request, date_from: Optional[datetime.date] = None, date_to: Optional[datetime.date] = None,
                     page: int = Query(1, ge=1), per_page: int = Query(20, ge=1, le=500)):
    return common_response(data=wallet.statement(agency_user(http_request, WALLET), date_from, date_to, page, per_page))


@router.get("/wallet/deposits", summary="The deposits the agency reported")
@handle_errors
def list_deposits(http_request: Request, page: int = Query(1, ge=1), per_page: int = Query(20, ge=1, le=100)):
    return common_response(data=wallet.deposits(agency_user(http_request, DEPOSIT), page, per_page))


@router.post("/wallet/deposits", summary="Report a deposit")
@handle_errors
def report_deposit(http_request: Request, requested_amount: Decimal = Form(..., ge=1, le=999999999, decimal_places=2),
                   method: Literal["transfer", "cheque", "cash"] = Form(...),
                   bank_account: str = Form(..., min_length=1, max_length=100), reference: str = Form(..., min_length=1, max_length=100),
                   deposit_date: datetime.date = Form(...), depositor: Optional[str] = Form(None, max_length=150),
                   purpose: Optional[str] = Form(None, max_length=255), slip: UploadFile = File(...)):
    caller = agency_user(http_request, DEPOSIT)
    deposit = {"requested_amount": requested_amount, "method": method, "bank_account": bank_account.strip(),
               "reference": reference.strip(), "deposit_date": deposit_date, "depositor": depositor or None, "purpose": purpose or None}
    saved = wallet.report_deposit(caller, deposit, slip.filename or "slip", slip.file.read(wallet.MAX_SLIP_BYTES + 1))
    return common_response(201, "Deposit sent for approval. You will get a notice when it is answered.", {"deposit": saved})


@router.get("/notices", summary="The user's notices")
@handle_errors
def list_notices(http_request: Request, unread: bool = False, page: int = Query(1, ge=1),
                 per_page: int = Query(20, ge=1, le=100)):
    return common_response(data=notices.page(agency_user(http_request), unread, page, per_page))


@router.post("/notices/read-all", summary="Mark all notices as read")
@handle_errors
def read_all_notices(http_request: Request):
    notices.read_all(agency_user(http_request))
    return common_response(message="All notices are marked as read.")


@router.post("/notices/{notice_id}/read", summary="Mark a notice as read")
@handle_errors
def read_notice(http_request: Request, notice_id: int):
    notices.read(agency_user(http_request), notice_id)
    return common_response(message="Marked as read.")
