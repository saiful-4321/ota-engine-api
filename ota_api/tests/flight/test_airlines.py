"""Airline names come from the back office's list, and a search never fails for a name."""
import unittest
from unittest import mock

from app.utils.flight import airlines
from app.utils.flight.airlines import AirlineNames, airline_logo


class AirlineNamesTest(unittest.TestCase):
    def test_our_list_comes_before_the_file(self):
        names = AirlineNames(lambda: {"BS": "US-Bangla Airlines", "EK": "Emirates Airline"})
        self.assertEqual(["US-Bangla Airlines", "Emirates Airline", "Qatar Airways", None],
                         [names.name_of(code) for code in ("bs", "EK", "QR", "ZZ")])

    def test_the_list_is_read_once_an_hour(self):
        loader = mock.Mock(return_value={"BS": "US-Bangla Airlines"})
        names = AirlineNames(loader)
        with mock.patch.object(airlines.time, "monotonic", side_effect=[0, 10, 4000, 4000]):
            for _ in range(3):
                names.name_of("BS")
        self.assertEqual(2, loader.call_count)

    def test_without_the_database_the_file_is_used(self):
        with mock.patch("app.helpers.common.write_log"):
            names = AirlineNames(mock.Mock(side_effect=RuntimeError("no database")))
            self.assertEqual("Biman Bangladesh Airlines", names.name_of("BG"))

    def test_an_unknown_airline_shows_its_code(self):
        with mock.patch.object(airlines, "airline_names", AirlineNames(lambda: {})):
            self.assertEqual(["ZZ", ""], [airlines.airline_name("ZZ"), airlines.airline_name(None)])
        self.assertEqual("", airline_logo(None))


if __name__ == "__main__":
    unittest.main()
