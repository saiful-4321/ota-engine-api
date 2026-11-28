"""
Our service fees (fin_fee_schedules): issue, void, refund and reissue fees, configured in the back
office (Finance → Fee Schedules). An agency-specific row wins over the default row; within the same
scope the newest row wins. Every fee is posted Dr 2100 agency wallet / Cr 4300 service fee income,
and the schedule version is recorded on the journal entry (policy_version).

  flat     value BDT per ticket (basis per_ticket) or once per booking (per_booking)
  percent  value % of the amount the fee applies to (issue: the agency price; refund: the refund;
           reissue: the collection; void: the amount credited back)
  min / max bound the result; a void or refund fee never exceeds what is being credited back.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from app.helpers.finance.money import D, ZERO, q4
from app.helpers.finance.store import Store

ISSUE, VOID, REFUND, REISSUE = "issue", "void", "refund", "reissue"
SERVICE_FEES = "4300"


@dataclass
class Fee:
    amount: Decimal
    schedule_id: Optional[int] = None
    version: Optional[int] = None
    name: Optional[str] = None

    @property
    def policy_version(self) -> Optional[str]:
        return f"fee_schedule:{self.schedule_id}:v{self.version}" if self.schedule_id else None


NO_FEE = Fee(ZERO)


def schedule(store: Store, event: str, agency_id: Optional[int]) -> Optional[dict]:
    today = store.now().date()
    rows = store.rows(
        "SELECT id, name, fee_type, value, basis, min_amount, max_amount, version, agency_id FROM fin_fee_schedules "
        "WHERE event = :e AND is_active = 1 AND deleted_at IS NULL "
        "  AND (agency_id = :a OR agency_id IS NULL) "
        "  AND (valid_from IS NULL OR valid_from <= :d) AND (valid_to IS NULL OR valid_to >= :d) "
        "ORDER BY CASE WHEN agency_id IS NULL THEN 1 ELSE 0 END, id DESC LIMIT 1",
        e=event, a=agency_id or 0, d=today)
    return rows[0] if rows else None


def compute(store: Store, event: str, agency_id: Optional[int], base_amount, tickets: int = 1,
            cap: Optional[Decimal] = None) -> Fee:
    """The fee for one event. `cap` (what is being credited back) bounds void / refund fees."""
    s = schedule(store, event, agency_id)
    if not s:
        return NO_FEE
    value = D(s["value"])
    if s["fee_type"] == "percent":
        amount = q4(D(base_amount) * value / 100)
    else:
        amount = q4(value * (max(1, tickets) if s["basis"] == "per_ticket" else 1))
    amount = max(amount, D(s["min_amount"]))
    if s["max_amount"] is not None:
        amount = min(amount, D(s["max_amount"]))
    if cap is not None:
        amount = min(amount, max(ZERO, q4(cap)))
    amount = max(ZERO, q4(amount))
    if amount == 0:
        return NO_FEE
    return Fee(amount=amount, schedule_id=int(s["id"]), version=int(s["version"]), name=s["name"])
