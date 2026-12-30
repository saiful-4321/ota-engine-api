"""
Our service fees (fin_fee_schedules): issue, void, refund and reissue fees, configured in the back
office (Finance → Fee Schedules). An agency-specific row wins over the default row; then a row for the
booking's route (domestic or international) wins over one for every route; then the newest row wins.
Every fee is posted Dr 2100 agency wallet / Cr 4300 service fee income, and the schedule version is
recorded on the journal entry (policy_version).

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
DOMESTIC, INTERNATIONAL = "domestic", "international"
HOME_COUNTRY = "BD"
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


def route_type(store: Store, booking_id: int) -> str:
    """
    Domestic when every airport of the booking is in Bangladesh; an unknown airport counts as abroad.
    An offline ticket has no flights in the system, so there it is what staff ticked.
    """
    flights = store.scalar("SELECT COUNT(*) FROM at_booking_segments WHERE booking_id = :b", b=booking_id)
    if not flights:
        ticked = store.scalar("SELECT is_domestic FROM at_bookings WHERE id = :b", b=booking_id)
        return DOMESTIC if ticked else INTERNATIONAL
    at_home = store.scalar(
        "SELECT COUNT(*) FROM at_booking_segments seg "
        "JOIN airports dep ON dep.iata_code = seg.origin JOIN countries dep_country ON dep_country.id = dep.country_id "
        "JOIN airports arr ON arr.iata_code = seg.destination JOIN countries arr_country ON arr_country.id = arr.country_id "
        "WHERE seg.booking_id = :b AND dep_country.iso2 = :home AND arr_country.iso2 = :home",
        b=booking_id, home=HOME_COUNTRY)
    return DOMESTIC if flights == at_home else INTERNATIONAL


def schedule(store: Store, event: str, agency_id: Optional[int], booking_id: int) -> Optional[dict]:
    today = store.now().date()
    rows = store.rows(
        "SELECT id, name, fee_type, value, basis, min_amount, max_amount, version, agency_id FROM fin_fee_schedules "
        "WHERE event = :e AND is_active = 1 AND deleted_at IS NULL "
        "  AND (agency_id = :a OR agency_id IS NULL) "
        "  AND (route_type IS NULL OR route_type = :r) "
        "  AND (valid_from IS NULL OR valid_from <= :d) AND (valid_to IS NULL OR valid_to >= :d) "
        "ORDER BY CASE WHEN agency_id IS NULL THEN 1 ELSE 0 END, CASE WHEN route_type IS NULL THEN 1 ELSE 0 END, "
        "  id DESC LIMIT 1",
        e=event, a=agency_id or 0, r=route_type(store, booking_id), d=today)
    return rows[0] if rows else None


def compute(store: Store, event: str, agency_id: Optional[int], base_amount, booking_id: int, tickets: int = 1,
            cap: Optional[Decimal] = None) -> Fee:
    """The fee for one event of a booking. `cap` (what is being credited back) bounds void / refund fees."""
    s = schedule(store, event, agency_id, booking_id)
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
