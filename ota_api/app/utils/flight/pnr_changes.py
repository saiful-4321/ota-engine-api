"""
app/utils/flight/pnr_changes.py

Supplier-neutral rules for booking changes, applied to the PNR view every supplier service returns
from pnr_view():

    {"passengers": [{"number", "index", "type", "first_name", "last_name", "dob", "gender", "ref", …}],
     "segments":   [{"number", "ref", "origin", "destination", "date", "carrier", "flight_number", "status"}],
     "ssrs":       [{"code", "text", "passengers": [index, …], "ref"}],
     "issued_tickets": [...], "raw": <supplier response>}
"""

from typing import Any, Dict, List

# Special-meal SSR codes (IATA)
MEAL_SSR_CODES = frozenset({
    "AVML", "BBML", "BLML", "CHML", "DBML", "FPML", "GFML", "HFML", "HNML", "JPML", "KSML", "LCML",
    "LFML", "LSML", "MOML", "NLML", "ORML", "PRML", "RVML", "SFML", "SPML", "VGML", "VJML", "VLML", "VOML",
})


def check_passengers(view: Dict[str, Any], numbers: List[int]) -> None:
    count = len(view["passengers"])
    missing = [n for n in numbers if n > count]
    if missing:
        raise ValueError(f"PNR {view['pnr']} has {count} passenger(s); there is no passenger {', '.join(map(str, missing))}")


def check_segments(view: Dict[str, Any], numbers: List[int]) -> None:
    count = len(view["segments"])
    missing = [n for n in numbers if n > count]
    if missing:
        raise ValueError(f"PNR {view['pnr']} has {count} segment(s); there is no segment {', '.join(map(str, missing))}")


def match_ssrs(view: Dict[str, Any], services: List[Any]) -> List[Dict[str, Any]]:
    """
    The PNR's SSR entries for each requested (passenger, code). Raises ValueError naming any request
    with no matching SSR, so nothing is removed unless everything asked for exists.
    """
    by_number = {p["number"]: p for p in view["passengers"]}
    single = len(view["passengers"]) == 1
    matched: List[Dict[str, Any]] = []
    missing = []
    for s in services:
        index = by_number[s.passenger].get("index")
        hits = [x for x in view["ssrs"] if x["code"] == s.code
                and (index in x["passengers"] or (single and not x["passengers"]))]
        if not hits:
            missing.append(f"{s.code} for passenger {s.passenger}")
        matched.extend(h for h in hits if h not in matched)
    if missing:
        raise ValueError(f"PNR {view['pnr']} has no {', '.join(missing)} — nothing was removed")
    return matched


def check_split(view: Dict[str, Any], moving: List[int]) -> None:
    """Both PNRs must keep at least one passenger, and lap infants stay with an adult on each side."""
    check_passengers(view, moving)
    staying = [p for p in view["passengers"] if p["number"] not in moving]
    going = [p for p in view["passengers"] if p["number"] in moving]
    if not staying:
        raise ValueError("Every passenger was listed — at least one must stay on the original PNR")
    for side, group in (("new", going), ("original", staying)):
        adults = sum(1 for p in group if p["type"] == "ADT")
        infants = sum(1 for p in group if p["type"] == "INF")
        if infants > adults:
            raise ValueError(f"Each lap infant must travel with an adult — the {side} PNR would have "
                             f"{infants} infant(s) and {adults} adult(s)")
        if group and adults == 0 and all(p["type"] in ("CNN", "CHD", "INF") for p in group):
            raise ValueError(f"The {side} PNR would have no adult passenger")
