"""
The agent portal's own endpoints (rules and access: app/helpers/agency). Each user sees the bookings of their
agency and its sub agencies, by the token they signed in with.

  GET  /agency/profile                      the user, the agency, its rights and wallet
  PUT  /agency/profile                      change the user's own name and phone
  PUT  /agency/password                     change the user's own password
  PUT  /agency/theme                        keep the look of the portal the user chose
  GET  /agency/users                        the agency's people and the roles the user may give
  POST /agency/users                        add a colleague; they get an email to set their password
  PUT  /agency/users/{id}                   change a colleague's name, phone and role
  PUT  /agency/users/{id}/status            switch a colleague's sign in on or off
  GET  /agency/bookings                     bookings, with search and filters
  GET  /agency/bookings/{id}                one booking, its tickets and requests
  POST /agency/bookings/{id}/issue          make the ticket and charge the wallet (agencies that issue themselves)
  POST /agency/bookings/{id}/requests       ask for an issue, void, refund or reissue
  PUT  /agency/bookings/{id}/customer-price the price the agency gave its own customer for this booking
  GET  /agency/selling-price                what the agency adds for its own customers
  PUT  /agency/selling-price                change it
  GET  /agency/requests                     the agency's requests
  POST /agency/requests/{uuid}/accept       agree to the price of a reissue, or the amount of a refund
  POST /agency/requests/{uuid}/cancel       take a request back
  GET  /agency/sales                        what the agency sold between two dates, and its profit
  GET  /agency/wallet/statement             the wallet's movements
  GET  /agency/wallet/bank-accounts         our accounts the agency can pay into
  GET  /agency/wallet/deposits              the deposits the agency reported
  POST /agency/wallet/deposits              report a deposit, with its slip
  GET  /agency/notices                      the user's notices
  POST /agency/notices/{id}/read            mark one as read
  POST /agency/notices/read-all             mark all as read
  GET  /agency/airports                     airports whose code, city or name matches a text
  GET  /agency/airports/positions           where airports are, by their codes: ?codes=DAC,DOH
"""

import datetime
from decimal import Decimal
from typing import List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, File, Form, Query, Request, UploadFile
from pydantic import BaseModel, Field, root_validator

from app.helpers.agency import account, airports, bookings, cancellation, contact, issuing, notices, profile, requests, sales, selling_price, team, wallet
from app.helpers.agency.access import ADD_USER, BOOK, CANCEL, CHANGE_USER, DEPOSIT, ISSUE, SELLING_PRICE, USERS, VIEW, WALLET, agency_user, has_permission
from app.helpers.common import common_response
from app.helpers.flight.responses import handle_errors

router = APIRouter()


class ProfileChange(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    phone: str = Field(regex=r"^\+?[0-9]{8,15}$")


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=72)
    password: str = Field(min_length=8, max_length=72)


class ThemeChoice(BaseModel):
    theme: str = Field(max_length=40, regex=r"^[a-z0-9-]+(\.[a-z0-9-]+){1,2}\Z", description="Theme, mode and maybe a photo: glass.dark.beach")


class Colleague(BaseModel):
    name: str = Field(min_length=2, max_length=64, regex=r"^[^<>&\"\\]+$")
    phone: str = Field(regex=r"^\+?[0-9]{8,15}$")
    role_id: int


class NewColleague(Colleague):
    username: str = Field(regex=r"^[a-z0-9][a-z0-9._-]{3,29}\Z")
    email: str = Field(max_length=100, regex=r"^[a-z0-9._+-]+@[a-z0-9.-]+\.[a-z]{2,}\Z")


class SwitchedOn(BaseModel):
    active: bool


class AgreedPrice(BaseModel):
    agreed_price_bdt: Decimal = Field(gt=0, le=999999999)


class CustomerPrice(BaseModel):
    amount: Decimal = Field(gt=0, le=999999999, decimal_places=2)


class Markup(BaseModel):
    type: Literal["amount", "percent"]
    value: Decimal = Field(ge=0, le=999999, decimal_places=2)

    @root_validator(skip_on_failure=True)
    def _check_percent(cls, values):
        if values["type"] == "percent" and values["value"] > 100:
            raise ValueError("A percent can't be more than 100")
        return values


class SellingPrice(BaseModel):
    domestic: Markup
    international: Markup
    charge_infants: bool = False


class TicketRequest(BaseModel):
    type: Literal["issue", "void", "refund", "reissue"]
    tickets: List[str] = Field(default_factory=list, max_items=9)
    note: Optional[str] = Field(default=None, max_length=500)


@router.get("/profile", summary="Who is signed in")
@handle_errors
def show_profile(http_request: Request):
    caller = agency_user(http_request)
    rights = {"wallet": has_permission(caller, WALLET), "deposit": has_permission(caller, DEPOSIT),
              "users": has_permission(caller, USERS), "add_user": has_permission(caller, ADD_USER),
              "change_user": has_permission(caller, CHANGE_USER), "selling_price": has_permission(caller, SELLING_PRICE)}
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


@router.put("/theme", summary="Keep the look of the portal the user chose")
@handle_errors
def choose_theme(http_request: Request, choice: ThemeChoice):
    account.choose_theme(agency_user(http_request), choice.theme)
    return common_response(message="Your theme was saved.")


@router.get("/users", summary="The agency's people")
@handle_errors
def list_users(http_request: Request):
    return common_response(data=team.members(agency_user(http_request, USERS)))


@router.post("/users", summary="Add a colleague")
@handle_errors
def add_user(http_request: Request, person: NewColleague, background_tasks: BackgroundTasks):
    added = team.add(agency_user(http_request, ADD_USER), person.dict())
    background_tasks.add_task(team.invite, added)
    return common_response(201, "User added.", {"user": added})


@router.put("/users/{user_id}", summary="Change a colleague")
@handle_errors
def update_user(http_request: Request, user_id: int, change: Colleague):
    team.update(agency_user(http_request, CHANGE_USER), user_id, change.name.strip(), change.phone, change.role_id)
    return common_response(message="The changes were saved.")


@router.put("/users/{user_id}/status", summary="Switch a colleague's sign in on or off")
@handle_errors
def switch_user(http_request: Request, user_id: int, change: SwitchedOn):
    team.switch(agency_user(http_request, CHANGE_USER), user_id, change.active)
    return common_response(message="The user can sign in again." if change.active else "The user was signed out and can no longer sign in.")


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


@router.post("/bookings/{booking_id}/cancel", summary="Cancel a booking on hold and free its money")
@handle_errors
def cancel_booking(http_request: Request, booking_id: int):
    pnr = cancellation.cancel(agency_user(http_request, CANCEL), booking_id)
    return common_response(message=f"Booking {pnr} is cancelled and the money held for it is free again.")


@router.post("/bookings/{booking_id}/issue", summary="Issue the ticket of a booking on hold")
@handle_errors
def issue_booking(http_request: Request, booking_id: int, agreed: AgreedPrice):
    issued = issuing.issue(agency_user(http_request, ISSUE), booking_id, agreed.agreed_price_bdt)
    if issued["unfinished"]:
        return common_response(message="Some passengers have their ticket. For the others we are checking with the airline. "
                                       "Do not issue again.", data=issued)
    return common_response(message=f"Ticket issued for booking {issued['pnr']}.", data=issued)


@router.post("/bookings/{booking_id}/requests", summary="Ask for an issue, void, refund or reissue")
@handle_errors
def create_request(http_request: Request, booking_id: int, body: TicketRequest):
    caller = agency_user(http_request, BOOK)
    created = requests.create(caller, booking_id, body.type, body.tickets, body.note)
    return common_response(201, "Request sent. You will get a notice when our team answers.", {"request": created})


@router.put("/bookings/{booking_id}/customer-price", summary="The price for the agency's own customer")
@handle_errors
def set_customer_price(http_request: Request, booking_id: int, price: CustomerPrice):
    selling_price.change_booked(agency_user(http_request, BOOK), booking_id, price.amount)
    return common_response(message="The customer price was saved. What you pay did not change.")


@router.get("/selling-price", summary="What the agency adds for its own customers")
@handle_errors
def show_selling_price(http_request: Request):
    return common_response(data=selling_price.show(agency_user(http_request)))


@router.put("/selling-price", summary="Change what the agency adds for its own customers")
@handle_errors
def change_selling_price(http_request: Request, new: SellingPrice):
    saved = selling_price.change(agency_user(http_request, SELLING_PRICE), new.dict())
    return common_response(message="Your customer prices were saved.", data=saved)


@router.get("/requests", summary="The agency's requests")
@handle_errors
def list_requests(http_request: Request, show: Literal["open", "closed"] = "open",
                  type: Literal["", "issue", "void", "refund", "reissue"] = "", page: int = Query(1, ge=1),
                  per_page: int = Query(20, ge=1, le=100)):
    return common_response(data=requests.page(agency_user(http_request, VIEW), show, type, page, per_page))


@router.post("/requests/{request_uuid}/accept", summary="Agree to the price of a reissue, or the amount of a refund")
@handle_errors
def accept_request(http_request: Request, request_uuid: str):
    accepted = requests.accept(agency_user(http_request, BOOK), request_uuid)
    return common_response(message=f"Accepted. Our team will do the {accepted['type']} now.", data={"request": accepted})


@router.post("/requests/{request_uuid}/cancel", summary="Take a request back")
@handle_errors
def cancel_request(http_request: Request, request_uuid: str):
    return common_response(message="Request cancelled.",
                           data={"request": requests.cancel(agency_user(http_request, BOOK), request_uuid)})


@router.get("/sales", summary="What the agency sold")
@handle_errors
def list_sales(http_request: Request, date_from: datetime.date, date_to: datetime.date, page: int = Query(1, ge=1),
               per_page: int = Query(20, ge=1, le=500)):
    return common_response(data=sales.report(agency_user(http_request, WALLET), date_from, date_to, page, per_page))


@router.get("/wallet/statement", summary="The wallet's movements")
@handle_errors
def wallet_statement(http_request: Request, date_from: Optional[datetime.date] = None, date_to: Optional[datetime.date] = None,
                     page: int = Query(1, ge=1), per_page: int = Query(20, ge=1, le=500)):
    return common_response(data=wallet.statement(agency_user(http_request, WALLET), date_from, date_to, page, per_page))


@router.get("/wallet/bank-accounts", summary="Our accounts the agency can pay into")
@handle_errors
def list_bank_accounts(http_request: Request):
    agency_user(http_request, DEPOSIT)
    return common_response(data={"bank_accounts": contact.bank_accounts()})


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


@router.get("/airports", summary="Find An Airport")
@handle_errors
def find_airports(http_request: Request, q: str = Query("", max_length=60)):
    agency_user(http_request)
    return common_response(200, "Airports", airports.find(q))


@router.get("/airports/positions", summary="Where airports are, to draw a route")
@handle_errors
def airport_positions(http_request: Request, codes: str = Query(..., regex=r"^[A-Z]{3}(,[A-Z]{3}){0,59}\Z")):
    agency_user(http_request)
    return common_response(200, "Airport positions", airports.positions(sorted(set(codes.split(",")))))
