"""
Who pays what for a booking, across two billing tiers (port of the back office's
BookingWalletService::quote):

  platform  the main agency's wallet, charged the platform price
  sub       when a sub agent books: its own wallet, charged the main agency's price for it
            (platform price ± the main agency's sub_agency_pricing_rules row)

Amounts are converted from the fare currency into each wallet's currency with the Currencies
rates (`currencies.exchange_rate` = units of that currency per 1 BDT). A missing rate refuses the
operation rather than charging an unconverted amount.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional

from app.helpers.finance.money import D, ZERO, q4
from app.helpers.finance.store import Store
from app.helpers.finance.wallets import Wallet, WalletError, for_agency

TIER_PLATFORM = "platform"
TIER_SUB = "sub"


@dataclass
class Tier:
    tier: str
    agency_id: int
    agency_name: str
    wallet: Wallet
    fare_amount: Decimal      # in fare_currency
    fare_currency: str
    rate: Decimal             # 1 fare_currency = rate wallet currency
    amount: Decimal           # in the wallet's currency


def agency(store: Store, agency_id: int) -> Dict[str, Any]:
    row = store.row("SELECT id, name, parent_agency_id, is_house, status FROM agencies "
                    "WHERE id = :id AND deleted_at IS NULL", id=agency_id)
    if not row:
        raise WalletError(f"Agency {agency_id} does not exist", code="no_agency")
    return row


def billing_agency(store: Store, agency_row: Dict[str, Any]) -> Dict[str, Any]:
    """The main agency the platform bills (itself for a main agency). A deleted main agency bills no one."""
    if not agency_row.get("parent_agency_id"):
        return agency_row
    parent = store.row("SELECT id, name, parent_agency_id, is_house, status FROM agencies "
                       "WHERE id = :id AND deleted_at IS NULL", id=agency_row["parent_agency_id"])
    if not parent:
        raise WalletError(f"{agency_row['name']}'s main agency no longer exists, so it can't book.",
                          code="agency_inactive", http_status=403)
    return parent


def _assert_active(agency_row: Dict[str, Any]) -> None:
    """Only an active agency starts a sale. A suspended main agency stops its sub agents too."""
    if str(agency_row.get("status") or "").strip().lower() != "active":
        raise WalletError(f"{agency_row['name']} is not active, so it can't book, issue or reissue.",
                          code="agency_inactive", http_status=403)


def rate(store: Store, from_currency: str, to_currency: str) -> Decimal:
    """1 from_currency = X to_currency."""
    f, t = (from_currency or "BDT").upper(), (to_currency or "BDT").upper()
    if f == t:
        return Decimal(1)
    rows = {r["code"].upper(): D(r["exchange_rate"]) for r in store.rows(
        "SELECT code, exchange_rate FROM currencies WHERE code IN (:f, :t)", f=f, t=t)}
    if rows.get(f, ZERO) <= 0 or rows.get(t, ZERO) <= 0:
        raise WalletError(
            f"No exchange rate between {f} and {t}. Set both currencies' rates under "
            "Configuration → Travel Data → Currencies.", code="no_exchange_rate")
    return (rows[t] / rows[f]).quantize(Decimal("0.000000000001"))


def sale_rate(store: Store, currency: str) -> Optional[Decimal]:
    """
    1 unit of the currency in BDT for a new sale: the wallet's own rate. None when the currency has no rate or is
    switched off in the back office, so nothing is sold at a guessed price.
    """
    code = (currency or "BDT").upper()
    if code != "BDT" and not store.scalar("SELECT 1 FROM currencies WHERE code = :c AND status = 'Active'", c=code):
        return None
    try:
        return rate(store, code, "BDT")
    except WalletError:
        return None


def apply_rule(rule: Optional[Dict[str, Any]], platform_amount: Decimal, passengers: int) -> Decimal:
    """The sub agent's price under its main agency's rule (port of SubAgencyPricingRule::apply)."""
    if not rule or not rule.get("is_active"):
        return platform_amount
    value = D(rule["value"])
    if rule["amount_type"] == "percentage":
        delta = q4(platform_amount * value / 100)
    elif rule.get("flat_basis") == "per_passenger":
        delta = q4(value * max(1, passengers))
    else:
        delta = q4(value)
    result = platform_amount - delta if rule["adjustment"] == "discount" else platform_amount + delta
    return max(ZERO, q4(result))


def sub_agent_rule(store: Store, acting: Dict[str, Any], billing: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The price rule the main agency set for this sub agent; None when there is none, or it is another agency's."""
    rule = store.row(
        "SELECT parent_agency_id, adjustment, amount_type, value, flat_basis, is_active "
        "FROM sub_agency_pricing_rules WHERE sub_agency_id = :id", id=acting["id"])
    return rule if rule and int(rule["parent_agency_id"]) == int(billing["id"]) else None


def sub_agent_fare(rule: Optional[Dict[str, Any]], fare: Decimal, bdt_rate: Decimal, passengers: int) -> Decimal:
    """The sub agent's price in the fare's currency. A flat amount in the rule is BDT, so it is turned into that currency."""
    if rule and rule["amount_type"] != "percentage":
        rule = {**rule, "value": D(rule["value"]) / bdt_rate}
    return apply_rule(rule, fare, passengers)


def _tier(store: Store, tier: str, agency_row: Dict[str, Any], fare: Decimal, fare_currency: str,
          already_issued: bool = False) -> Tier:
    wallet = for_agency(store, int(agency_row["id"]))
    if wallet is None:
        raise WalletError(f"{agency_row['name']} has no wallet. Create one before booking.", code="no_wallet")
    # A frozen wallet can't start a sale, but a ticket the airline already issued is still owed
    if wallet.frozen and not already_issued:
        raise WalletError(f"{agency_row['name']}'s wallet is frozen.", code="wallet_frozen")
    r = rate(store, fare_currency, wallet.currency)
    return Tier(tier=tier, agency_id=int(agency_row["id"]), agency_name=agency_row["name"], wallet=wallet,
                fare_amount=q4(fare), fare_currency=fare_currency.upper(), rate=r, amount=q4(fare * r))


def quote(store: Store, acting_agency_id: int, fare_amount: Any, fare_currency: str, passengers: int = 1,
          apply_sub_rule: bool = True, already_issued: bool = False) -> List[Tier]:
    """
    What each tier pays for a platform-priced fare. With apply_sub_rule=False the sub agent pays the
    same fare amount as the main agency (used for amounts the main agency has no rule for, such as a
    reissue collection). already_issued=True charges a frozen wallet too: the airline already issued.
    """
    fare = q4(fare_amount)
    acting = agency(store, acting_agency_id)
    billing = billing_agency(store, acting)
    if not already_issued:   # a ticket the airline already issued is still owed
        _assert_active(acting)
        _assert_active(billing)
    tiers = [_tier(store, TIER_PLATFORM, billing, fare, fare_currency, already_issued)]
    if acting.get("parent_agency_id") and int(billing["id"]) != int(acting["id"]):
        sub_fare = fare
        if apply_sub_rule:
            sub_fare = sub_agent_fare(sub_agent_rule(store, acting, billing), fare, rate(store, fare_currency, "BDT"), passengers)
        tiers.append(_tier(store, TIER_SUB, acting, sub_fare, fare_currency, already_issued))
    return tiers
