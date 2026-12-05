"""
app/utils/flight/exchange_residual.py

Residual value of an exchange (a "downgrade"): the new itinerary costs less than what is left on
the old ticket, so the airline owes value back instead of collecting.

  Sabre       ExchangeBookingRS price comparison: a negative `amountReturned` (or a negative fare
              difference + change fee) is value given back.
  Travelport  CatalogOffering (Exchange Search): `ResidualPrice`, or a negative `ModifyPrice`.

Whether that value is refundable (to an MCO / EMD / back to the form of payment) or forfeited
(the airline keeps it — typical of non-refundable fares) is read from the supplier's flags when
present. When the supplier states nothing, the residual is treated as refundable pending review
by accounts (`refundable_source: "assumed"`): the value is frozen, never credited automatically,
so assuming "refundable" cannot pay anyone out by mistake, while assuming "forfeited" could
silently write off money the airline still owes.

Shape returned: {"amount": float > 0, "currency": str|None, "refundable": bool,
                 "refundable_source": "supplier"|"assumed"}  — or None when there is no residual.
"""

from typing import Any, Dict, Iterable, List, Optional

# Keys that state refundability, with True meaning "refundable" unless listed in _NEGATIVE_KEYS.
_FLAG_KEYS = ("refundableInd", "RefundableInd", "refundable", "Refundable", "isRefundable",
              "residualRefundableInd", "ResidualRefundable")
_NEGATIVE_KEYS = ("nonRefundableInd", "NonRefundableInd", "nonRefundable", "NonRefundable",
                  "forfeitInd", "ForfeitInd", "Forfeit", "forfeit", "residualForfeitInd")
# Keys that can only be about the residual (safe to read on a node that also describes the exchange)
_RESIDUAL_FLAG_KEYS = ("residualRefundableInd", "ResidualRefundable", "ResidualRefundableInd")
_RESIDUAL_NEGATIVE_KEYS = ("residualForfeitInd", "ResidualForfeitInd", "ResidualForfeit")
# Free-text residual / treatment types (Travelport `ResidualType`, Sabre `ResidualIndicator` …)
_TYPE_KEYS = ("ResidualType", "residualType", "ResidualIndicator", "residualIndicator", "ResidualTreatment",
              "residualTreatment")
_FORFEIT_WORDS = ("FORFEIT", "NONREF", "NON-REF", "NON_REF", "NOT REFUNDABLE", "NONREFUNDABLE")
_REFUND_WORDS = ("REFUND", "MCO", "EMD", "CREDIT", "FOP")


def parents_with(obj: Any, key: str) -> List[Dict[str, Any]]:
    """Every dict (at any depth) that holds `key` directly — e.g. the node an `amountReturned` sits on."""
    found: List[Dict[str, Any]] = []
    if isinstance(obj, dict):
        if key in obj:
            found.append(obj)
        for v in obj.values():
            found.extend(parents_with(v, key))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(parents_with(v, key))
    return found


def _bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("true", "y", "yes", "1"):
        return True
    if text in ("false", "n", "no", "0"):
        return False
    return None


def _dicts(nodes: Any) -> Iterable[Dict[str, Any]]:
    """The dicts among `nodes`, lists flattened (a dict's own children are never entered)."""
    if isinstance(nodes, dict):
        yield nodes
    elif isinstance(nodes, (list, tuple)):
        for n in nodes:
            yield from _dicts(n)


def _direct_flag(d: Any, positive: Iterable[str], negative: Iterable[str]) -> Optional[bool]:
    """A flag stated directly on `d` (never inside its children: a per-tax or change-fee `refundableInd`
    nested under the price says nothing about the residual)."""
    if not isinstance(d, dict):
        return None
    for key in negative:
        if key in d and _bool(d[key]) is not None:
            return not _bool(d[key])
    for key in positive:
        if key in d and _bool(d[key]) is not None:
            return _bool(d[key])
    for key in _TYPE_KEYS:
        text = str(d.get(key) or "").upper()
        if not text:
            continue
        if any(w in text for w in _FORFEIT_WORDS):
            return False
        if any(w in text for w in _REFUND_WORDS):
            return True
    return None


def refundable_flag(*nodes: Any) -> Optional[bool]:
    """
    The supplier's own statement about the residual (True refundable / False forfeited), else None.
    `nodes` are residual-level nodes (Travelport ResidualPrice, Sabre's amountReturned node): any refund
    indicator stated directly on them counts. Children (taxes, fees) are not read.
    """
    for d in _dicts(nodes):
        flag = _direct_flag(d, _FLAG_KEYS, _NEGATIVE_KEYS)
        if flag is not None:
            return flag
    return None


def residual_only_flag(*nodes: Any) -> Optional[bool]:
    """
    Residual-specific indicators stated directly on an exchange-level node (Sabre ExchangeDetails): only keys
    that can't mean anything else (`ResidualIndicator`, `residualRefundableInd` …). A plain `Refundable` there
    may describe the new fare or the change fee, so it is ignored.
    """
    for d in _dicts(nodes):
        flag = _direct_flag(d, _RESIDUAL_FLAG_KEYS, _RESIDUAL_NEGATIVE_KEYS)
        if flag is not None:
            return flag
    return None


def build(amount: Any, currency: Optional[str], refundable: Optional[bool]) -> Optional[Dict[str, Any]]:
    """A residual record for a positive amount, else None."""
    try:
        value = round(abs(float(amount)), 2)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return {
        "amount": value,
        "currency": currency,
        "refundable": True if refundable is None else bool(refundable),
        "refundable_source": "assumed" if refundable is None else "supplier",
    }


def sabre(signed_amount: Optional[float], currency: Optional[str], residual_nodes: Any,
          details: Any = None) -> Optional[Dict[str, Any]]:
    """
    Sabre: a negative exchange amount is value given back. `residual_nodes`: the node(s) holding
    `amountReturned` (their direct indicators count); `details`: ExchangeDetails (residual-specific keys only).
    """
    if signed_amount is None or signed_amount >= 0:
        return None
    flag = refundable_flag(residual_nodes)
    if flag is None:
        flag = residual_only_flag(details)
    return build(signed_amount, currency, flag)


def travelport(residual_price: Any, modify_price: Any, modify_amount: Optional[float],
               residual_amount: Optional[float], currency: Optional[str]) -> Optional[Dict[str, Any]]:
    """
    Travelport: ResidualPrice when given, else a negative ModifyPrice. Refundability is read from ResidualPrice's
    own indicators only; ModifyPrice is the price difference (its per-tax `refundableInd` are about taxes) and
    only a residual-specific key on it counts.
    """
    amount = residual_amount if residual_amount not in (None, 0) else (
        modify_amount if modify_amount is not None and modify_amount < 0 else None)
    if amount is None:
        return None
    flag = refundable_flag(residual_price)
    if flag is None:
        flag = residual_only_flag(modify_price)
    return build(amount, currency, flag)
