"""What an agent reads when the airline says no."""

import unittest

from app.helpers.flight.user_errors import describe
from app.utils.flight.errors import SupplierError


class UserErrorsTest(unittest.TestCase):
    def told(self, words, operation):
        return describe(SupplierError(f"Travelport API Error 200 | {words} | {{}}"), operation)

    def test_a_sold_out_fare_is_called_sold_out(self):
        told = self.told("[VALIDATION #4104] *0 AVAIL/WL CLOSED*", "book")
        self.assertEqual((told["error_code"], told["outcome"]), ("FARE_SOLD_OUT", "failed"))
        self.assertIn("sold out. No booking was made and nothing was charged.", told["user_message"])

    def test_no_flights_is_not_a_fault_of_the_airline_system(self):
        told = self.told("[VALIDATION #9000] NO OFFERS FOUND FOR THE CHANNEL", "search")
        self.assertEqual(told["error_code"], "NO_FLIGHTS")
        self.assertNotIn("rejected", told["user_message"])

    def test_other_words_under_the_same_code_stay_a_supplier_error(self):
        self.assertEqual(self.told("[VALIDATION #9000] SOMETHING ELSE", "search")["error_code"], "SUPPLIER_ERROR")
