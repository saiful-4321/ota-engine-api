"""The portal finds any airport of the back office's list, not only a few popular ones."""
from app.helpers.agency import airports
from tests.agency.test_portal import PortalTestCase

TABLES = """
DROP TABLE IF EXISTS countries;
CREATE TABLE countries (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS cities (id INTEGER PRIMARY KEY, name TEXT);
DROP TABLE IF EXISTS airports;
CREATE TABLE airports (id INTEGER PRIMARY KEY, iata_code TEXT, name TEXT, city_id INTEGER, country_id INTEGER,
  is_international INTEGER, status TEXT DEFAULT 'Active', deleted_at TEXT, latitude NUMERIC, longitude NUMERIC, timezone TEXT);
INSERT INTO countries (id, name) VALUES (901, 'Saudi Arabia'), (902, 'United Kingdom'), (903, 'Turkey');
INSERT INTO cities (id, name) VALUES (901, 'Jeddah'), (902, 'London');
INSERT INTO airports (iata_code, name, city_id, country_id, is_international, status) VALUES
  ('JED', 'King Abdulaziz International Airport', 901, 901, 1, 'Active'), ('LCY', 'London City Airport', 902, 902, 0, 'Active'),
  ('LHR', 'London Heathrow Airport', 902, 902, 1, 'Active'), ('IST', 'Istanbul Airport', NULL, 903, 1, 'Active'),
  ('LON', 'Old London Airport', 902, 902, 1, 'Inactive'), ('', 'London Farm', 902, 902, 0, 'Active');
UPDATE airports SET latitude = 21.6796, longitude = 39.1565, timezone = 'Asia/Riyadh' WHERE iata_code = 'JED';
UPDATE airports SET latitude = 41.2608, longitude = 28.7418 WHERE iata_code = 'IST';
"""


class AirportsTest(PortalTestCase):
    def setUp(self):
        super().setUp()
        raw = self.engine.raw_connection()
        raw.executescript(TABLES)
        raw.close()

    def codes(self, text):
        return [airport["code"] for airport in airports.find(text)]

    def test_by_city_code_and_name(self):
        self.assertEqual([{"code": "JED", "name": "King Abdulaziz International Airport", "city": "Jeddah", "country": "Saudi Arabia"}],
                         airports.find("jedd"))
        self.assertEqual(["JED"], self.codes("jed"))
        self.assertEqual(["JED"], self.codes("Abdulaziz"))

    def test_big_airports_first_and_closed_ones_never(self):
        self.assertEqual(["LHR", "LCY"], self.codes("London"))

    def test_an_airport_without_a_city_shows_its_name(self):
        self.assertEqual("Istanbul Airport", airports.find("IST")[0]["city"])

    def test_a_text_that_is_too_short_or_a_wildcard_finds_nothing(self):
        self.assertEqual([], self.codes("j") + self.codes("%%"))

    def test_positions_only_of_airports_that_have_one(self):
        found = {airport["code"]: airport for airport in airports.positions(["IST", "JED", "LHR", "XXX"])}
        self.assertEqual({"IST", "JED"}, set(found))
        self.assertEqual({"code": "JED", "city": "Jeddah", "latitude": 21.6796, "longitude": 39.1565, "timezone": "Asia/Riyadh"}, found["JED"])
        self.assertIsNone(found["IST"]["timezone"])
        self.assertEqual([], airports.positions([]))
