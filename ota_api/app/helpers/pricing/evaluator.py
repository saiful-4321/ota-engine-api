"""
Pricing a fare: supplier commission, agent commission or markup, and AIT.

A port of the back office PricingEvaluationEngine::evaluateFare, reading everything from the
pricing config packet (config_store.py) instead of the database. The parity tests run the same
cases through both and require the same numbers, so change the two together.

    evaluator = PricingEvaluator(pricing_config().get()["data"])
    result = evaluator.evaluate(fare, search)

`fare`:   {"adult": {"count", "base_fare", "tax_fare", "taxes"?}, "child": ..., "infant": ...,
           "taxes": {code: amount} (per adult), "currency", "segments": count}
`search`: supplier_id, agency_id or fmg_ids, journey_type, plating_carrier, segments_data [...],
          origin/destination country and airport, pos_country, ...
"""
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.helpers.pricing.conditions import NOT_IN_OPERATORS, coalesce, matcher_for
from app.helpers.pricing.rule_book import RuleBook, carriers_of
from app.helpers.pricing.php_compat import (
    first, is_empty, last, lower_trim, php_round, text, to_float, to_int, unique,
)

PAX_TYPES = ("adult", "child", "infant")
CARRIER_TYPES = ("airline", "airlines", "carrier", "carriers", "marketing_carrier")
SEGMENT_ALL_TYPES = {"rbd": ["rbd", "booking_class"], "booking_class": ["rbd", "booking_class"],
                     "cabin_class": ["cabin_class", "cabin", "cabinClass"]}
JOURNEY_FIELDS = ("origin_country", "destination_country", "origin_airport", "destination_airport")
RETURN_NAMES = ("return", "roundtrip", "rt", "round")
MULTI_NAMES = ("multicity", "multi", "mc")


def _today(zone: str) -> str:
    """Today's date in the packet's timezone (Asia/Dhaka is UTC+6 all year, if tz data is missing)."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(zone)
    except Exception:
        tz = timezone(timedelta(hours=6))
    return datetime.now(tz).strftime("%Y-%m-%d")


# The rule books of the last packet: a packet stays the same object until a new version is published
_books_of: Tuple[Any, Dict[str, RuleBook]] = (None, {})


def _value_or(value: Any, default: Any) -> Any:
    """PHP `$value ?? $default`: only None falls back (an empty string does not)."""
    return default if value is None else value


class PricingEvaluator:
    def __init__(self, packet: Dict[str, Any], today: Optional[str] = None):
        """packet: the packet's "data". today: 'Y-m-d' in the packet's timezone (default: now)."""
        self.packet = packet
        self.today = today or _today(packet.get("timezone") or "Asia/Dhaka")
        self.base_currency = ((packet.get("currencies") or {}).get("base") or "BDT").upper()
        self.rates = (packet.get("currencies") or {}).get("rates") or {}

    # ── The whole calculation ────────────────────────────────────────────────

    def evaluate(self, fare: Dict[str, Any], search: Dict[str, Any]) -> Dict[str, Any]:
        search = dict(search)
        supplier_id = search.get("supplier_id")

        # Point of sale from the supplier when the caller did not give one
        supplier = (self._supplier(supplier_id) or {}) if not is_empty(supplier_id) else {}
        if is_empty(search.get("pos_country")) and not is_empty(supplier.get("pos_country")):
            search["pos_country"] = supplier["pos_country"]

        # Fixed amounts in a rule are in the rule's currency; the fare may be in another one
        currency = coalesce(fare, "currency")
        currency = coalesce(search, "currency") if currency is None else currency
        fare_currency = text(self.base_currency if currency is None else currency).upper()

        context = self._match_context(search)
        pax = self._pax_totals(fare)
        total_gross = 0.0
        for p in pax.values():
            total_gross += p["gross_fare"] * p["count"]

        trace: List[Dict[str, Any]] = []
        total_ait = 0

        # Layer 1: what the supplier pays us
        carriers = carriers_of(search)
        supplier_rule = self._first_match(self._supplier_rules(supplier_id, carriers), search, context)
        supplier_commission = 0
        if supplier_rule:
            fx = self._rule_fx(supplier_rule, fare_currency, pax, fare, search)
            if fx is None:
                return self._no_rate(supplier_rule, fare_currency)
            calc = self._commissions(supplier_rule, pax, fare, search, fx)
            supplier_commission = calc["total_comm"]
            trace.append({"layer": "supplier", "status": "matched", "rule_name": supplier_rule.get("name") or "Supplier Contract Rule",
                          "direction": calc["direction"], "total_commission": supplier_commission, "pax_details": calc["trace"]})
        else:
            trace.append({"layer": "supplier", "status": "no_match", "message": "No supplier rules matched. Gross = Net."})

        # Layer 2: what we give the agent
        fmg_ids = self._fmg_ids(search)
        search["fmg_ids"] = [to_int(i) for i in fmg_ids]

        agent_rule = self._first_match(self._agent_rules(supplier_id, fmg_ids, carriers), search, context)
        agent_commission = 0
        agent_markup = 0
        calc = None
        if agent_rule:
            fx = self._rule_fx(agent_rule, fare_currency, pax, fare, search)
            if fx is None:
                return self._no_rate(agent_rule, fare_currency)
            calc = self._commissions(agent_rule, pax, fare, search, fx)
            agent_commission = calc["total_comm"]
            total_ait = self._ait(pax, fare)
            trace.append({"layer": "agent_commission", "status": "matched", "rule_name": agent_rule.get("name") or "Agent Commercial Rule",
                          "direction": calc["direction"], "total_commission": agent_commission, "total_ait": total_ait,
                          "pax_details": calc["trace"]})
        else:
            trace.append({"layer": "agent_commission", "status": "no_match", "message": "No agent commission rules matched."})

        # Markup: from the matched rule, else the FMG's default markup
        if agent_rule:
            agent_markup = calc["total_markup"]
            if agent_markup > 0:
                trace.append({"layer": "agent_markup", "status": "matched",
                              "rule_name": (agent_rule.get("name") or "Agent Commercial Rule") + " (Embedded Markup)",
                              "markup_amount": agent_markup, "pax_details": calc["trace"]})
        elif fmg_ids or search.get("default_markup_percent") is not None \
                or (search.get("fmg_metadata") or {}).get("default_markup_percent") is not None:
            percent = coalesce(search, "default_markup_percent")
            percent = (search.get("fmg_metadata") or {}).get("default_markup_percent") if percent is None else percent
            percent = to_float(percent)
            if percent <= 0 and fmg_ids:
                percent = self._max_fmg_markup(fmg_ids)
            if percent > 0:
                agent_markup = total_gross * (percent / 100)
                trace.append({"layer": "agent_markup", "status": "fallback", "rule_name": "FMG Default Markup",
                              "markup_percent": percent, "markup_amount": agent_markup})

        # AIT is statutory: always worked out, even with no agent rule
        if total_ait == 0:
            total_ait = self._ait(pax, fare)
            if total_ait > 0:
                trace.append({"layer": "ait_statutory", "status": "applied", "message": "Statutory AIT applied.", "total_ait": total_ait})

        # Vendor charge: the supplier's own fee (BDT, once per booking), passed on to the agency
        vendor_charge = 0.0
        if to_float(supplier.get("vendor_charge")) > 0:
            charge_as_rule = {"currency": self.base_currency, "name": "Vendor charge"}
            fx = self._fx(charge_as_rule, fare_currency)
            if fx is None:
                return self._no_rate(charge_as_rule, fare_currency)
            vendor_charge = php_round(to_float(supplier["vendor_charge"]) * fx, 2)
            trace.append({"layer": "vendor_charge", "status": "applied",
                          "message": "Supplier vendor charge, once per booking.", "vendor_charge": vendor_charge})

        # Totals. The agent never gets more commission than the fare.
        if agent_commission > total_gross:
            agent_commission = total_gross
        agent_net_fare = max(0, php_round(total_gross - agent_commission + agent_markup + total_ait + vendor_charge, 2))
        supplier_net = max(0, php_round(total_gross - supplier_commission + vendor_charge, 2))
        ota_profit = php_round(supplier_commission - agent_commission + agent_markup, 2)

        # Margin guard: the agent gets more commission than the supplier pays us
        margin_alert = agent_commission > 0 and agent_commission > supplier_commission
        margin_guard = (self.packet.get("policies") or {}).get("margin_guard") or "block"
        bookable = not (margin_alert and margin_guard == "block")
        if margin_alert:
            trace.append({"layer": "margin_guard", "status": "alert" if bookable else "blocked",
                          "message": "Agent commission is higher than supplier commission." if supplier_commission > 0
                          else "Agent commission is given with no supplier commission.",
                          "shortfall": php_round(agent_commission - supplier_commission, 2)})

        trace.append({"layer": "summary", "total_gross": total_gross, "supplier_commission": supplier_commission,
                      "supplier_net": supplier_net, "agent_commission": agent_commission, "agent_markup": agent_markup,
                      "total_ait": total_ait, "vendor_charge": vendor_charge, "ota_profit": ota_profit,
                      "agent_net_fare": agent_net_fare})

        matched = [r for r in (supplier_rule, agent_rule) if r]
        return {
            "success": True,
            "data": {
                "total_gross": total_gross,
                "supplier_net": supplier_net,
                "trace": trace,
                "net_fare": agent_net_fare,
                "ota_profit": ota_profit,
                "supplier_commission": supplier_commission,
                "agent_commission": agent_commission,
                "agent_markup": agent_markup,
                "total_ait": total_ait,
                "vendor_charge": vendor_charge,
                "ait_detail": self._ait_detail(pax, fare, total_ait),
                "matched_rule_ids": [r["id"] for r in matched if r.get("id")],
                "matched_rules": [{"id": r.get("id"), "uuid": r.get("uuid"), "name": r.get("name"), "rule_type": r.get("rule_type"),
                                   "commission_on_reissue": bool(r.get("commission_on_reissue"))}
                                  for r in matched],
                "pax_totals": pax,
                "pos_country": search.get("pos_country"),
                "currency": fare_currency,
                "margin_alert": margin_alert,
                "margin_guard": margin_guard,
                "bookable": bookable,
            },
        }

    # ── Which rules apply ────────────────────────────────────────────────────

    def _supplier(self, supplier_id: Any) -> Optional[Dict[str, Any]]:
        return (self.packet.get("suppliers") or {}).get(text(supplier_id))

    def _active_supplier_ids(self) -> List[int]:
        return [int(sid) for sid, s in (self.packet.get("suppliers") or {}).items() if s.get("is_active")]

    def _rules_for_supplier(self, rules: List[Dict[str, Any]], supplier_id: Any) -> List[Dict[str, Any]]:
        """Global rules, plus the supplier's own rules when that supplier is active."""
        sid = to_int(supplier_id) if not is_empty(supplier_id) else None
        active = self._active_supplier_ids()
        inactive = sid is not None and active and sid not in active
        if sid is not None and not inactive:
            return [r for r in rules if r.get("supplier_id") is None or to_int(r["supplier_id"]) == sid]
        return [r for r in rules if r.get("supplier_id") is None]

    def _date_valid(self, item: Dict[str, Any]) -> bool:
        valid_from, valid_to = item.get("valid_from"), item.get("valid_to")
        if not is_empty(valid_from) and text(valid_from)[:10] > self.today:
            return False
        if not is_empty(valid_to) and text(valid_to)[:10] < self.today:
            return False
        return True

    @staticmethod
    def _by_precedence(rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Priority, then supplier-specific, then FMG-specific, then newest."""
        return sorted(rules, key=lambda r: (to_int(r.get("priority")), int(not is_empty(r.get("supplier_id"))),
                                            int(bool(r.get("fmg_ids"))), to_int(r.get("id"))), reverse=True)

    def _rule_books(self) -> Dict[str, RuleBook]:
        """Supplier and agent rules in precedence order, grouped by airline; made once for each packet."""
        global _books_of
        rules = self.packet.get("rules") or []
        packet_rules, books = _books_of
        if packet_rules is not rules:
            books = {
                "supplier": RuleBook(self._by_precedence([r for r in rules if r.get("rule_type") == "supplier"])),
                "agent": RuleBook(self._by_precedence([r for r in rules if r.get("rule_type") in ("agent", "markup")])),
            }
            _books_of = (rules, books)
        return books

    def _supplier_rules(self, supplier_id: Any, carriers: Optional[set] = None) -> List[Dict[str, Any]]:
        """carriers: the fare's carriers, to read only the rules that can match them (None: all)."""
        rules = self._rules_for_supplier(self._rule_books()["supplier"].for_carriers(carriers), supplier_id)
        return [r for r in rules if self._date_valid(r)]

    def _agent_rules(self, supplier_id: Any, fmg_ids: List[int], carriers: Optional[set] = None) -> List[Dict[str, Any]]:
        rules = self._rules_for_supplier(self._rule_books()["agent"].for_carriers(carriers), supplier_id)
        wanted = {int(i) for i in fmg_ids}
        rules = [r for r in rules if not r.get("fmg_ids") or wanted & {int(i) for i in r["fmg_ids"]}]
        return [r for r in rules if self._date_valid(r)]

    def _fmg_ids(self, search: Dict[str, Any]) -> List[int]:
        """The agency's FMGs (given, or looked up from the agency), keeping only active, date-valid ones."""
        fmg_ids = list(search.get("fmg_ids") or [])
        if search.get("fmg_id") is not None and search["fmg_id"] not in fmg_ids:
            fmg_ids.append(search["fmg_id"])
        fmg_ids = unique(fmg_ids)

        if not fmg_ids and (not is_empty(search.get("agency_id")) or not is_empty(search.get("agent_id"))):
            agency_id = coalesce(search, "agency_id", "agent_id")
            fmg_ids = list((self.packet.get("agency_fmgs") or {}).get(text(agency_id)) or [])

        if not fmg_ids:
            return []
        fmgs = self.packet.get("fmgs") or {}
        return [int(i) for i in sorted({to_int(i) for i in fmg_ids})
                if text(i) in fmgs and self._date_valid(fmgs[text(i)])]

    def _max_fmg_markup(self, fmg_ids: List[int]) -> float:
        fmgs = self.packet.get("fmgs") or {}
        percents = [to_float(fmgs[text(i)].get("default_markup_percent")) for i in fmg_ids if text(i) in fmgs]
        return max(percents) if percents else 0.0

    # ── Rule matching ────────────────────────────────────────────────────────

    @staticmethod
    def _journey(value: Any) -> Optional[str]:
        if isinstance(value, list):
            value = first(value)
        if is_empty(value):
            return None
        clean = text(value).replace("_", "").replace("-", "").strip().lower()
        if clean in RETURN_NAMES:
            return "roundtrip"
        if clean in MULTI_NAMES:
            return "multicity"
        if clean in ("oneway", "one", "ow"):
            return "oneway"
        return clean

    def _first_match(self, rules: List[Dict[str, Any]], search: Dict[str, Any], context: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        for rule in rules:
            if not is_empty(rule.get("supplier_id")):
                if is_empty(search.get("supplier_id")) or to_int(rule["supplier_id"]) != to_int(search["supplier_id"]):
                    continue

            if rule.get("fmg_ids"):
                if not {text(i) for i in rule["fmg_ids"]} & {text(i) for i in (search.get("fmg_ids") or [])}:
                    continue

            rule_journeys = [j for j in (self._journey(j) for j in (rule.get("journey_types") or [])) if not is_empty(j)]
            search_journey = self._journey(search.get("journey_type")) if not is_empty(search.get("journey_type")) else None
            if rule_journeys and (not search_journey or search_journey not in rule_journeys):
                continue

            if self._conditions_match(rule, search, context):
                return rule
        return None

    def _conditions_match(self, rule: Dict[str, Any], search: Dict[str, Any], context: Dict[str, Any]) -> bool:
        conditions = rule.get("conditions") or []
        if not conditions:
            return True

        operator = text(_value_or(rule.get("logical_operator"), "AND")).upper()
        checked = matched = 0
        for cond in conditions:
            if not isinstance(cond, dict) or cond.get("type") is None:
                continue
            checked += 1
            if self._condition_matches(cond, search, rule, context):
                matched += 1
                if operator == "OR":
                    return True
            elif operator == "AND":
                return False

        # AND: every checked condition matched. OR: none did. Nothing checkable never matches.
        return checked > 0 and operator == "AND" and matched == checked

    def _condition_matches(self, cond: Dict[str, Any], search: Dict[str, Any], rule: Dict[str, Any], context: Dict[str, Any]) -> bool:
        """Journey-level reading of a condition (see the PHP conditionMatches for the why)."""
        matcher = matcher_for(cond["type"])
        if not matcher:
            return False  # an unknown condition never matches: a rule must not apply wider than written
        kind = lower_trim(cond["type"])
        operator = lower_trim(cond.get("operator") if cond.get("operator") is not None else "is_in")
        positive = operator not in NOT_IN_OPERATORS

        if kind in CARRIER_TYPES:
            mode = rule.get("carrier_match_mode") or "plating"
            if mode == "plating" and not is_empty(context["plating"]):
                return matcher.match(cond, {"marketing_carrier": context["plating"]})
            if mode != "any_segment" and positive:
                return self._every_segment(matcher, cond, search, context, ["marketing_carrier", "airline", "marketing_airline"], "marketing_carrier")
            return matcher.match(cond, search)

        if kind in SEGMENT_ALL_TYPES and positive:
            keys = SEGMENT_ALL_TYPES[kind]
            return self._every_segment(matcher, cond, search, context, keys, keys[0])

        if kind in JOURNEY_FIELDS and kind in context["journey"]:
            return matcher.match(cond, {kind: context["journey"][kind]})

        if kind == "stops" and context["stops"] is not None:
            return matcher.match(cond, {"stops": text(context["stops"])})

        return matcher.match(cond, search)

    @staticmethod
    def _every_segment(matcher, cond, search, context, keys, as_key) -> bool:
        """Every segment carrying the field must match; without segment data, match the request as given."""
        values = []
        for seg in context["segments"]:
            for key in keys:
                if not is_empty(seg.get(key)):
                    values.append(seg[key])
                    break
        if not values:
            return matcher.match(cond, search)
        return all(matcher.match(cond, {as_key: v}) for v in values)

    def _match_context(self, search: Dict[str, Any]) -> Dict[str, Any]:
        """Plating carrier, journey origin/destination, stops per leg."""
        segs = coalesce(search, "segments_data", "segments")
        segs = [s for s in segs if isinstance(s, dict)] if isinstance(segs, list) else []
        journey_type = text(first(search.get("journey_type")) if isinstance(search.get("journey_type"), list) else search.get("journey_type"))
        journey_type = journey_type.lower().replace("_", "").replace("-", "").replace(" ", "")
        is_return = journey_type in RETURN_NAMES
        is_multi = journey_type in MULTI_NAMES

        legs = self._legs(segs, is_return)

        journey: Dict[str, Any] = {}
        for kind in ("country", "airport"):
            origin = legs[0][0].get(f"origin_{kind}") if legs else None
            ends = [e for e in (leg[-1].get(f"destination_{kind}") for leg in legs) if not is_empty(e)]
            if is_empty(origin):
                given = search.get(f"origin_{kind}")
                origin = first(given) if isinstance(given, list) else given
                origin = None if is_empty(origin) else origin
            if not ends:
                raw = search.get(f"destination_{kind}")
                ends = [e for e in (raw if isinstance(raw, list) else [raw]) if not is_empty(e)]
            if is_multi:
                dest = ends
            elif is_return:
                dest = ends[0] if ends else None
            else:
                dest = ends[-1] if ends and not is_empty(ends[-1]) else None
            if isinstance(dest, list) and len(dest) == 1:
                dest = dest[0]
            if not is_empty(origin):
                journey[f"origin_{kind}"] = origin
            if not is_empty(dest):
                journey[f"destination_{kind}"] = dest

        explicit = coalesce(search, "stops", "max_stops")
        stops = None
        if (explicit is None or explicit == "" or explicit == []) and legs:
            if not any(seg.get("stops") is not None for seg in segs):
                stops = max(max(0, len(leg) - 1) for leg in legs)

        return {
            "segments": segs,
            "plating": coalesce(search, "plating_carrier", "validating_carrier"),
            "journey": journey,
            "stops": stops,
        }

    @staticmethod
    def _legs(segs: List[Dict[str, Any]], is_return: bool) -> List[List[Dict[str, Any]]]:
        """An explicit leg index when given; a return splits in half; otherwise a break in routing starts a leg."""
        if not segs:
            return []
        leg_key = next((k for k in ("leg", "leg_index", "journey_index", "leg_no") if segs[0].get(k) is not None), None)
        if leg_key:
            grouped: Dict[str, List[Dict[str, Any]]] = {}
            for seg in segs:
                key = text(seg.get(leg_key) if seg.get(leg_key) is not None else "0")
                grouped.setdefault(key, []).append(seg)
            return list(grouped.values())
        if is_return and len(segs) >= 2:
            half = math.ceil(len(segs) / 2)
            return [segs[:half], segs[half:]]

        legs, current = [], []
        for seg in segs:
            prev = current[-1] if current else None
            if prev and not is_empty(seg.get("origin_airport")) and not is_empty(prev.get("destination_airport")) \
                    and text(seg["origin_airport"]).upper() != text(prev["destination_airport"]).upper():
                legs.append(current)
                current = []
            current.append(seg)
        if current:
            legs.append(current)
        return legs

    # ── Money ────────────────────────────────────────────────────────────────

    @staticmethod
    def _pax_totals(fare: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        totals = {}
        for pt in PAX_TYPES:
            block = fare.get(pt) if isinstance(fare.get(pt), dict) else {}
            default_count = coalesce(fare, "adult_count") if pt == "adult" else 0
            count = coalesce(block, "count")
            count = to_int((1 if default_count is None else default_count) if count is None else count)
            base = coalesce(block, "base_fare")
            base = to_float((fare.get("base_fare") if pt == "adult" else 0) if base is None else base)
            tax = coalesce(block, "tax_fare")
            tax = to_float((fare.get("tax_fare") if pt == "adult" else 0) if tax is None else tax)
            totals[pt] = {"count": count, "base_fare": base, "tax_fare": tax, "gross_fare": base + tax}
        return totals

    @staticmethod
    def _pax_taxes(fare: Dict[str, Any], pt: str) -> Dict[str, float]:
        """One passenger's taxes (code -> amount). Infants pay none of the shared per-adult taxes."""
        block = fare.get(pt) if isinstance(fare.get(pt), dict) else {}
        taxes = block.get("taxes")
        if taxes is None:
            taxes = {} if pt == "infant" else (fare.get("taxes") or {})
        return {text(code).strip().upper(): to_float(amount) for code, amount in (taxes.items() if isinstance(taxes, dict) else [])}

    def _commissions(self, rule, pax, fare, search, fx: float) -> Dict[str, Any]:
        payout = rule.get("payout_structure") or {}
        payout = payout if isinstance(payout, dict) else {}
        direction = self._direction(search)

        total_comm = 0
        total_markup = 0
        trace = []
        markup_key = "markup" if payout.get("markup") is not None else ("embedded_markup" if payout.get("embedded_markup") is not None else "markup")

        for pt in PAX_TYPES:
            count = pax[pt]["count"]
            if count == 0:
                continue
            base, tax, gross = pax[pt]["base_fare"], pax[pt]["tax_fare"], pax[pt]["gross_fare"]

            b = self._component(payout, "base", pt, base, fx)
            a = self._component(payout, "additional", pt, max(0.0, base - b), fx)
            t = self._tax_commission(payout, pt, tax, fare, fx)
            s = self._segment_commission(payout, pt, fare, fx)

            # A passenger's commission never exceeds that passenger's fare
            unit = b + a + t + s
            if unit > gross and unit > 0:
                scale = gross / unit
                b, a, t, s = b * scale, a * scale, t * scale, s * scale

            pax_comm = php_round((b + a + t + s) * count, 2)
            total_comm += pax_comm

            markup = self._component(payout, markup_key, pt, gross, fx)
            pax_markup = php_round(markup * count, 2)
            total_markup += pax_markup

            if pax_comm <= 0 and pax_markup <= 0 and count <= 0:
                continue
            base_block = payout.get("base") if isinstance(payout.get("base"), dict) else {}
            trace.append({
                "pax_type": pt, "count": count, "direction": direction,
                "base_commission": php_round(b, 2),
                "base_rate": to_float(_value_or(base_block.get(pt), 0)),
                "base_type": _value_or(base_block.get("type"), "percentage"),
                "additional_commission": php_round(a, 2), "tax_commission": php_round(t, 2),
                "segment_commission": php_round(s, 2), "total_pax_commission": pax_comm,
                "markup": php_round(markup, 2), "total_pax_markup": pax_markup,
            })

        return {"total_comm": php_round(total_comm, 2), "total_markup": php_round(total_markup, 2), "direction": direction, "trace": trace}

    @staticmethod
    def _direction(search: Dict[str, Any]) -> str:
        """Inbound when the journey starts abroad and ends in the point-of-sale country."""
        pick = lambda v, end=False: (last(v) if end else first(v)) if isinstance(v, list) else ("" if v is None else v)
        origin = pick(search.get("origin_country"))
        dest = pick(search.get("destination_country"), end=True)
        pos = pick(search.get("pos_country"))

        if is_empty(origin) or is_empty(dest):
            segs = coalesce(search, "segments_data", "segments")
            if isinstance(segs, list) and segs:
                if is_empty(origin) and isinstance(segs[0], dict) and segs[0].get("origin_country") is not None:
                    origin = segs[0]["origin_country"]
                if is_empty(dest) and isinstance(segs[-1], dict) and segs[-1].get("destination_country") is not None:
                    dest = segs[-1]["destination_country"]

        if not is_empty(origin) and not is_empty(pos) and text(origin).upper() != text(pos).upper() \
                and not is_empty(dest) and text(dest).upper() == text(pos).upper():
            return "inbound"
        return "outbound"

    @staticmethod
    def _component(payout, key, pt, amount, fx: float):
        """One part of a payout: a percentage of `amount`, or a fixed amount in the rule's currency."""
        block = payout.get(key)
        if not isinstance(block, dict):
            return 0
        entry = block.get(pt)
        entry = 0 if entry is None else entry
        kind = _value_or(block.get("type"), "percentage")
        if isinstance(entry, dict):
            value = to_float(_value_or(coalesce(entry, "value", "markup_value", "commission_value"), 0))
            kind = _value_or(coalesce(entry, "type", "markup_type", "commission_type"), kind)
        else:
            value = to_float(entry)
        return amount * (value / 100) if kind == "percentage" else value * fx

    def _tax_commission(self, payout, pt, tax_fare: float, fare, fx: float) -> float:
        total = 0.0
        block = payout.get("tax")
        if not isinstance(block, dict) and not isinstance(block, list):
            return total
        blocks = [block] if isinstance(block, dict) and (block.get("type") is not None or block.get("adult") is not None) \
            else (list(block.values()) if isinstance(block, dict) else block)

        for tax_block in blocks:
            if not isinstance(tax_block, dict):
                continue
            entry = tax_block.get(pt)
            entry = 0 if entry is None else entry
            value = to_float(_value_or(entry.get("value"), 0)) if isinstance(entry, dict) else to_float(entry)
            if value == 0.0:
                continue

            codes = _value_or(tax_block.get("codes"), [])
            pax_taxes = self._pax_taxes(fare, pt)
            coded_tax = 0.0
            for code in (codes if isinstance(codes, list) else []):
                coded_tax += pax_taxes.get(text(code).strip().upper(), 0.0)

            if _value_or(tax_block.get("type"), "percentage") == "percentage":
                applicable = tax_fare if is_empty(codes) else coded_tax
                total += applicable * (value / 100)
            elif is_empty(codes) or coded_tax > 0:
                total += value * fx  # a fixed amount on named taxes is paid only when the passenger pays one
        return total

    @staticmethod
    def _segment_commission(payout, pt, fare, fx: float) -> float:
        block = payout.get("segment")
        if block is None:
            return 0.0
        entry = block.get(pt) if isinstance(block, dict) else None
        entry = 0 if entry is None else entry
        value = to_float(_value_or(entry.get("value"), 0)) if isinstance(entry, dict) else to_float(entry)
        segments = to_int(1 if fare.get("segments") is None else fare.get("segments"))
        return value * segments * fx

    def _ait_settings(self) -> Tuple[float, str, List[str]]:
        """AIT rate (%), method, and the taxes left out of its base (BSP-BD mode only)."""
        ait = self.packet.get("ait") or {}
        method = text(ait.get("method") or "")
        excluded = [text(c).strip().upper() for c in (ait.get("excluded_taxes") or [])] if method == "bsp_bd" else []
        return to_float(_value_or(ait.get("rate"), 0.3)), method, excluded

    def _ait_base(self, pax, fare) -> float:
        """What AIT is charged on: the gross; in BSP-BD mode each passenger's excluded taxes come off first."""
        _, _, excluded = self._ait_settings()
        base = 0.0
        for pt, p in pax.items():
            if p["count"] <= 0:
                continue
            taxes = self._pax_taxes(fare, pt)
            off = 0.0
            for code in excluded:
                off += taxes.get(code, 0.0)
            base += max(0.0, p["gross_fare"] - off) * p["count"]
        return base

    def _ait(self, pax, fare) -> float:
        rate, _, _ = self._ait_settings()
        return php_round(self._ait_base(pax, fare) * (rate / 100), 2)

    def _ait_detail(self, pax, fare, total_ait: float) -> Dict[str, Any]:
        """How the AIT was worked out, to show it: rate × base, with the taxes left out of the base."""
        rate, method, excluded = self._ait_settings()
        return {"rate": rate, "method": method, "excluded_taxes": excluded,
                "base": php_round(self._ait_base(pax, fare), 2), "amount": total_ait}

    # ── Currency ─────────────────────────────────────────────────────────────

    def _rule_currency(self, rule) -> str:
        return text(rule.get("currency") or self.base_currency).upper()

    def _fx(self, rule, fare_currency: str) -> Optional[float]:
        """Multiplier from the rule's currency to the fare's; None when a rate is missing."""
        rule_currency = self._rule_currency(rule)
        if rule_currency == fare_currency:
            return 1.0
        rate_from = to_float(self.rates.get(rule_currency, 0))
        rate_to = to_float(self.rates.get(fare_currency, 0))
        return rate_to / rate_from if rate_from > 0 and rate_to > 0 else None

    def _rule_fx(self, rule, fare_currency: str, pax, fare, search) -> Optional[float]:
        """The rate for a rule's fixed amounts. A rule of percentages only needs none: any rate gives the same."""
        fx = self._fx(rule, fare_currency)
        if fx is None and self._same_at_any_rate(rule, pax, fare, search):
            return 1.0
        return fx

    def _same_at_any_rate(self, rule, pax, fare, search) -> bool:
        at_zero, at_one = (self._commissions(rule, pax, fare, search, rate) for rate in (0.0, 1.0))
        return (at_zero["total_comm"], at_zero["total_markup"]) == (at_one["total_comm"], at_one["total_markup"])

    def _no_rate(self, rule, fare_currency: str) -> Dict[str, Any]:
        return {
            "success": False,
            "error": "no_exchange_rate",
            "message": f"No exchange rate between {self._rule_currency(rule)} and {fare_currency} for rule "
                       f"'{rule.get('name') or ''}'. Set both rates under Currencies.",
        }
