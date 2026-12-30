"""
app/helpers/agency/access.py

The agent portal's endpoints are for the people of a customer agency only: never our staff (they have the back
office) and never a background job. What each person may do follows their back office permissions.
"""

from typing import Optional

from fastapi import Request

from app.helpers.common import get_ota_db_session
from app.helpers.flight.access import JOB_PERMISSIONS, Caller, Directory, get_caller

VIEW, BOOK, CANCEL = "booking-view", "flight-book", "flight-cancel"
ISSUE = JOB_PERMISSIONS["issue"]
WALLET, DEPOSIT = "finance-view", "finance-limit-request"
USERS, ADD_USER, CHANGE_USER = "user-list", "user-create", "user-update"
SELLING_PRICE = "agency-selling-price"


def agency_user(request: Request, permission: Optional[str] = None) -> Caller:
    """The signed-in agency user. Raises PermissionError for anyone else, or without `permission`."""
    caller = get_caller(request)
    if caller.is_background or caller.is_our_staff or caller.agency_id is None:
        raise PermissionError("Only an agency's own users can use the agent portal")
    if permission and not has_permission(caller, permission):
        raise PermissionError("You don't have the right to do this. Ask your agency's admin.")
    return caller


def has_permission(caller: Caller, permission: str) -> bool:
    db = next(get_ota_db_session())
    try:
        return Directory(db).has_permission(int(caller.user_id), permission)
    finally:
        db.close()
