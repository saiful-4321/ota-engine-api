"""app/helpers/agency/airports.py: finds an airport of the back office's list by its code, city or name, and says where it is."""

from typing import Any, Dict, List

from app.helpers.finance.store import finance_transaction

SHORTEST = 2
MOST = 12


def find(text: str) -> List[Dict[str, Any]]:
    """The exact code first, then codes and cities that start with the text, big airports before small ones."""
    words = text.strip().replace("%", "").replace("_", "")
    if len(words) < SHORTEST:
        return []
    with finance_transaction() as store:
        return store.rows(
            "SELECT a.iata_code AS code, a.name, COALESCE(c.name, a.name) AS city, COALESCE(n.name, '') AS country "
            "FROM airports a LEFT JOIN cities c ON c.id = a.city_id LEFT JOIN countries n ON n.id = a.country_id "
            "WHERE a.iata_code <> '' AND a.status = 'Active' AND a.deleted_at IS NULL "
            "AND (a.iata_code LIKE :start OR c.name LIKE :start OR a.name LIKE :part) "
            "ORDER BY CASE WHEN a.iata_code = :code THEN 0 WHEN c.name LIKE :start THEN 1 WHEN a.name LIKE :start THEN 2 ELSE 3 END, "
            "a.is_international DESC, a.name LIMIT :most",
            start=f"{words}%", part=f"%{words}%", code=words.upper(), most=MOST)


def positions(codes: List[str]) -> List[Dict[str, Any]]:
    """Where these airports are and their time zone, to draw a route. An airport we have no position for is left out."""
    if not codes:
        return []
    names = {f"code_{number}": code for number, code in enumerate(codes)}
    with finance_transaction() as store:
        rows = store.rows(
            "SELECT a.iata_code AS code, COALESCE(c.name, a.name) AS city, a.latitude, a.longitude, a.timezone "
            "FROM airports a LEFT JOIN cities c ON c.id = a.city_id "
            f"WHERE a.iata_code IN ({', '.join(f':{name}' for name in names)}) AND a.deleted_at IS NULL "
            "AND a.latitude IS NOT NULL AND a.longitude IS NOT NULL", **names)
    return [{**row, "latitude": float(row["latitude"]), "longitude": float(row["longitude"])} for row in rows]
