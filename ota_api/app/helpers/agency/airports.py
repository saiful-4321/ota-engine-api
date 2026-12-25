"""app/helpers/agency/airports.py: finds an airport of the back office's list by its code, city or name."""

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
