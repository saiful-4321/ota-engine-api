"""A passenger who can't fly as booked is stopped before the airline is asked (no ADM later)."""

import datetime
import unittest

from app.helpers.flight.passenger_rules import age_on, check_passengers
from app.models.flight_schemas import AtBookingPassenger

COUNTRIES = {"DAC": "BD", "CGP": "BD", "ZYL": "BD", "JED": "SA", "DXB": "AE"}


def country_of(airport):
    return COUNTRIES.get(airport)


def segment(origin, destination, day):
    return {"origin": origin, "destination": destination, "departure_datetime": f"{day}T10:00:00"}


def pax(kind, born, passport=None, expiry=None):
    return AtBookingPassenger(first_name="Rafi", last_name="Ahmed", passenger_type=kind, gender="M",
                              date_of_birth=born, document_number=passport, document_expiry=expiry)


DOMESTIC = [segment("DAC", "CGP", "2027-03-01")]
JEDDAH_RETURN = [segment("DAC", "JED", "2027-03-01"), segment("JED", "DAC", "2027-04-15")]


class AgeTest(unittest.TestCase):
    def check(self, passengers, segments=DOMESTIC):
        check_passengers(passengers, segments, country_of)

    def test_age_counts_whole_years(self):
        self.assertEqual(age_on(datetime.date(2015, 3, 2), datetime.date(2027, 3, 1)), 11)
        self.assertEqual(age_on(datetime.date(2015, 3, 1), datetime.date(2027, 3, 1)), 12)

    def test_each_type_in_its_age(self):
        self.check([pax("ADT", "1990-01-01"), pax("CHD", "2018-05-01"), pax("INF", "2026-01-01")])

    def test_an_adult_booked_as_a_child_is_refused(self):
        with self.assertRaisesRegex(ValueError, "Rafi Ahmed is 25 .* as an adult"):
            self.check([pax("ADT", "1990-01-01"), pax("CHD", "2001-06-01")])

    def test_a_child_who_turns_12_before_the_first_flight_is_an_adult(self):
        with self.assertRaisesRegex(ValueError, "is 12 .* as an adult"):
            self.check([pax("ADT", "1990-01-01"), pax("CNN", "2015-03-01")])

    def test_a_child_booked_as_an_adult_is_refused(self):
        with self.assertRaisesRegex(ValueError, "as a child, not an adult"):
            self.check([pax("ADT", "2018-05-01")])

    def test_an_infant_who_turns_2_on_the_return_needs_a_seat(self):
        with self.assertRaisesRegex(ValueError, "can't fly as an infant"):
            self.check([pax("ADT", "1990-01-01", "A1", "2030-01-01"), pax("INF", "2025-04-01", "A2", "2030-01-01")],
                       JEDDAH_RETURN)

    def test_who_turns_2_during_the_trip_flies_as_a_child(self):
        parent = pax("ADT", "1990-01-01", "A1", "2030-01-01")
        self.check([parent, pax("CNN", "2025-04-01", "A2", "2030-01-01")], JEDDAH_RETURN)
        with self.assertRaisesRegex(ValueError, "an infant"):
            self.check([parent, pax("CNN", "2025-06-01", "A2", "2030-01-01")], JEDDAH_RETURN)

    def test_the_same_person_or_passport_is_not_booked_twice(self):
        for twin in (pax("ADT", "1990-01-01"), pax("CHD", "2018-05-01", "a1", "2030-01-01")):
            with self.assertRaisesRegex(ValueError, "twice"):
                self.check([pax("ADT", "1990-01-01", "A1", "2030-01-01"), twin])
        self.check([pax("ADT", "1960-01-01"), pax("ADT", "1990-01-01")])      # a father and son with one name

    def test_a_year_of_two_digits_is_refused(self):
        with self.assertRaisesRegex(ValueError, "4 digits"):
            pax("ADT", "0090-01-01")


class PassportTest(unittest.TestCase):
    def check(self, passenger, segments=JEDDAH_RETURN):
        check_passengers([passenger], segments, country_of)

    def test_a_domestic_trip_needs_no_passport(self):
        self.check(pax("ADT", "1990-01-01"), DOMESTIC)

    def test_a_trip_abroad_needs_a_passport(self):
        with self.assertRaisesRegex(ValueError, "needs a passport number"):
            self.check(pax("ADT", "1990-01-01"))

    def test_a_passport_must_be_valid_6_months_after_the_first_flight(self):
        self.check(pax("ADT", "1990-01-01", "A1234567", "2027-09-01"))
        with self.assertRaisesRegex(ValueError, "valid until 2027-09-01"):
            self.check(pax("ADT", "1990-01-01", "A1234567", "2027-08-31"))

    def test_an_airport_of_unknown_country_counts_as_abroad(self):
        with self.assertRaisesRegex(ValueError, "needs a passport number"):
            self.check(pax("ADT", "1990-01-01"), [segment("DAC", "XXX", "2027-03-01")])


if __name__ == "__main__":
    unittest.main()
