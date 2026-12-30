"""
app/helpers/flight/access.py

Who may call the flight endpoints, and on whose behalf. Every flight action is made *as an agency*.

  System accounts (users.users_roles = 'system': the Backoffice, Agent Portal and White-label logins)
  speak for the person using that application, named in X-Acting-User-Id / X-Acting-Agency-Id.
  Both are checked against the shared users / agencies tables:
    - the acting user must exist and be active;
    - an agency user may act as their own agency or one of its sub agencies;
    - a user without an agency, or of the house agency (backoffice staff), may act as their own agency,
      and as any other agency only with the `booking-act-for-agency` permission (or as Super Admin).
  A system account call without X-Acting-User-Id is a background job: it may act on any booking
  and run maintenance jobs, but cannot search or book.

  Any other token acts as its own user and that user's agency; X-Acting-* headers are ignored.

An agency may act on its own bookings and its sub agencies' bookings. Bookings recorded without an
agency stay with the user who made them. PNRs that are not in our database are refused.

Denials raise PermissionError, mapped to HTTP 403 by responses.handle_errors.
"""

from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional

from fastapi import HTTPException, Request, status
from sqlalchemy import text

from app.helpers.common import get_ota_db_session

SYSTEM_ROLE = "system"
STAFF_ROLES = frozenset({"administrator", "admin", "superadmin", "exec", "it", "associate"})

ACT_FOR_AGENCY_PERMISSION = "booking-act-for-agency"
FULL_PRICING_PERMISSION = "pricing-view-full-breakdown"   # staff: see our earnings in a fare breakdown
JOB_PERMISSIONS = {"issue": "flight-ticket-issue", "void": "flight-ticket-void", "refund": "flight-refund",
                   "reissue": "flight-reissue"}
SUPER_ADMIN_ROLE = "Super Admin"
USER_MODEL_TYPE = "App\\Models\\User"     # spatie model_type written by the Laravel backoffice

NO_AGENCY = "Flight bookings must be made on behalf of an agency"


@dataclass(frozen=True)
class Caller:
    user_id: Optional[str]                      # acting user's users.id, recorded on bookings and audit events
    ids: FrozenSet[str]                         # every id the acting user is known by (users.id, users.user_id)
    agency_id: Optional[int] = None             # the agency this call is made as
    agency_active: bool = False
    agency_ids: FrozenSet[int] = frozenset()    # agencies whose bookings the caller may act on (own + sub agencies)
    is_background: bool = False                 # system account call with no acting user
    is_staff: bool = False                      # engine staff role
    sees_full_pricing: bool = False             # staff with the full-breakdown permission (never an agency user)
    is_our_staff: bool = False                  # a backoffice user of ours (no agency, or the house agency)


# ── Lookups (shared database) ────────────────────────────────────────────────

class Directory:
    """Reads users, agencies and backoffice permissions. Tests replace it with an in-memory fake."""

    def __init__(self, db):
        self.db = db

    def _rows(self, sql: str, **params) -> List[Dict[str, Any]]:
        return [dict(row._mapping) for row in self.db.execute(text(sql), params)]

    def user(self, user_id: int) -> Optional[Dict[str, Any]]:
        rows = self._rows(
            "SELECT id, user_id, agency_id, status, account_status FROM users "
            "WHERE id = :id AND deleted_at IS NULL", id=user_id)
        return rows[0] if rows else None

    def agency(self, agency_id: int) -> Optional[Dict[str, Any]]:
        rows = self._rows(
            "SELECT id, parent_agency_id, is_house, status, "
            "can_self_issue, can_self_void, can_self_refund, can_self_reissue FROM agencies "
            "WHERE id = :id AND deleted_at IS NULL", id=agency_id)
        return rows[0] if rows else None

    def sub_agency_ids(self, agency_id: int) -> List[int]:
        rows = self._rows(
            "SELECT id FROM agencies WHERE parent_agency_id = :id AND deleted_at IS NULL", id=agency_id)
        return [int(r["id"]) for r in rows]

    def can_act_for_any_agency(self, user_id: int) -> bool:
        return self.has_permission(user_id, ACT_FOR_AGENCY_PERMISSION)

    def has_permission(self, user_id: int, permission: str) -> bool:
        """The backoffice permission, given directly or through a role; Super Admin has every one."""
        rows = self._rows(
            "SELECT 1 FROM model_has_roles mr JOIN roles r ON r.id = mr.role_id "
            " WHERE mr.model_id = :uid AND mr.model_type = :mt AND r.name = :super_admin "
            "UNION SELECT 1 FROM model_has_permissions mp JOIN permissions p ON p.id = mp.permission_id "
            " WHERE mp.model_id = :uid AND mp.model_type = :mt AND p.name = :perm "
            "UNION SELECT 1 FROM model_has_roles mr JOIN role_has_permissions rp ON rp.role_id = mr.role_id "
            " JOIN permissions p ON p.id = rp.permission_id "
            " WHERE mr.model_id = :uid AND mr.model_type = :mt AND p.name = :perm",
            uid=user_id, mt=USER_MODEL_TYPE, super_admin=SUPER_ADMIN_ROLE, perm=permission)
        return bool(rows)


# ── Caller resolution ────────────────────────────────────────────────────────

def get_caller(request: Request, directory: Optional[Directory] = None) -> Caller:
    """The verified caller of a flight endpoint. Raises PermissionError for an invalid acting user / agency."""
    if directory is not None:
        return _resolve(request, directory)
    db = next(get_ota_db_session())
    try:
        return _resolve(request, Directory(db))
    finally:
        db.close()


def _resolve(request: Request, directory: Directory) -> Caller:
    token_user = getattr(request.state, "user", None)
    if token_user is None:
        raise PermissionError("Authentication required")
    role = str(getattr(token_user, "users_roles", "") or "").strip().lower()

    if role == SYSTEM_ROLE:
        acting_id = _header(request, "X-Acting-User-Id")
        if not acting_id:
            return Caller(user_id=_str(getattr(token_user, "id", None)), ids=_ids(vars(token_user)),
                          is_background=True)
        user = _active_user(directory, _int(acting_id, "X-Acting-User-Id"))
        agency_header = _header(request, "X-Acting-Agency-Id")
        requested = _int(agency_header, "X-Acting-Agency-Id") if agency_header else None
        return _agency_caller(user, requested, directory)

    user = _active_user(directory, _int(getattr(token_user, "id", None), "token user id"))
    return _agency_caller(user, None, directory, is_staff=role in STAFF_ROLES)


def _agency_caller(user: Dict[str, Any], requested_agency_id: Optional[int], directory: Directory,
                   is_staff: bool = False) -> Caller:
    own = directory.agency(int(user["agency_id"])) if user.get("agency_id") else None
    agency = own
    if requested_agency_id is not None and (own is None or requested_agency_id != int(own["id"])):
        agency = directory.agency(requested_agency_id)
        if agency is None:
            raise PermissionError(f"Agency {requested_agency_id} does not exist")
        if own is not None and not own["is_house"]:
            if _int_or_none(agency.get("parent_agency_id")) != int(own["id"]):
                raise PermissionError(f"User {user['id']} cannot act for agency {requested_agency_id}")
        elif not directory.can_act_for_any_agency(int(user["id"])):
            raise PermissionError(f"User {user['id']} is not allowed to act for other agencies")

    # Our earnings are for our own staff only: never for an agency user, whatever their permissions
    is_our_staff = own is None or bool(own["is_house"])
    sees_full_pricing = is_our_staff and directory.has_permission(int(user["id"]), FULL_PRICING_PERMISSION)
    base = dict(user_id=str(user["id"]), ids=_ids(user), is_staff=is_staff, sees_full_pricing=sees_full_pricing,
                is_our_staff=is_our_staff)
    if agency is None:
        return Caller(**base)
    agency_id = int(agency["id"])
    return Caller(
        **base,
        agency_id=agency_id,
        agency_active=_is_active(agency.get("status")),
        agency_ids=frozenset([agency_id, *directory.sub_agency_ids(agency_id)]),
    )


def _active_user(directory: Directory, user_id: int) -> Dict[str, Any]:
    user = directory.user(user_id)
    if not user or not _is_active(user.get("status"), default=True) \
            or not _is_active(user.get("account_status"), default=True):
        raise PermissionError(f"User {user_id} does not exist or is not active")
    return user


# ── Checks ───────────────────────────────────────────────────────────────────

def require_agency(caller: Caller) -> int:
    """For new bookings (search, price, book): the caller must act as an active agency."""
    if caller.agency_id is None:
        raise PermissionError(NO_AGENCY)
    if not caller.agency_active:
        raise PermissionError("This agency is not active, so it cannot search or book flights. Please contact our team.")
    return caller.agency_id


def authorize(caller: Caller, snapshot: Optional[Dict[str, Any]], pnr: str) -> None:
    """Raises PermissionError unless `caller` may act on the booking described by `snapshot`."""
    if caller.is_background:
        return
    if caller.agency_id is None:
        raise PermissionError(NO_AGENCY)
    if not snapshot:
        raise PermissionError(f"PNR {pnr} is not a booking made through this system")
    booking_agency = _int_or_none(snapshot.get("agency_id"))
    if booking_agency is not None:
        if booking_agency in caller.agency_ids:
            return
    elif snapshot.get("user_id") is not None and str(snapshot["user_id"]) in caller.ids:
        return
    raise PermissionError(f"You do not have access to PNR {pnr}")


def authorize_job(caller: Caller, snapshot: Optional[Dict[str, Any]], job: str,
                  directory: Optional[Directory] = None) -> None:
    """
    Before an issue, void, refund or reissue of a booking (after authorize): an agency user needs the booking
    agency's right to do the job itself (agencies.can_self_<job>), and the permission for it in their own role.
    Without the right the agency sends a request and our staff do it. Our staff and background jobs need no right.
    (An inactive agency's issue or reissue is refused when its wallet is charged: finance.pricing.quote.)
    """
    agency_id = _int_or_none((snapshot or {}).get("agency_id"))
    if caller.is_background or caller.is_our_staff or agency_id is None:
        return
    if directory is None:
        db = next(get_ota_db_session())
        try:
            return authorize_job(caller, snapshot, job, Directory(db))
        finally:
            db.close()

    if not (directory.agency(agency_id) or {}).get(f"can_self_{job}"):
        raise PermissionError(f"This agency may not {job} tickets itself: it sends a request to our team instead")
    if not directory.has_permission(int(caller.user_id), JOB_PERMISSIONS[job]):
        raise PermissionError(f"Your role may not {job} tickets. Ask your agency's admin")


def may_read_outside_pnr(caller: Caller, snapshot: Optional[Dict[str, Any]]) -> bool:
    """
    A PNR not booked through this system (made in our PCC by other means) may be READ by our own staff,
    e.g. to verify it. Never by an agency user: one PCC holds every agency's PNRs. Reads only — any
    action on a PNR still needs our booking record (authorize).
    """
    return snapshot is None and caller.is_our_staff


def can_run_jobs(caller: Caller) -> bool:
    """Maintenance jobs (e.g. expiring holds): background system calls and engine staff."""
    return caller.is_background or caller.is_staff


def require_staff(request: Request) -> None:
    """Route guard: 403 unless the token belongs to engine staff."""
    role = str(getattr(getattr(request.state, "user", None), "users_roles", "") or "").strip().lower()
    if role not in STAFF_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only engine staff can open this")


# ── Helpers ──────────────────────────────────────────────────────────────────

def _header(request: Request, name: str) -> str:
    return str(request.headers.get(name) or "").strip()


def _int(value: Any, label: str) -> int:
    parsed = _int_or_none(value)
    if parsed is None:
        raise PermissionError(f"Invalid {label}")
    return parsed


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip()) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _str(value: Any) -> Optional[str]:
    return str(value) if value not in (None, "") else None


def _ids(record: Dict[str, Any]) -> FrozenSet[str]:
    return frozenset(str(record[k]) for k in ("id", "user_id") if record.get(k) not in (None, ""))


def _is_active(status: Any, default: bool = False) -> bool:
    if status in (None, ""):
        return default
    return str(status).strip().lower() == "active"
