"""
app/helpers/flight/bdt.py

What an agency pays for a flight, in BDT. Suppliers sell in their own currency and wallets are in BDT, so every price
is turned into BDT here, once, with the rate and rounding of the wallet hold (finance/pricing.py). The supplier's own
amount and currency stay beside it: booking and issuing send those.
"""

import logging
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional

from app.helpers.finance.money import D, q2, q4
from app.helpers.finance.pricing import agency, billing_agency, sale_rate, sub_agent_fare, sub_agent_rule
from app.helpers.finance.store import finance_transaction
from app.helpers.finance.wallets import WalletError
from app.helpers.pricing.service import MODE_OFF, pricing_mode
from app.utils.flight.errors import PriceChangedError

logger = logging.getLogger("pricing")

BDT = "BDT"
NO_BDT_PRICE = "This fare can't be booked now, because we have no BDT price for it. Please choose another flight or ask our team."
NOT_PRICED = "This fare can't be booked now. Please choose another flight or ask our team."


def bdt_rates(currencies: Iterable[Optional[str]]) -> Dict[str, Decimal]:
    """1 unit = X BDT, per currency. A currency we can't sell in is left out."""
    with finance_transaction() as store:
        rates = {code: sale_rate(store, code) for code in {str(c).upper() for c in currencies if c}}
    missing = [code for code, rate in rates.items() if rate is None]
    if missing:
        logger.warning("No BDT rate for %s: its fares can't be booked", ", ".join(missing))
    return {code: rate for code, rate in rates.items() if rate is not None}


def assert_has_rate(currency: Optional[str]) -> None:
    """Refuses a sale in a currency without a BDT rate, instead of taking its amount as BDT."""
    code = (currency or BDT).upper()
    if not bdt_rates([code]):
        raise WalletError(NO_BDT_PRICE, code="no_exchange_rate")


def to_wallet(amount: Any, rate: Decimal) -> Decimal:
    """The amount the wallet holds for it, shown with two decimals."""
    return q2(q4(q4(amount) * rate))


class AgencyPrices:
    """The prices of one agency. A sub agent pays its main agency's price, which is all it gets to see."""

    def __init__(self, agency_id: int, passengers: int, rates: Dict[str, Decimal]):
        self.passengers = passengers
        self.rates = rates
        with finance_transaction() as store:
            acting = agency(store, agency_id)
            billing = billing_agency(store, acting)
            self.is_sub_agent = int(billing["id"]) != int(acting["id"])
            self.rule = sub_agent_rule(store, acting, billing) if self.is_sub_agent else None

    def of(self, currency: Optional[str], gross: Any, pricing: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """The BDT price of a fare. `pricing`: its agent_pricing; with live pricing off there is none and the fare is the price."""
        rate = self.rates.get((currency or BDT).upper())
        if rate is None:
            return _not_bookable(NO_BDT_PRICE)
        if pricing is None and pricing_mode() == MODE_OFF:
            pricing = {"bookable": bool(gross), "net_fare": gross, "taxes": 0}
        if not pricing or not pricing.get("bookable"):
            return _not_bookable(NOT_PRICED)       # why (our margin, a supplier's fault) is not for agencies
        return self._sub_agent_price(pricing, rate) if self.is_sub_agent else _price(pricing, rate)

    def _sub_agent_price(self, pricing: Dict[str, Any], rate: Decimal) -> Dict[str, Any]:
        """Its own total. Commission, markup and AIT are its main agency's, so they become one amount."""
        fare = sub_agent_fare(self.rule, q4(pricing["net_fare"]), rate, self.passengers)
        net, taxes = to_wallet(fare, rate), to_wallet(pricing.get("taxes") or 0, rate)
        base = to_wallet(pricing["gross"], rate) - taxes if pricing.get("gross") else net - taxes
        return _view(net=net, base=base, taxes=taxes, adjustment=net - base - taxes)


def _price(pricing: Dict[str, Any], rate: Decimal) -> Dict[str, Any]:
    """Each part is rounded by itself, so the base fare takes the last paisa: the lines always add up to the total."""
    part = {key: to_wallet(pricing.get(key) or 0, rate)
            for key in ("net_fare", "taxes", "agent_commission", "markup", "ait", "vendor_charge")}
    base = (part["net_fare"] + part["agent_commission"]
            - part["taxes"] - part["markup"] - part["ait"] - part["vendor_charge"])
    return _view(net=part["net_fare"], base=base, taxes=part["taxes"], commission=part["agent_commission"],
                 markup=part["markup"], ait=part["ait"], vendor_charge=part["vendor_charge"])


def _view(net: Decimal, base: Decimal, taxes: Decimal, **parts: Decimal) -> Dict[str, Any]:
    amounts = {"net_fare": net, "gross": base + taxes, "base": base, "taxes": taxes, "commission": 0, "markup": 0,
               "ait": 0, "vendor_charge": 0, "adjustment": 0, **parts}
    return {"currency": BDT, "bookable": True, "message": None, **{key: float(amount) for key, amount in amounts.items()}}


def _not_bookable(message: str) -> Dict[str, Any]:
    return {"currency": BDT, "bookable": False, "message": message}


def add_to_flights(flights: List[Dict[str, Any]], agency_id: int, passengers: int) -> None:
    """Each flight gets its `bdt` price, and its change and cancel charges in BDT."""
    if not flights:
        return
    penalties = [penalty for flight in flights for penalty in flight.get("penalties") or []]
    rates = bdt_rates([item.get("currency") for item in [*flights, *penalties]])
    prices = AgencyPrices(agency_id, passengers, rates)
    for flight in flights:
        flight["bdt"] = prices.of(flight.get("currency"), flight.get("numericPrice"), flight.get("agent_pricing"))
    for penalty in penalties:
        _add_to_penalty(penalty, rates)


def _add_to_penalty(penalty: Dict[str, Any], rates: Dict[str, Decimal]) -> None:
    """None when it can't be told in BDT: the agency is then asked to check with us."""
    if penalty.get("amount") is None:
        return
    rate = rates.get(str(penalty.get("currency") or BDT).upper())
    penalty["amount_bdt"] = float(to_wallet(penalty["amount"], rate)) if rate is not None else None


def price_of(currency: Optional[str], gross: Any, pricing: Optional[Dict[str, Any]], agency_id: int,
             passengers: int) -> Dict[str, Any]:
    """The BDT price of one fare, for the price check."""
    return AgencyPrices(agency_id, passengers, bdt_rates([currency or BDT])).of(currency, gross, pricing)


def assert_agreed(agreed_bdt: Optional[float], price: Dict[str, Any]) -> None:
    """The wallet never holds more than the total the agent agreed to. A lower price goes ahead."""
    if agreed_bdt is None:
        return
    if not price["bookable"]:
        raise WalletError(price["message"], code="no_exchange_rate")
    if D(price["net_fare"]) > q2(agreed_bdt):
        raise PriceChangedError(f"The price is now BDT {price['net_fare']:,.2f}. Nothing is booked yet. Book again if you agree.",
                                {"currency": BDT, "amount": price["net_fare"]})
