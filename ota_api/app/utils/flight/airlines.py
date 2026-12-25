"""An airline's name and logo from its two-letter code. Names are kept in the back office's airline list."""
import json
import os
import threading
import time
from typing import Callable, Dict, Optional

NAMES_KEPT_SECONDS = 3600
LOGO_URL = "https://www.gstatic.com/flights/airline_logos/70px/{code}.png"
NAMES_FILE = os.path.join(os.path.dirname(__file__), "..", "..", "data", "airlines.json")


def _load_names() -> Dict[str, str]:
    from sqlalchemy import text
    from databases.database import OtaDbSession

    db = OtaDbSession()
    try:
        rows = db.execute(text("SELECT iata_code, name FROM airlines "
                               "WHERE iata_code IS NOT NULL AND status = 'Active' AND deleted_at IS NULL"))
        return {code.upper(): name for code, name in rows}
    finally:
        db.close()


def _names_in_file() -> Dict[str, str]:
    with open(NAMES_FILE, encoding="utf-8") as file:
        return json.load(file)


class AirlineNames:
    """Read again every hour, so a name corrected in the admin panel shows here too."""

    def __init__(self, loader: Callable[[], Dict[str, str]] = _load_names):
        self._loader = loader
        self._names: Dict[str, str] = {}
        self._read_at: Optional[float] = None
        self._lock = threading.Lock()

    def name_of(self, code: str) -> Optional[str]:
        with self._lock:
            if self._read_at is None or time.monotonic() - self._read_at > NAMES_KEPT_SECONDS:
                self._names = self._read()
                self._read_at = time.monotonic()
        return self._names.get(code.upper())

    def _read(self) -> Dict[str, str]:
        try:
            return {**_names_in_file(), **self._loader()}
        except Exception as e:      # a name is never worth losing a search for
            from app.helpers.common import write_log     # here, as common itself loads the flight code
            write_log(f"Airline names could not be read: {e}", "airline-names")
            return self._names or _names_in_file()


airline_names = AirlineNames()


def airline_name(code: Optional[str]) -> str:
    """The name, or the code itself when we don't know the airline."""
    return (airline_names.name_of(code) or code) if code else ""


def airline_logo(code: Optional[str]) -> str:
    return LOGO_URL.format(code=code) if code else ""
