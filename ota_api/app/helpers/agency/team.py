"""
app/helpers/agency/team.py

The people of an agency, managed by the agency itself in the agent portal: its admin adds a colleague, changes their
details and role, and switches their sign in off and on.

  - Only the caller's own agency, never its sub agencies.
  - Nobody hands out more than they have: a role is offered only when the caller has every right in it, and someone
    with more rights than the caller cannot be changed.
  - An agency has no more users than its own limit, or else its tier's, allows; switched off users count too.
  - Nobody changes their own role or switches themselves off, so an agency always keeps one admin.
  - The agency switches on only whom it switched off itself, never someone our team stopped in the back office.
  - No password is shown or sent: a new user sets it with "Forgot password".
"""

import html
import secrets
from typing import Any, Dict, List, Set

from app.helpers.agency.bookings import in_list
from app.helpers.finance import audit
from app.helpers.finance.journal import Context
from app.helpers.finance.store import Store, finance_transaction, new_uuid
from app.helpers.flight.access import Caller, USER_MODEL_TYPE
from app.services.mail import MailFunctions
from app.utils.password_utils import hash_password
from app.utils.redis_utils import RedisHelper
from config import AGENT_PORTAL_URL, IS_EMAIL_ENABLED

ACTIVE, OFF = "active", "off_by_agency"      # users.account_status; the back office writes "inactive"
SIGN_INS = 3                    # browsers a new user may be signed in to at once
MAX_NEW_PER_DAY = 20            # each one sends an email to an address the agency typed
DAY_SECONDS = 24 * 60 * 60

counters = RedisHelper()


# ── Reading ──────────────────────────────────────────────────────────────────

def members(caller: Caller) -> Dict[str, Any]:
    with finance_transaction() as store:
        mine = _rights(store, int(caller.user_id))
        rows = store.rows("SELECT id, name, username, email, phone, account_status, last_login FROM users "
                          "WHERE agency_id = :agency AND deleted_at IS NULL ORDER BY name, id", agency=caller.agency_id)
        ids = [int(row["id"]) for row in rows]
        roles, rights = _roles_of(store, ids), _rights_of(store, ids)
        return {"members": [_shown(caller, row, roles[int(row["id"])], rights[int(row["id"])] <= mine) for row in rows],
                "roles": _roles(store, mine)}


def _shown(caller: Caller, row: Dict[str, Any], roles: List[Dict[str, Any]], within_mine: bool) -> Dict[str, Any]:
    is_me = int(row["id"]) == int(caller.user_id)
    status = str(row.pop("account_status") or ACTIVE).lower()
    return {**row, "status": ACTIVE if status == ACTIVE else "inactive", "roles": roles, "is_me": is_me,
            "can_change": not is_me and status in (ACTIVE, OFF) and within_mine}


def _roles_of(store: Store, user_ids: List[int]) -> Dict[int, List[Dict[str, Any]]]:
    """Each user's roles, all read at once."""
    names, params = in_list("user", user_ids)
    roles: Dict[int, List[Dict[str, Any]]] = {user_id: [] for user_id in user_ids}
    for r in store.rows("SELECT m.model_id AS user_id, r.id, r.name FROM model_has_roles m JOIN roles r ON r.id = m.role_id "
                        f"WHERE m.model_type = :model AND m.model_id IN ({names}) ORDER BY r.name", model=USER_MODEL_TYPE, **params):
        roles[int(r["user_id"])].append({"id": r["id"], "name": r["name"]})
    return roles


def _roles(store: Store, mine: Set[int]) -> List[Dict[str, Any]]:
    """The agency roles that give nothing the caller lacks."""
    roles = store.rows("SELECT id, name FROM roles WHERE scope = 'agency' ORDER BY id")
    rights: Dict[int, Set[int]] = {int(role["id"]): set() for role in roles}
    for r in store.rows("SELECT rp.role_id, rp.permission_id FROM role_has_permissions rp JOIN roles r ON r.id = rp.role_id "
                        "WHERE r.scope = 'agency'"):
        rights[int(r["role_id"])].add(int(r["permission_id"]))
    return [role for role in roles if rights[int(role["id"])] <= mine]


def _rights(store: Store, user_id: int) -> Set[int]:
    return _rights_of(store, [user_id])[user_id]


def _rights_of(store: Store, user_ids: List[int]) -> Dict[int, Set[int]]:
    """Each user's permissions, their own and their roles', all read at once."""
    names, params = in_list("user", user_ids)
    rights: Dict[int, Set[int]] = {user_id: set() for user_id in user_ids}
    for r in store.rows(
            f"SELECT model_id AS user_id, permission_id FROM model_has_permissions WHERE model_type = :model AND model_id IN ({names}) "
            "UNION SELECT m.model_id, rp.permission_id FROM role_has_permissions rp JOIN model_has_roles m ON m.role_id = rp.role_id "
            f"WHERE m.model_type = :model AND m.model_id IN ({names})", model=USER_MODEL_TYPE, **params):
        rights[int(r["user_id"])].add(int(r["permission_id"]))
    return rights


# ── Changing ─────────────────────────────────────────────────────────────────

def add(caller: Caller, person: Dict[str, Any]) -> Dict[str, Any]:
    """`person`: name, username, email, phone, role_id. The invitation email is sent by invite()."""
    with finance_transaction() as store:
        _lock_team(store, caller)
        _assert_room(store, caller)
        role = _assert_role(store, caller, person["role_id"])
        _assert_free(store, person)
        if counters.count_within(f"team-added:{caller.agency_id}", DAY_SECONDS) > MAX_NEW_PER_DAY:
            raise ValueError(f"You can add {MAX_NEW_PER_DAY} users a day. Please try again tomorrow, or ask our team.")

        uuid, now = new_uuid(), store.now()
        details = {key: person[key] for key in ("name", "username", "email", "phone")}
        user_id = store.insert("users", {
            **details, "uuid": uuid, "user_id": uuid, "agency_id": caller.agency_id, "user_type": "Agent",
            "password": hash_password(secrets.token_urlsafe(32)), "status": "Active", "account_status": ACTIVE, "first_login": 1,
            "max_login_web": SIGN_INS, "total_max_login": SIGN_INS, "created_by": int(caller.user_id), "created_at": now, "updated_at": now})
        _give_role(store, user_id, role["id"])
        _record(store, caller, audit.CREATED, user_id, "The agency added a user in the agent portal", {**details, "role": role["name"]})
        return {"id": user_id, **details, "role": role["name"]}


def invite(person: Dict[str, Any]) -> None:
    """Tells a new user how to set their password. What the agency typed is escaped, because it goes into HTML."""
    if not IS_EMAIL_ENABLED:
        return
    body = ("An account was made for you in the agent portal.<br><br>"
            f"Your username is <b>{html.escape(person['username'])}</b>.<br><br>"
            "To set your password, choose \"Forgot password\" on the sign-in page and enter this username. We then send you a code.")
    button = {"text": "Set my password", "link": f"{AGENT_PORTAL_URL.rstrip('/')}/forgot-password"} if AGENT_PORTAL_URL else None
    reader = type("Reader", (), {"name": html.escape(person["name"])})
    MailFunctions(recipient_email=person["email"], subject="Your agent portal account", body=body, userInfo=reader, button=button).send_email()


def update(caller: Caller, user_id: int, name: str, phone: str, role_id: int) -> None:
    with finance_transaction() as store:
        _lock_team(store, caller)
        user = _member(store, caller, user_id)
        role = _assert_role(store, caller, role_id)
        _assert_free(store, {"phone": phone}, user_id)
        before = ", ".join(r["name"] for r in _roles_of(store, [user_id])[user_id])

        store.execute("UPDATE users SET name = :name, phone = :phone, updated_by = :by, updated_at = :now WHERE id = :id",
                      name=name, phone=phone, by=int(caller.user_id), now=store.now(), id=user_id)
        store.execute("DELETE FROM model_has_roles WHERE model_type = :model AND model_id = :id", model=USER_MODEL_TYPE, id=user_id)
        _give_role(store, user_id, role["id"])
        changes = {"name": (user["name"], name), "phone": (user["phone"], phone), "role": (before, role["name"])}
        _record(store, caller, audit.UPDATED, user_id, "The agency changed a user in the agent portal",
                {field: {"old": old, "new": new} for field, (old, new) in changes.items() if old != new})


def switch(caller: Caller, user_id: int, active: bool) -> None:
    """Off: the user is signed out everywhere at once, and cannot sign in until switched on again."""
    status = ACTIVE if active else OFF
    with finance_transaction() as store:
        _lock_team(store, caller)
        user = _member(store, caller, user_id)
        if str(user["account_status"] or ACTIVE).lower() == status:
            return
        store.execute("UPDATE users SET status = :status, account_status = :account, logged_in_web = 0, logged_in_mobile = 0, "
                      "total_logged_in = 0, updated_by = :by, updated_at = :now WHERE id = :id",
                      status="Active" if active else "Inactive", account=status, by=int(caller.user_id), now=store.now(), id=user_id)
        _record(store, caller, audit.UPDATED, user_id, f"The agency switched a user {'on' if active else 'off'} in the agent portal",
                {"status": {"old": user["account_status"], "new": status}})
    if not active:
        _end_sign_ins(user["username"])


# ── Rules ────────────────────────────────────────────────────────────────────

def _lock_team(store: Store, caller: Caller) -> None:
    """One change at a time per agency, by someone who is still active: two admins cannot switch each other off."""
    store.row(f"SELECT id FROM agencies WHERE id = :id{store.lock()}", id=caller.agency_id)
    me = store.row(f"SELECT account_status FROM users WHERE id = :id{store.lock()}", id=int(caller.user_id))
    if not me or str(me["account_status"] or ACTIVE).lower() != ACTIVE:
        raise PermissionError("Your account is switched off.")


def _assert_room(store: Store, caller: Caller) -> None:
    """The back office counts the same way when our team adds a user."""
    limit = store.row("SELECT COALESCE(a.custom_max_users, t.default_max_users, 0) AS users FROM agencies a "
                      "LEFT JOIN agency_tiers t ON t.id = a.agency_tier_id WHERE a.id = :id", id=caller.agency_id)["users"]
    count = store.row("SELECT COUNT(*) AS users FROM users WHERE agency_id = :id AND deleted_at IS NULL", id=caller.agency_id)["users"]
    if count >= limit:
        raise ValueError(f"Your agency has {count} users and its limit is {limit}. To add more, ask our team.")


def _member(store: Store, caller: Caller, user_id: int) -> Dict[str, Any]:
    """A colleague the caller may change."""
    user = store.row("SELECT id, name, username, phone, account_status FROM users "
                     "WHERE id = :id AND agency_id = :agency AND deleted_at IS NULL", id=user_id, agency=caller.agency_id)
    if not user:
        raise PermissionError("This user is not in your agency.")
    if user_id == int(caller.user_id):
        raise ValueError("You cannot change your own role or switch yourself off. Ask another admin or our team.")
    if str(user["account_status"] or ACTIVE).lower() not in (ACTIVE, OFF):
        raise ValueError("Our team stopped this account. Please ask them.")
    if not _rights(store, user_id) <= _rights(store, int(caller.user_id)):
        raise PermissionError("This user has more rights than you. Please ask our team.")
    return user


def _assert_role(store: Store, caller: Caller, role_id: int) -> Dict[str, Any]:
    for role in _roles(store, _rights(store, int(caller.user_id))):
        if int(role["id"]) == role_id:
            return role
    raise PermissionError("You cannot give this role.")


def _assert_free(store: Store, person: Dict[str, Any], user_id: int = 0) -> None:
    """Deleted accounts count too: the database keeps these values unique."""
    for field, value in person.items():
        if field not in ("username", "email", "phone"):
            continue
        same = _phone_forms(value) if field == "phone" else [value]
        if any(store.row(f"SELECT id FROM users WHERE {field} = :value AND id <> :id", value=form, id=user_id) for form in same):
            raise ValueError(f"Another account already uses this {'phone number' if field == 'phone' else field}.")


def _phone_forms(phone: str) -> List[str]:
    """A Bangladeshi number is stored as 01…, 8801… or +8801…; any other number only as typed."""
    local = phone.lstrip("+").removeprefix("88")
    if len(local) == 11 and local.startswith("01"):
        return [local, f"88{local}", f"+88{local}"]
    return [phone]


def _give_role(store: Store, user_id: int, role_id: int) -> None:
    store.execute("INSERT INTO model_has_roles (role_id, model_type, model_id) VALUES (:role, :model, :id)",
                  role=role_id, model=USER_MODEL_TYPE, id=user_id)


def _record(store: Store, caller: Caller, action: str, user_id: int, description: str, data: Dict[str, Any]) -> None:
    audit.record(store, action, USER_MODEL_TYPE, user_id, description, data, Context.from_caller(caller, channel="agent_portal"))


def _end_sign_ins(username: str) -> None:
    from app.helpers.authentication import remove_tokens

    remove_tokens(username=username, device="all")
