"""
Database access for the finance module: plain SQL on the shared database (tables are created by
the back office's Laravel migrations).

Every finance operation runs inside one transaction: `with finance_transaction() as store:`.
Row locks (`SELECT … FOR UPDATE`) are added on MySQL; SQLite (tests) has no row locks and
serialises writers by itself.

Timestamps are written in the back office's timezone (Asia/Dhaka, naive), because the back office
reads and shows these rows.
"""

import datetime
import uuid as uuid_lib
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional

import pytz
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

LOCAL_TZ = pytz.timezone("Asia/Dhaka")


def local_now() -> datetime.datetime:
    return datetime.datetime.now(LOCAL_TZ).replace(tzinfo=None, microsecond=0)


def new_uuid() -> str:
    return str(uuid_lib.uuid4())


class Store:
    def __init__(self, db: Any, now: Optional[datetime.datetime] = None):
        self.db = db
        self.is_mysql = db.get_bind().dialect.name == "mysql"
        self._now = now
        self._accounts: Dict[str, int] = {}
        self.actor: Optional[Any] = None  # journal.Context of the caller, for the audit log

    # ── Time ─────────────────────────────────────────────────────────────
    def now(self) -> datetime.datetime:
        return self._now or local_now()

    # ── Queries ──────────────────────────────────────────────────────────
    def lock(self) -> str:
        return " FOR UPDATE" if self.is_mysql else ""

    def rows(self, sql: str, **params) -> List[Dict[str, Any]]:
        return [dict(r._mapping) for r in self.db.execute(text(sql), params)]

    def row(self, sql: str, **params) -> Optional[Dict[str, Any]]:
        found = self.rows(sql, **params)
        return found[0] if found else None

    def scalar(self, sql: str, **params) -> Any:
        return self.db.execute(text(sql), params).scalar()

    def execute(self, sql: str, **params) -> Any:
        return self.db.execute(text(sql), params)

    def q(self, name: str) -> str:
        """Quoted identifier. Column names like `lines` are reserved words in MySQL (LOAD DATA … LINES)."""
        return f"`{name}`" if self.is_mysql else f'"{name}"'

    def insert(self, table: str, values: Dict[str, Any]) -> int:
        cols = list(values)
        sql = (f"INSERT INTO {self.q(table)} ({', '.join(self.q(c) for c in cols)}) "
               f"VALUES ({', '.join(':' + c for c in cols)})")
        return int(self.db.execute(text(sql), values).lastrowid)

    def update(self, table: str, row_id: int, values: Dict[str, Any]) -> None:
        sets = ", ".join(f"{self.q(c)} = :{c}" for c in values)
        self.db.execute(text(f"UPDATE {self.q(table)} SET {sets} WHERE id = :_id"), {**values, "_id": row_id})

    # ── Chart of accounts ────────────────────────────────────────────────
    def account_id(self, code: str) -> int:
        if code not in self._accounts:
            found = self.scalar("SELECT id FROM fin_accounts WHERE code = :c AND is_active = 1", c=code)
            if not found:
                raise LookupError(f"Finance account {code} is missing. Run the back office FinAccountSeeder.")
            self._accounts[code] = int(found)
        return self._accounts[code]


SESSION_FACTORY = None  # tests set a sessionmaker for their own database


def _session_factory():
    if SESSION_FACTORY is not None:
        return SESSION_FACTORY
    from app.helpers.common import OtaDbSession  # imported lazily so tests can supply their own sessions
    return OtaDbSession


@contextmanager
def finance_transaction(session_factory=None) -> Iterator[Store]:
    """One database transaction; commits on success, rolls back on any error."""
    db = (session_factory or _session_factory())()
    try:
        store = Store(db)
        yield store
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def in_transaction(store: Optional[Store], fn: Callable[[Store], Any], ctx: Optional[Any] = None) -> Any:
    """
    Runs `fn` in the caller's transaction when one is given, else in a new one. `ctx` says who is acting.
    Two requests with the same key at the same moment: the second can't see the first's entry until it is
    committed, so its insert hits the unique key. It then runs once more, finds that entry and returns it.
    """
    if store is None:
        try:
            with finance_transaction() as s:
                return in_transaction(s, fn, ctx)
        except IntegrityError as exc:
            if not _same_entry_posted_meanwhile(exc):
                raise
            with finance_transaction() as s:
                return in_transaction(s, fn, ctx)
    store.actor = ctx or store.actor
    return fn(store)


def _same_entry_posted_meanwhile(exc: IntegrityError) -> bool:
    """A journal entry's idempotency key already taken: MySQL error 1062 or SQLite's UNIQUE failure."""
    message = str(exc.orig if exc.orig is not None else exc)
    return "idempotency_key" in message and "fin_journal_entries" in message


def agency_name(store: Store, agency_id: Optional[int]) -> str:
    if not agency_id:
        return "This wallet"
    return store.scalar("SELECT name FROM agencies WHERE id = :id", id=agency_id) or f"Agency {agency_id}"
