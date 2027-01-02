"""app/helpers/agency/profile.py: who is signed in to the agent portal, their agency and its wallet."""

import json
from typing import Any, Dict, Optional

from app.helpers.agency import contact, notices, selling_price
from app.helpers.finance.store import Store, finance_transaction
from app.helpers.finance.wallets import for_agency
from app.helpers.flight.access import Caller

JOBS = ("issue", "void", "refund", "reissue")
AGENCY_MODEL = "App\\Modules\\Agent\\Models\\Agency"     # how the back office names the owner of an uploaded file


def profile(caller: Caller) -> Dict[str, Any]:
    with finance_transaction() as store:
        user = store.row("SELECT id, name, username, email, phone, portal_theme, is_2fa_enabled FROM users WHERE id = :id",
                         id=int(caller.user_id))
        agency = store.row(
            "SELECT a.id, a.name, a.code, a.email, a.phone, a.address, a.website, a.status, a.can_self_issue, "
            "a.can_self_void, a.can_self_refund, a.can_self_reissue, c.name AS city, n.name AS country FROM agencies a "
            "LEFT JOIN cities c ON c.id = a.city_id LEFT JOIN countries n ON n.id = a.country_id WHERE a.id = :id",
            id=caller.agency_id)
        user["signs_in_with_code"] = bool(user.pop("is_2fa_enabled"))
        rights = {job: bool(agency.pop(f"can_self_{job}")) for job in JOBS}
        return {"user": user, "agency": {**agency, "logo": _logo(store, caller.agency_id), "does_itself": rights}, "wallet": _wallet(store, caller.agency_id),
                "unread_notices": notices.unread(store, caller), "our_team": contact.our_team(store),
                "selling_price": selling_price.of_agency(store, caller.agency_id)}


def _logo(store: Store, agency_id: int) -> Optional[str]:
    """Where the back office serves the agency's logo, such as /storage/uploads/agencies/…/logo.webp. None without one."""
    properties = store.scalar(
        "SELECT custom_properties FROM media WHERE model_type = :model AND model_id = :id AND collection_name = 'logo' "
        "AND disk = 'public' AND deleted_at IS NULL ORDER BY id DESC LIMIT 1", model=AGENCY_MODEL, id=agency_id)
    if isinstance(properties, str):
        properties = json.loads(properties)
    path = (properties or {}).get("stored_path")
    return f"/storage/{path}" if path else None


def _wallet(store: Store, agency_id: int) -> Dict[str, Any]:
    wallet = for_agency(store, agency_id)
    if wallet is None:
        return {"balance": "0.00", "on_hold": "0.00", "credit_limit": "0.00", "available": "0.00", "currency": "BDT"}
    return {"balance": f"{wallet.balance:.2f}", "on_hold": f"{wallet.on_hold:.2f}", "credit_limit": f"{wallet.credit_limit:.2f}",
            "available": f"{wallet.available:.2f}", "currency": wallet.currency}
