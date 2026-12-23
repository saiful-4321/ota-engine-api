"""Reading the tickets of a Travelport PNR: "not ticketed yet" is an answer, a failed read is an error."""

import unittest
from unittest import mock

from app.services.travelport_service import TravelportFlightService
from app.utils.flight.errors import SupplierError

NOT_TICKETED = ('Travelport API Call Failed | GET https://travelport.test/receipts | Travelport API Error 200 | '
                '[VALIDATION #4132] DOCUMENT TICKET DOES NOT EXIST | {"ReceiptListResponse": {}}')


class TravelportTicketsTest(unittest.TestCase):
    def status(self, **request):
        service = TravelportFlightService.__new__(TravelportFlightService)
        with mock.patch.object(TravelportFlightService, "request", **request):
            return service.ticket_status("AAAAAA")

    def test_a_pnr_that_is_not_ticketed_has_no_tickets(self):
        self.assertEqual(self.status(side_effect=SupplierError(NOT_TICKETED)), {"tickets": [], "coupons_known": False})

    def test_a_failed_read_is_still_an_error(self):
        with self.assertRaises(SupplierError):
            self.status(side_effect=SupplierError("Travelport API Call Failed | GET | timed out"))

    def test_a_ticketed_pnr(self):
        answer = {"ReceiptListResponse": {"Receipt": [{"Document": [{"Number": "1571234567890"}]}]}}
        self.assertEqual([t["ticket_number"] for t in self.status(return_value=answer)["tickets"]], ["1571234567890"])


if __name__ == "__main__":
    unittest.main()
