"""
app/helpers/agency/notices.py

The notices the back office sent to this user (its in-app channel writes them). Each person has their own inbox.
A notice opens a booking or the wallet, never the address stored on it: that one is for emails.
"""

from typing import Any, Dict

from app.helpers.finance.store import Store, finance_transaction
from app.helpers.flight.access import Caller

BOOKING_MODEL = "App\\Modules\\Flight\\Models\\AtBooking"
FINANCE = "finance"
REQUEST_MODEL = "App\\Modules\\Flight\\Models\\AfterSalesRequest"

_INBOX = ("FROM notification_recipients i JOIN notifications n ON n.id = i.notification_id "
          "LEFT JOIN at_after_sales_requests r ON n.source_ref_type = :request_model AND r.id = n.source_ref_id "
          "WHERE i.user_id = :user AND n.deleted_at IS NULL AND n.publish_at <= :now "
          "AND (n.expired_at IS NULL OR n.expired_at > :now)")


def page(caller: Caller, unread_only: bool = False, number: int = 1, size: int = 20) -> Dict[str, Any]:
    with finance_transaction() as store:
        inbox = _INBOX + (" AND i.read_at IS NULL" if unread_only else "")
        params = _params(store, caller)
        rows = store.rows(
            "SELECT i.id, i.read_at, n.title, n.body, n.type, n.publish_at AS sent_at, "
            "CASE WHEN n.source_ref_type = :booking_model THEN n.source_ref_id ELSE r.booking_id END AS booking_id, "
            "n.source = :finance AS about_wallet "
            f"{inbox} ORDER BY n.publish_at DESC, i.id DESC LIMIT :size OFFSET :skip",
            **params, booking_model=BOOKING_MODEL, finance=FINANCE, size=size, skip=(number - 1) * size)
        for row in rows:
            row["about_wallet"] = bool(row["about_wallet"])
        return {"notices": rows, "total": int(store.scalar(f"SELECT COUNT(*) {inbox}", **params)),
                "unread": unread(store, caller), "page": number, "per_page": size}


def unread(store: Store, caller: Caller) -> int:
    return int(store.scalar(f"SELECT COUNT(*) {_INBOX} AND i.read_at IS NULL", **_params(store, caller)))


def read(caller: Caller, notice_id: int) -> None:
    with finance_transaction() as store:
        if not store.row("SELECT id FROM notification_recipients WHERE id = :id AND user_id = :user",
                         id=notice_id, user=int(caller.user_id)):
            raise PermissionError("You do not have access to this notice")
        store.execute("UPDATE notification_recipients SET read_at = :now WHERE id = :id AND read_at IS NULL",
                      now=store.now(), id=notice_id)


def read_all(caller: Caller) -> None:
    with finance_transaction() as store:
        store.execute("UPDATE notification_recipients SET read_at = :now WHERE user_id = :user AND read_at IS NULL",
                      now=store.now(), user=int(caller.user_id))


def _params(store: Store, caller: Caller) -> Dict[str, Any]:
    return {"user": int(caller.user_id), "now": store.now(), "request_model": REQUEST_MODEL}
