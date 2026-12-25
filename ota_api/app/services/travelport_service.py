import datetime
import re
import uuid
from typing import Optional, Dict, Any, List, Tuple

from app.services.travelport_auth_service import TravelportBaseService, create_http_session
from app.services.travelport_endpoints import TravelportEndpoints
from app.services.supplier_config_service import SupplierConfig
from app.utils.redis_utils import redis_helper
from app.models.flight_schemas import (
    FlightSearchRequest, FlightPricingRequest, FlightBookingRequest,
    TicketingRequest, PNRDetailsRequest, CancelItineraryRequest,
    VoidTicketRequest, ExchangeTicketRequest, ExchangeQuoteRequest,
    RefundQuoteRequest, RefundTicketRequest, SeatMapRequest,
    BaggageAllowanceRequest, QueueRequest, FareRulesRequest
)
from app.helpers.flight.passenger_fares import add_fare
from app.helpers.pricing.flight_fare import passenger_type
from app.utils.flight.errors import SupplierError, OperationNotSupportedError, no_ticket_yet
from app.utils.flight.pnr_changes import MEAL_SSR_CODES, match_ssrs
from app.utils.flight import exchange_residual, exchange_segments
# The Sabre segment parser understands every segment shape the frontend sends back
# (search response, snake_case, PascalCase); reuse it for exchange matching and seat maps.
from app.services.sabre_service import _parse_sabre_segment as _parse_any_segment


def _map_cabin_class(cabin: Optional[str]) -> str:
    if not cabin:
        return "Economy"
    c = str(cabin).strip().upper()
    if c in ("Y", "ECONOMY", "COACH"):
        return "Economy"
    elif c in ("S", "W", "PREMIUM_ECONOMY", "PREMIUMECONOMY"):
        return "PremiumEconomy"
    elif c in ("C", "J", "BUSINESS"):
        return "Business"
    elif c in ("F", "P", "FIRST"):
        return "First"
    return "Economy"


class TravelportFlightService(TravelportBaseService):
    # A Travelport exchange reissues every traveller on the reservation, never one ticket alone
    EXCHANGES_ALL_TRAVELLERS = True
    # The document (ticket) list can lag behind a commit: "no new ticket" alone never proves that an
    # exchange did not happen (outcomes resolver asks for a positive signal before releasing money)
    TICKET_LIST_LAGS = True

    def __init__(self, config: Optional[SupplierConfig] = None):
        super().__init__(config=config)

    def search_flights(self, search_params: FlightSearchRequest) -> dict:
        passengers = []
        if search_params.adults > 0:
            passengers.append({
                "@type": "PassengerCriteria",
                "passengerTypeCode": "ADT",
                "number": search_params.adults
            })
        if search_params.children > 0:
            passengers.append({
                "@type": "PassengerCriteria",
                "passengerTypeCode": "CHD",
                "number": search_params.children
            })
        if search_params.infants > 0:
            passengers.append({
                "@type": "PassengerCriteria",
                "passengerTypeCode": "INF",
                "number": search_params.infants
            })
        if not passengers:
            passengers.append({
                "@type": "PassengerCriteria",
                "passengerTypeCode": "ADT",
                "number": 1
            })

        journey_list = []
        trip_type = (search_params.trip_type or "one_way").lower()

        if trip_type == "multi_city" and search_params.segments:
            for seg in search_params.segments:
                journey_list.append({
                    "@type": "SearchCriteriaFlight",
                    "departureDate": seg.departure_date,
                    "From": {"value": seg.origin.upper()},
                    "To": {"value": seg.destination.upper()}
                })
        else:
            journey_list.append({
                "@type": "SearchCriteriaFlight",
                "departureDate": search_params.departure_date,
                "From": {"value": search_params.origin.upper()},
                "To": {"value": search_params.destination.upper()}
            })
            if trip_type == "round_trip" and search_params.return_date:
                journey_list.append({
                    "@type": "SearchCriteriaFlight",
                    "departureDate": search_params.return_date,
                    "From": {"value": search_params.destination.upper()},
                    "To": {"value": search_params.origin.upper()}
                })

        modifiers: Dict[str, Any] = {
            "@type": "SearchModifiersAir"
        }

        # Cabin preference ("ALL" = every cabin in one request, so "Any class" is not economy-only)
        if str(search_params.cabin_class or "").upper() == "ALL":
            cabins = ["Economy", "PremiumEconomy", "Business", "First"]
        else:
            cabins = [_map_cabin_class(search_params.cabin_class)]
        modifiers["CabinPreference"] = [
            {
                "@type": "CabinPreference",
                "preferenceType": "Preferred",
                "cabins": cabins
            }
        ]

        # Stops filter
        if search_params.direct_flights_only:
            modifiers["MaxNumberOfStops"] = 0
        elif search_params.max_stops is not None:
            modifiers["MaxNumberOfStops"] = int(search_params.max_stops)

        # Carrier preference
        if search_params.included_airlines:
            modifiers["CarrierPreference"] = {
                "type": "Permitted",
                "carriers": [a.upper() for a in search_params.included_airlines if a]
            }
        elif search_params.excluded_airlines:
            modifiers["CarrierPreference"] = {
                "type": "Prohibited",
                "carriers": [a.upper() for a in search_params.excluded_airlines if a]
            }

        # Account / Corporate code
        corp_code = search_params.corporate_code or search_params.account_code
        if corp_code:
            modifiers["AccountCode"] = [{"value": corp_code}]

        air_request: Dict[str, Any] = {
            "@type": "CatalogProductOfferingsRequestAir",
            "offersPerPage": 20,
            "PassengerCriteria": passengers,
            "SearchCriteriaFlight": journey_list,
            "SearchModifiersAir": modifiers
        }

        payload = {
            "CatalogProductOfferingsQueryRequest": {
                "CatalogProductOfferingsRequest": air_request
            }
        }

        try:
            import uuid
            trace_id = str(uuid.uuid4())
            res = self.request("POST", TravelportEndpoints.CATALOG_SEARCH, json=payload, custom_headers={"TraceId": trace_id})
            if isinstance(res, dict):
                res["_trace_id"] = trace_id
            return res
        except Exception as e:
            raise SupplierError(f"Flight search failed. {str(e)}")


    def price_flight(self, pricing_params: FlightPricingRequest) -> dict:
        offer_id = pricing_params.offer_id
        if not offer_id and pricing_params.flight_segments:
            seg = pricing_params.flight_segments[0]
            offer_id = seg.get("offer_id") or seg.get("offerId") or seg.get("id")

        offer = _split_offer_id(offer_id)
        custom_headers = {"TraceId": offer["trace_id"]} if offer["trace_id"] else {}
        cpo_id = offer["catalog_id"]
        prod_ref = offer["product_ids"] or "p0"
        val_carrier = offer["validating_carrier"]
        offer_id = offer["offering_ids"]

        if not val_carrier and pricing_params.flight_segments:
            for s in pricing_params.flight_segments:
                c = (
                    s.get("validatingCarrier")
                    or s.get("carrier")
                    or s.get("airlineCode")
                    or (s.get("airline", {}) if isinstance(s.get("airline"), dict) else {}).get("code")
                )
                if c:
                    val_carrier = str(c).strip().upper()
                    break

        raw_offer_ids = [o.strip() for o in (offer_id or "o0").split(",") if o.strip()]
        raw_prod_refs = [p.strip() for p in (prod_ref or "p0").split(",") if p.strip()]

        selections = []
        for i, oid in enumerate(raw_offer_ids):
            pref = raw_prod_refs[i] if i < len(raw_prod_refs) else (raw_prod_refs[0] if raw_prod_refs else "p0")
            selections.append({
                "CatalogProductOfferingIdentifier": {
                    "Identifier": {
                        "value": oid
                    }
                },
                "ProductIdentifier": [
                    {
                        "Identifier": {
                            "value": pref
                        }
                    }
                ]
            })

        build_request: Dict[str, Any] = {
            "@type": "BuildFromCatalogProductOfferingsRequestAir",
            "CatalogProductOfferingSelection": selections
        }
        if cpo_id:
            build_request["CatalogProductOfferingsIdentifier"] = {
                "Identifier": {
                    "value": cpo_id
                }
            }
        if val_carrier:
            build_request["PricingModifiersAir"] = {
                "@type": "PricingModifiersAir",
                "FareSelection": {
                    "@type": "FareSelectionDetail",
                    "validatingCarrier": val_carrier.upper()
                }
            }

        payload = {
            "OfferQueryBuildFromCatalogProductOfferings": {
                "BuildFromCatalogProductOfferingsRequest": build_request
            }
        }

        try:
            return self.request("POST", TravelportEndpoints.CATALOG_PRICE, json=payload, custom_headers=custom_headers)
        except Exception as e:
            raise SupplierError(f"Flight pricing revalidation failed. {str(e)}")


    def _purge_stale_workbench(self, wb_res: dict) -> None:
        """
        If a WORKBENCH_CREATE response contains a 4350 / 'COMMIT OR IGNORE' error,
        attempt to clear the stale workbench so the next create call can succeed.
        The existing workbench ID may be embedded in the error SourceRef field;
        if not found, we attempt a session-level ignore without an ID.
        """
        errors = (
            wb_res.get("ReservationResponse", {})
                  .get("Result", {})
                  .get("Error", [])
        )
        is_4350 = any(
            isinstance(e, dict) and e.get("SourceCode") == "4350"
            for e in errors
        )
        if not is_4350:
            return

        # Try to extract a stale workbench ID from the error SourceRef
        stale_id = None
        for e in errors:
            if isinstance(e, dict):
                stale_id = e.get("SourceRef") or e.get("sourceRef") or None
                if stale_id:
                    break

        try:
            if stale_id:
                self.request("DELETE", TravelportEndpoints.WORKBENCH_IGNORE.format(id=stale_id))
            else:
                # No ID available — attempt session-level purge (no-ID DELETE)
                self.request("DELETE", TravelportEndpoints.WORKBENCH_CREATE)
        except Exception:
            pass  # Best-effort; ignore cleanup errors

    def create_pnr(self, booking_params: FlightBookingRequest) -> dict:
        offer_id = booking_params.offer_id
        if not offer_id and booking_params.flight_segments:
            seg = booking_params.flight_segments[0]
            offer_id = seg.get("offer_id") or seg.get("offerId") or seg.get("id")

        custom_headers = {}
        cpo_id = None
        prod_ref = "p0"
        val_carrier = getattr(booking_params, "validating_carrier", None)

        if offer_id and "@@" in offer_id:
            parts = offer_id.split("@@")
            raw_offer_id = parts[0]  # clean ID e.g. "o4"
            booking_params.offer_id = raw_offer_id
            
            trace_id = parts[1] if len(parts) > 1 else None
            if trace_id:
                custom_headers["TraceId"] = trace_id
            
            if len(parts) > 2 and parts[2]:
                cpo_id = parts[2]
            if len(parts) > 3 and parts[3]:
                prod_ref = parts[3]
            if len(parts) > 4 and parts[4] and not val_carrier:
                val_carrier = parts[4]
            offer_id = raw_offer_id

        # Fallback validating carrier if not provided
        if not val_carrier and booking_params.flight_segments:
            for s in booking_params.flight_segments:
                c = (
                    s.get("validatingCarrier")
                    or s.get("carrier")
                    or s.get("airlineCode")
                    or (s.get("airline", {}) if isinstance(s.get("airline"), dict) else {}).get("code")
                )
                if c:
                    val_carrier = str(c).strip().upper()
                    break

        # Workbench orchestrated flow
        # 1. Create Workbench — with stale-workbench recovery
        workbench_payload = {
            "ReservationID": {}
        }
        with no_ticket_yet():       # until the commit, nothing is booked
            wb_res = self.request("POST", TravelportEndpoints.WORKBENCH_CREATE, json=workbench_payload, custom_headers=custom_headers)

        # If the create itself returned a 4350, purge the stale workbench and retry once
        create_errors = (
            wb_res.get("ReservationResponse", {})
                  .get("Result", {})
                  .get("Error", [])
        )
        if any(isinstance(e, dict) and e.get("SourceCode") == "4350" for e in create_errors):
            self._purge_stale_workbench(wb_res)
            with no_ticket_yet():
                wb_res = self.request("POST", TravelportEndpoints.WORKBENCH_CREATE, json=workbench_payload, custom_headers=custom_headers)
            
        # Capture the real session identifier generated by the Workbench Creation!
        session_id = wb_res.get("_headers", {}).get("TravelportPlusSessionIdentifier")
        if session_id:
            custom_headers["TravelportPlusSessionIdentifier"] = session_id
        elif wb_res.get("_headers", {}).get("travelportplussessionidentifier"):
            custom_headers["TravelportPlusSessionIdentifier"] = wb_res.get("_headers", {}).get("travelportplussessionidentifier")

        wb_id = wb_res.get("ReservationResponse", {}).get("Reservation", {}).get("Identifier", {}).get("value")

        if not wb_id:
            gds_msgs = "; ".join(
                e.get("Message", "") for e in create_errors if isinstance(e, dict)
            )
            raise SupplierError(
                "Failed to create Travelport Workbench"
                + (f": {gds_msgs}" if gds_msgs else "")
            )

        settings = self.config.settings or {}
        lead = booking_params.passengers[0]
        lead_phone = lead.phone or str(settings.get("agency_phone") or "")
        lead_email = lead.email or settings.get("agency_email")

        def _build_traveler_nodes():
            nodes = []
            for idx, pax in enumerate(booking_params.passengers):
                gender = "Male"
                if pax.gender:
                    g_val = str(pax.gender).strip().upper()
                    if g_val in ("M", "MALE"):
                        gender = "Male"
                    elif g_val in ("F", "FEMALE"):
                        gender = "Female"
                    elif g_val in ("U", "UNSPECIFIED"):
                        gender = "Unspecified"
                dob = pax.date_of_birth
                t_node = {
                    "@type": "Traveler",
                    "id": f"trav_{idx+1}",
                    "passengerTypeCode": {"CNN": "CHD"}.get(pax.passenger_type, pax.passenger_type or "ADT"),
                    "gender": gender,
                    "birthDate": dob,
                    "PersonName": {
                        "@type": "PersonNameDetail",
                        "Given": pax.first_name,
                        "Surname": pax.last_name
                    }
                }
                # Contact: passenger → lead passenger → agency (settings). Never invent contact data:
                # airlines use it for schedule-change notifications.
                raw_phone = pax.phone or lead_phone
                digits_phone = "".join(c for c in raw_phone if c.isdigit() or c == "+")
                if digits_phone:
                    c_code, num = "880", digits_phone
                    if digits_phone.startswith("+880"):
                        num = digits_phone[4:]
                    elif digits_phone.startswith("880"):
                        num = digits_phone[3:]
                    elif digits_phone.startswith("+"):
                        c_code, num = digits_phone[1:4], digits_phone[4:]
                    # Drop the national trunk prefix: 880 + 01600000001 must be sent as 880 1600000001
                    num = num.lstrip("0") or num
                    t_node["Telephone"] = [{
                        "@type": "Telephone",
                        "countryAccessCode": c_code,
                        "phoneNumber": num,
                        "id": f"phone_{idx+1}",
                        "cityCode": self.config.station_code,
                        "role": "Home"
                    }]

                email_val = pax.email or lead_email
                if email_val:
                    t_node["Email"] = [{"value": email_val}]

                if pax.document_number:
                    t_node["TravelDocument"] = [{
                        "@type": "TravelDocumentDetail",
                        "docNumber": pax.document_number,
                        "docType": "Passport",
                        "expireDate": pax.document_expiry,
                        "issueCountry": (pax.document_issue_country or pax.nationality or self.config.country_code).upper(),
                        "birthDate": dob,
                        "Gender": gender,
                        "PersonName": {
                            "@type": "PersonName",
                            "Given": pax.first_name,
                            "Surname": pax.last_name
                        }
                    }]
                nodes.append(t_node)
            return nodes

        agency_payload = {
            "TravelAgencyQueryTravelAgencyWrapper": {
                "TravelAgencyQueryTravelAgency": {
                    "Telephone": [
                        {
                            "countryAccessCode": str(settings.get("agency_phone_country_code") or "880"),
                            "areaCityCode": str(settings.get("agency_phone_area_code") or "2"),
                            "phoneNumber": str(settings.get("agency_phone_number") or "9887766")
                        }
                    ]
                }
            }
        }

        raw_offer_ids = [o.strip() for o in (offer_id or "o0").split(",") if o.strip()]
        raw_prod_refs = [p.strip() for p in (prod_ref or "p0").split(",") if p.strip()]

        selections = []
        for i, oid in enumerate(raw_offer_ids):
            pref = raw_prod_refs[i] if i < len(raw_prod_refs) else (raw_prod_refs[0] if raw_prod_refs else "p0")
            selections.append({
                "CatalogProductOfferingIdentifier": {
                    "Identifier": {
                        "value": oid
                    }
                },
                "ProductIdentifier": [
                    {
                        "Identifier": {
                            "value": pref
                        }
                    }
                ]
            })

        build_req: Dict[str, Any] = {
            "@type": "BuildFromCatalogProductOfferingsRequestAir",
            "CatalogProductOfferingSelection": selections
        }
        if cpo_id:
            build_req["CatalogProductOfferingsIdentifier"] = {
                "Identifier": {
                    "value": cpo_id
                }
            }
        if val_carrier:
            build_req["PricingModifiersAir"] = {
                "@type": "PricingModifiersAir",
                "FareSelection": {
                    "@type": "FareSelectionDetail",
                    "validatingCarrier": val_carrier.upper()
                }
            }

        offer_payload = {
            "OfferQueryBuildFromCatalogProductOfferings": {
                "BuildFromCatalogProductOfferingsRequest": build_req
            }
        }

        try:
            # 2. Add Travelers
            with no_ticket_yet():
                for t_node in _build_traveler_nodes():
                    self.request("POST", TravelportEndpoints.WORKBENCH_TRAVELERS.format(id=wb_id), json=t_node, custom_headers=custom_headers)

                # 3. Add Travel Agency
                self.request("POST", TravelportEndpoints.WORKBENCH_TRAVEL_AGENCY.format(id=wb_id), json=agency_payload, custom_headers=custom_headers)

                # 4. Add Offer (AirOffer)
                self.request("POST", TravelportEndpoints.WORKBENCH_OFFERS.format(id=wb_id), json=offer_payload, custom_headers=custom_headers)

            # 5. Commit Workbench
            commit_payload = {
                "@type": "ReservationQueryCommitReservation"
            }
            try:
                commit_res = self.request("POST", TravelportEndpoints.WORKBENCH_COMMIT.format(id=wb_id), json=commit_payload, custom_headers=custom_headers,
                                          unknown_unless_clear=True)
                return commit_res
            except Exception as commit_err:
                err_str = str(commit_err)
                if "4350" in err_str and "COMMIT OR IGNORE" in err_str:
                    with self._lock:
                        self.session = create_http_session(self.supplier_code)
                        try:
                            redis_helper.delete_key(self.token_cache_key)
                        except Exception:
                            pass
                        self._access_token = None
                        self._token_expiry = 0.0
                        with no_ticket_yet():
                            self._refresh_token()

                    with no_ticket_yet():
                        wb_res2 = self.request("POST", TravelportEndpoints.WORKBENCH_CREATE, json=workbench_payload, custom_headers=custom_headers)
                    wb_id2 = wb_res2.get("ReservationResponse", {}).get("Reservation", {}).get("Identifier", {}).get("value")
                    if not wb_id2:
                        raise SupplierError(f"PNR creation failed (GDS error, retry): {err_str}")

                    session_id2 = wb_res2.get("_headers", {}).get("TravelportPlusSessionIdentifier") or wb_res2.get("_headers", {}).get("travelportplussessionidentifier")
                    if session_id2:
                        custom_headers["TravelportPlusSessionIdentifier"] = session_id2

                    try:
                        with no_ticket_yet():
                            for t_node in _build_traveler_nodes():
                                self.request("POST", TravelportEndpoints.WORKBENCH_TRAVELERS.format(id=wb_id2), json=t_node, custom_headers=custom_headers)

                            self.request("POST", TravelportEndpoints.WORKBENCH_TRAVEL_AGENCY.format(id=wb_id2), json=agency_payload, custom_headers=custom_headers)

                            self.request("POST", TravelportEndpoints.WORKBENCH_OFFERS.format(id=wb_id2), json=offer_payload, custom_headers=custom_headers)

                        retry_res = self.request("POST", TravelportEndpoints.WORKBENCH_COMMIT.format(id=wb_id2), json=commit_payload, custom_headers=custom_headers,
                                                 unknown_unless_clear=True)
                        return retry_res
                    except Exception as retry_err:
                        raise SupplierError(str(retry_err), outcome_unknown=getattr(retry_err, "outcome_unknown", None))

                raise commit_err

        except Exception as e:
            raise SupplierError(f"PNR creation failed. {str(e)}", outcome_unknown=getattr(e, "outcome_unknown", None))


    def extract_booked_price(self, response: dict) -> dict:
        """Fare on the committed reservation's air offers."""
        reservation = (response or {}).get("ReservationResponse", {}).get("Reservation", {}) or {}
        total = base = tax = 0.0
        currency = None
        for offer in _as_list(reservation.get("Offer")):
            price = (offer or {}).get("Price") or {}
            total += _amount(price) or 0.0
            base += float(price.get("Base") or 0)
            tax += float(price.get("TotalTaxes") or 0)
            currency = currency or _currency(price)
        return {"total_fare": round(total, 2), "base_fare": round(base, 2), "tax_amount": round(tax, 2), "currency": currency}

    # ── Post-commit workbench helpers ────────────────────────────────────────

    def _open_post_commit_workbench(self, locator: str) -> Tuple[str, Dict[str, str], Dict[str, Any]]:
        """Opens a workbench on an existing reservation. Returns (workbench_id, session headers, reservation)."""
        res = self.request("POST", TravelportEndpoints.WORKBENCH_FROM_LOCATOR, params={"Locator": locator})
        headers: Dict[str, str] = {}
        sid = _header(res, "TravelportPlusSessionIdentifier")
        if sid:
            headers["TravelportPlusSessionIdentifier"] = sid

        reservation = res.get("ReservationResponse", {}).get("Reservation", {}) or {}
        wb_id = reservation.get("Identifier", {}).get("value")
        if not wb_id:
            raise SupplierError(f"Could not open a Travelport workbench for {locator}")

        if not reservation.get("Offer"):
            retrieved = self.request("GET", TravelportEndpoints.RESERVATION_GET.format(id=locator))
            reservation = {**retrieved.get("ReservationResponse", {}).get("Reservation", {}), "Identifier": {"value": wb_id}}
        return wb_id, headers, reservation

    def _discard_workbench(self, wb_id: Optional[str], headers: Optional[Dict[str, str]] = None) -> None:
        if not wb_id:
            return
        try:
            self.request("DELETE", TravelportEndpoints.WORKBENCH_IGNORE.format(id=wb_id), custom_headers=headers)
        except Exception:
            pass  # best effort — Travelport also expires idle workbenches

    def release_quote(self, quote: Optional[Dict[str, Any]]) -> None:
        ctx = (quote or {}).get("context") or {}
        self._discard_workbench(ctx.get("workbench_id"), ctx.get("headers"))

    @no_ticket_yet()
    def _add_cash_payment(self, wb_id: str, headers: Dict[str, str], offers: List[Dict[str, Any]],
                          amount: float, currency: str, existing: Optional[Dict[str, Any]] = None) -> None:
        """
        Adds a cash FOP to the workbench and applies it to the given offers (Add FOP + Add Payment).

        `existing` = the reservation's FormOfPayment / Payment lists. A failed commit (e.g. #4228 ticketing
        not authorised) leaves the cash FOP and the payment on the reservation, so a retry must reuse them:
        re-posting them is rejected (#4354 DUPLICATE ID REFERENCE) and a second payment would double-pay.
        New ids are unique, because a ticketed reservation already holds "formOfPayment_1" (reissue add-collect).
        """
        existing = existing or {}
        suffix = uuid.uuid4().hex[:8]

        fop_ref = next((f.get("id") or f.get("FormOfPaymentRef") for f in _as_list(existing.get("FormOfPayment"))
                        if isinstance(f, dict) and "cash" in str(f.get("@type", "")).lower()
                        and (f.get("id") or f.get("FormOfPaymentRef"))), None)
        if not fop_ref:
            fop_ref = f"formOfPayment_{suffix}"
            self.request(
                "POST", TravelportEndpoints.WORKBENCH_FOP.format(id=wb_id),
                json={"FormOfPaymentCash": {"id": fop_ref, "FormOfPaymentRef": fop_ref}},
                custom_headers=headers,
            )

        earlier = []
        for p in _as_list(existing.get("Payment")):
            amt = (p or {}).get("Amount") or {} if isinstance(p, dict) else {}
            try:
                earlier.append((str(amt.get("code") or "").upper(), round(float(amt.get("value")), 2)))
            except (TypeError, ValueError):
                continue
        if earlier:
            if (str(currency or "").upper(), round(float(amount), 2)) in earlier:
                return  # the same payment is already on the reservation from an earlier attempt
            paid = ", ".join(f"{c} {v:,.2f}" for c, v in earlier)
            raise SupplierError(
                f"This reservation already holds a payment of {paid} from an earlier issue attempt, which differs "
                f"from the current fare {currency} {float(amount):,.2f}. Nothing was issued or charged. Remove the "
                f"earlier payment in Travelport (or ask support) before issuing again."
            )

        payment = {
            "Payment": {
                "id": f"payment_{suffix}",
                "Amount": {"code": currency, "minorUnit": 2, "currencySource": "Charged", "value": f"{amount:.2f}"},
                "FormOfPaymentIdentifier": {"id": fop_ref, "FormOfPaymentRef": fop_ref},
                "OfferIdentifier": [
                    {
                        "id": o.get("id") or f"offer_{i+1}",
                        "offerRef": o.get("id") or f"offer_{i+1}",
                        "Identifier": {"authority": "Travelport", "value": (o.get("Identifier") or {}).get("value")},
                    }
                    for i, o in enumerate(offers)
                ],
            }
        }
        self.request("POST", TravelportEndpoints.WORKBENCH_PAYMENT.format(id=wb_id), json=payment, custom_headers=headers)

    def _list_tickets(self, locator: str) -> List[Dict[str, Any]]:
        """
        Documents on the reservation. A failed read raises, and so does a PNR without any ticket: around a
        commit that is not a normal answer. Elsewhere use _tickets_if_any.
        """
        res = self.request("GET", TravelportEndpoints.RESERVATION_RECEIPTS.format(locator=locator))
        tickets = []
        for doc in _find_all(res, "Document"):
            for d in _as_list(doc):
                if not isinstance(d, dict):
                    continue
                num = d.get("Number") or d.get("number") or (d.get("DocumentNumber") or {}).get("value")
                if num and all(t["TicketNumber"] != str(num) for t in tickets):
                    tickets.append({"TicketNumber": str(num), "PassengerName": d.get("name") or "",
                                    "inactive": _is_inactive_document(d)})
        return tickets

    def _tickets_if_any(self, pnr: str) -> List[Dict[str, Any]]:
        """[] only when Travelport says there are none. "Couldn't read" raises: money and cancellations depend on it."""
        try:
            return self._list_tickets(pnr)
        except SupplierError as exc:
            if _says_no_tickets(exc):
                return []
            raise

    @no_ticket_yet()
    def issued_tickets(self, pnr: str) -> List[str]:
        """
        Numbers of the e-tickets Travelport lists on the reservation, minus documents it marks void /
        refunded / exchanged. Callers also drop tickets our own records know are no longer live.
        """
        return [t["TicketNumber"] for t in self._tickets_if_any(pnr) if not t["inactive"]]

    @no_ticket_yet()
    def ticket_holders(self, pnr: str) -> Dict[str, str]:
        """Ticket number → passenger name, for the tickets on the reservation."""
        return {t["TicketNumber"]: t["PassengerName"] for t in self._tickets_if_any(pnr)}

    @no_ticket_yet()
    def ticket_status(self, pnr: str) -> dict:
        """
        Every document Travelport lists on the reservation, live or not. The document list carries no
        coupon statuses, so `coupons_known` is False (callers must not read "no coupons" as "all used").
        """
        return {"tickets": [{"ticket_number": t["TicketNumber"], "live": not t["inactive"], "status": None, "coupons": []}
                            for t in self._tickets_if_any(pnr)],
                "coupons_known": False}

    # ── Ticketing ────────────────────────────────────────────────────────────

    def reprice_pnr(self, pnr: str, passenger_types: list = None, validating_carrier: str = None) -> dict:
        """
        Returns the fare stored on the reservation's air offers. Travelport re-validates the fare
        at commit time (errorWhenOfferPriceChangesInd), so issuance can never silently charge more.
        """
        quote = self.quote_issue(pnr)
        self.release_quote(quote)
        return {
            "success": True,
            "message": "Stored fare retrieved; Travelport re-validates the fare at ticketing.",
            "pricing": {
                "total_fare": quote["amount"], "base_fare": quote["base"], "tax_amount": quote["tax"],
                "currency": quote["currency"], "quote_number": None,
            },
        }

    @no_ticket_yet()
    def quote_issue(self, pnr: str, passenger_types: list = None, validating_carrier: str = None) -> dict:
        """Opens a ticketing workbench and returns the stored fare. Keep the quote for issue_ticket()."""
        wb_id, headers, reservation = self._open_post_commit_workbench(pnr)
        offers = [o for o in _as_list(reservation.get("Offer")) if isinstance(o, dict)]
        if not offers:
            self._discard_workbench(wb_id, headers)
            raise SupplierError(f"Reservation {pnr} has no priced air offer to ticket")

        total = base = tax = 0.0
        currency = None
        for o in offers:
            price = o.get("Price") or {}
            total += _amount(price) or 0.0
            base += float(price.get("Base") or 0)
            tax += float(price.get("TotalTaxes") or 0)
            currency = currency or _currency(price)

        return {
            "amount": round(total, 2), "base": round(base, 2), "tax": round(tax, 2), "currency": currency,
            "context": {"workbench_id": wb_id, "headers": headers, "offers": offers,
                        "passenger_fares": _passenger_fares(offers, currency),
                        # FOP / payment left by an earlier failed issue attempt: reused, never re-posted
                        "existing_payment": {"FormOfPayment": reservation.get("FormOfPayment"),
                                             "Payment": reservation.get("Payment")}},
        }

    def issue_ticket(self, ticketing_params: TicketingRequest, quote: dict) -> dict:
        """
        Issues tickets on a workbench opened by quote_issue(): add cash FOP + payment for the fare,
        then commit with Issuance=Ticket. Travelport rejects the commit if the offer price changed.
        """
        ctx = quote["context"]
        wb_id, headers = ctx["workbench_id"], ctx["headers"]
        try:
            self._add_cash_payment(wb_id, headers, ctx["offers"], quote["amount"], quote["currency"],
                                   existing=ctx.get("existing_payment"))
            commit = self.request(
                "POST", TravelportEndpoints.WORKBENCH_COMMIT.format(id=wb_id),
                params={"Issuance": "Ticket"},
                # @type is required — without it Travelport rejects the body (1586 INVALID INPUT FORMAT)
                json={"@type": "ReservationQueryCommitReservation", "errorWhenOfferPriceChangesInd": True},
                custom_headers=headers, unknown_unless_clear=True,
            )
        except Exception as exc:
            self._discard_workbench(wb_id, headers)
            if "PLATING CARRIER" in str(exc).upper() and not getattr(exc, "outcome_unknown", None):
                carrier = next((v for v in _find_all(ctx["offers"], "ValidatingAirline") if isinstance(v, str)), "?")
                env = "production" if self.config.environment == "production" else "pre-production"
                raise SupplierError(
                    f"Ticketing refused by Galileo: UNAUTHORISED/INVALID PLATING CARRIER CODE for validating "
                    f"carrier {carrier} on PCC {self.config.pcc or '?'} ({env} Travelport). Nothing was issued. "
                    f"This is decided by the Travelport account set-up (plating agreements available to this "
                    f"PCC/credentials in this environment), not by the request — confirm with Travelport. "
                    f"| Details: {exc}"
                ) from exc
            raise

        # The commit went through: tickets may exist even if we can't read them back, so a failed or
        # empty read is an UNKNOWN outcome (holds kept, resolver job asks again) — never a plain failure.
        try:
            tickets = [t for t in self._list_tickets(ticketing_params.pnr) if not t["inactive"]]
        except Exception as exc:
            raise SupplierError(
                f"Travelport commit succeeded for {ticketing_params.pnr} but the tickets could not be read back, "
                f"so the outcome is UNKNOWN — check the reservation before retrying. | Details: {exc}"
            ) from exc
        if not tickets:
            raise SupplierError(
                f"Travelport commit succeeded for {ticketing_params.pnr} but no ticket numbers were returned, "
                f"so the outcome is UNKNOWN — check the reservation before retrying."
            )
        return {"status": "Success", "pnr": ticketing_params.pnr, "TicketDetails": tickets, "raw_response": commit}

    def get_pnr_details(self, details_params: PNRDetailsRequest) -> dict:
        return self.request("GET", TravelportEndpoints.RESERVATION_GET.format(id=details_params.pnr))

    def cancel_itinerary(self, cancel_params: CancelItineraryRequest) -> dict:
        """GDS reservation cancel: POST receipts on the locator (no payload)."""
        res = self.request("POST", TravelportEndpoints.RESERVATION_RECEIPTS.format(locator=cancel_params.pnr))
        return {"status": "success", "pnr": cancel_params.pnr, "raw_response": res}

    def void_ticket(self, void_params: VoidTicketRequest) -> dict:
        payload = {
            "DocumentVoidRequest": {
                "DocumentVoidRequest": {
                    "documentNumber": [void_params.ticket_number]
                }
            }
        }
        return self.request("POST", TravelportEndpoints.VOID_BATCH, json=payload, unknown_unless_clear=True)

    # ── Exchange (GDS) ───────────────────────────────────────────────────────

    @no_ticket_yet()
    def quote_exchange(self, params: ExchangeQuoteRequest, passenger_types: Optional[list] = None,
                       keep_open: bool = False) -> dict:
        """
        Prices an exchange to the requested flights via Exchange Search on a post-commit workbench.
        The workbench is discarded unless keep_open=True (used by exchange_ticket's live re-quote).
        Returns: amount (to collect), currency, breakdown, context.
        """
        wb_id, headers, reservation = self._open_post_commit_workbench(params.pnr)
        try:
            offers = [o for o in _as_list(reservation.get("Offer")) if isinstance(o, dict)]
            if not offers:
                raise SupplierError(f"Reservation {params.pnr} has no air offer to exchange")
            offer = offers[0]
            products = [p for p in _as_list(offer.get("Product")) if isinstance(p, dict) and p.get("id")]
            replaced = getattr(params, "replaced_segments", None)
            if replaced:
                # Segment-wise exchange: only the products (legs) holding a replaced flight are exchanged
                products = _products_for_replaced(products, replaced, params.pnr)
            product_ids = [{"id": p.get("id")} for p in products]
            travelers = [t for t in _as_list(reservation.get("Traveler")) if isinstance(t, dict)]

            payload = {
                "CatalogOfferingsQueryAirChange": {
                    "CatalogOfferingsAirChangeRequest": {
                        "@type": "CatalogOfferingsAirChangeRequestReservation",
                        "BuildFromReservationWorkbench": {
                            "ReservationIdentifier": {"Identifier": {"authority": "Travelport", "value": wb_id}},
                            "OfferIdentifier": {"id": offer.get("id")},
                            "ProductIdentifier": product_ids,
                        },
                        "PassengerCriteria": [
                            {
                                "@type": "PassengerCriteria",
                                "number": 1,
                                "passengerTypeCode": t.get("passengerTypeCode") or "ADT",
                                "TravelerIdentifierRef": {"id": t.get("id")},
                            }
                            for t in travelers
                        ],
                        "SearchCriteriaFlight": _search_criteria_from_segments(params.new_flight_segments),
                    }
                }
            }
            res = self.request("POST", TravelportEndpoints.EXCHANGE_SEARCH, json=payload, custom_headers=headers)
            match = _match_exchange_offering(res, params.new_flight_segments)
            if not match:
                raise SupplierError("The requested flights are not available as an exchange option for this ticket")

            quote = {
                "amount": match["amount_due"],
                "currency": match["currency"],
                "residual": match.get("residual"),
                "breakdown": match["breakdown"],
                "context": {
                    "workbench_id": wb_id,
                    "headers": headers,
                    "catalog_offerings_identifier": match["catalog_offerings_identifier"],
                    "catalog_offering_id": match["catalog_offering_id"],
                },
            }
        except Exception:
            self._discard_workbench(wb_id, headers)
            raise
        if not keep_open:
            self._discard_workbench(wb_id, headers)
            quote["context"] = {k: v for k, v in quote["context"].items() if k not in ("workbench_id", "headers")}
        return quote

    def exchange_ticket(self, params: ExchangeTicketRequest, quote: dict) -> dict:
        """
        Commits an exchange on the workbench left open by quote_exchange(keep_open=True):
        add offer → cash FOP + payment of the add-collect → commit with payLaterInd=false (reissue).
        """
        ctx = quote["context"]
        wb_id, headers = ctx["workbench_id"], ctx["headers"]
        try:
            cid = ctx["catalog_offerings_identifier"]
            offer_res = self.request(
                "POST", TravelportEndpoints.EXCHANGE_ADD_OFFER.format(id=wb_id),
                json={
                    "OfferQueryBuildFromCatalogOfferings": {
                        "BuildFromCatalogOfferingsRequest": {
                            "@type": "BuildFromCatalogOfferingsRequestAir",
                            "CatalogOfferingsIdentifier": {"Identifier": {"value": cid, "authority": "Travelport"}},
                            "CatalogOfferingIdentifier": {
                                "Identifier": {"value": ctx["catalog_offering_id"], "authority": "Travelport"}
                            },
                        }
                    }
                },
                custom_headers=headers,
            )
            new_offers = [o for o in _find_all(offer_res, "Offer") for o in _as_list(o) if isinstance(o, dict)]
            if not new_offers:
                raise SupplierError("Travelport did not return the exchanged offer")
            # Tickets before the commit: the exchange covers every traveller on the reservation, so all of
            # these are replaced, and anything listed afterwards that is not here is a new ticket.
            # A failed read here is a known failure (nothing committed yet): never guess the "before" list.
            before = [t["TicketNumber"] for t in self._list_tickets(params.pnr) if not t["inactive"]]
            self._add_cash_payment(wb_id, headers, new_offers[:1], quote["amount"], quote["currency"])
            commit = self.request(
                "POST", TravelportEndpoints.WORKBENCH_COMMIT.format(id=wb_id),
                params={"payLaterInd": "false"},
                # @type is required — without it Travelport rejects the body (1586 INVALID INPUT FORMAT)
                json={"@type": "ReservationQueryCommitReservation", "errorWhenOfferPriceChangesInd": True},
                custom_headers=headers, unknown_unless_clear=True,
            )
        except Exception:
            self._discard_workbench(wb_id, headers)
            raise

        # Committed: the new tickets exist. If they can't be read back the outcome is UNKNOWN — posting
        # the money against no ticket would charge lines with no ticket_id, so the resolver job finishes it.
        try:
            new_tickets = [t for t in self._list_tickets(params.pnr)
                           if t["TicketNumber"] not in before and not t["inactive"]]
        except Exception as exc:
            raise SupplierError(
                f"Travelport exchange committed for {params.pnr} but the new tickets could not be read back, so "
                f"the outcome is UNKNOWN — check the reservation before retrying. | Details: {exc}"
            ) from exc
        if not new_tickets:
            raise SupplierError(
                f"Travelport exchange committed for {params.pnr} but no new ticket numbers were listed, so the "
                f"outcome is UNKNOWN — check the reservation before retrying."
            )

        return {
            "status": "Success",
            "pnr": params.pnr,
            "original_ticket_number": params.original_ticket_number,
            "exchanged_tickets": before or [params.original_ticket_number],
            "TicketDetails": new_tickets,
            "amount_collected": quote["amount"],
            "currency": quote["currency"],
            "raw_response": commit,
        }

    def flights_on_pnr(self, pnr: str, segments: list) -> Optional[bool]:
        """
        True when every flight in `segments` (new_flight_segments shape) is on the reservation's air offers,
        False when the reservation was read and they are not, None when it can't be read.

        Travelport commits an exchange in one step (itinerary + tickets together), so the reservation's
        itinerary is the signal that does not depend on the document list (which can lag behind a commit):
        new flights on it mean the exchange happened even if its tickets aren't listed yet.
        """
        try:
            res = self.get_pnr_details(PNRDetailsRequest(pnr=pnr))
        except Exception:
            return None
        reservation = (res or {}).get("ReservationResponse", {}).get("Reservation", {}) or {}
        offers = [o for o in _as_list(reservation.get("Offer")) if isinstance(o, dict)]
        if not offers:
            return None
        booked = []
        for offer in offers:
            for product in _as_list(offer.get("Product")):
                for fs in _as_list((product or {}).get("FlightSegment")):
                    flight = (fs.get("Flight") or {}) if isinstance(fs, dict) else {}
                    dep, arr = flight.get("Departure") or {}, flight.get("Arrival") or {}
                    booked.append({"origin": dep.get("location"), "destination": arr.get("location"),
                                   "departure_date": dep.get("date"), "carrier": flight.get("carrier"),
                                   "flight_number": flight.get("number")})
        wanted = []
        for seg in segments or []:
            p = _parse_any_segment(seg)
            wanted.append({"origin": p["origin"], "destination": p["destination"],
                           "departure_date": str(p["departure_datetime"] or "")[:10],
                           "carrier": p["marketing_airline"], "flight_number": p["flight_number_int"] or p["flight_number_str"]})
        if not wanted or not booked:
            return None
        return not exchange_segments.unmatched(wanted, booked)

    # ── Refund (GDS) ─────────────────────────────────────────────────────────

    def quote_refund(self, params: RefundQuoteRequest) -> dict:
        """Prices a refund with Document Refund Quote (read-only)."""
        payload = {
            "@type": "OfferQueryDocumentRefundQuote",
            "DocumentRefundQuote": [
                {
                    "@type": "DocumentRefundQuote",
                    "DocumentNumber": [
                        {"value": t, "documentType": "Ticket", "id": f"doc_{i+1}"}
                        for i, t in enumerate(params.ticket_numbers)
                    ],
                }
            ],
        }
        res = self.request("POST", TravelportEndpoints.DOCUMENT_REFUND_QUOTE, json=payload)

        amount = penalty = 0.0
        currency = None
        for node in _find_all(res, "ModifyPrice"):
            for n in _as_list(node):
                amount += _amount(n) or 0.0
                currency = currency or _currency(n)
        for node in _find_all(res, "SupplierRetainedPrice"):
            for n in _as_list(node):
                penalty += _amount(n) or 0.0

        offer_list_id = next((v for v in _find_all(res, "OfferListIdentifier") if v), None)
        if isinstance(offer_list_id, dict):
            offer_list_id = offer_list_id.get("value")
        if not offer_list_id:
            ident = res.get("OfferListResponse", {}).get("Identifier", {})
            offer_list_id = ident.get("value") if isinstance(ident, dict) else None
        offers = [
            o for node in _find_all(res, "Offer") for o in _as_list(node)
            if isinstance(o, dict) and (o.get("Identifier") or {}).get("value")
        ]

        return {
            "refundable": bool(offer_list_id and offers and currency),
            "amount": round(amount, 2),
            "penalty": round(penalty, 2),
            "currency": currency,
            "tickets": list(params.ticket_numbers),
            "context": {"offer_list_id": offer_list_id, "offers": offers},
            "raw_response": res,
        }

    def refund_ticket(self, params: RefundTicketRequest, quote: dict) -> dict:
        """Commits the refund priced by a fresh quote_refund() (controller runs the price guard first)."""
        ctx = quote["context"]
        selection: Dict[str, Any] = {
            "@type": "BuildFromOfferList",
            "OfferListIdentifier": ctx["offer_list_id"],
            "OfferIdentifier": [
                {
                    "id": o.get("id") or f"offer_{i+1}",
                    "offerRef": o.get("id") or f"offer_{i+1}",
                    "Identifier": {"value": o["Identifier"]["value"], "authority": "Travelport"},
                }
                for i, o in enumerate(ctx["offers"])
            ],
        }
        if params.waiver_code:
            selection["WaiverCode"] = params.waiver_code
        res = self.request(
            "POST", TravelportEndpoints.DOCUMENT_REFUND_COMMIT,
            json={"@type": "ReceiptQueryDocumentRefundFromOfferList", "BuildFromOfferList": [selection]},
            unknown_unless_clear=True,
        )
        status = str(res.get("ReceiptListResponse", {}).get("reservationStatus") or "").lower()
        if status in ("fail", "failed"):
            raise SupplierError(f"Travelport refund failed for {params.pnr} | Details: {res}")
        return {"status": "Success", "pnr": params.pnr, "refund_status": status or "success", "raw_response": res}

    # ── Ancillaries ──────────────────────────────────────────────────────────

    def get_seat_maps(self, seat_params: SeatMapRequest) -> dict:
        """Standalone seat map (GDS content): built from the flight details alone, no search session needed."""
        p = _parse_any_segment(seat_params.flight_segment)
        flight = {
            "@type": "SpecificFlightCriteria",
            "carrier": p["marketing_airline"],
            "flightNumber": p["flight_number_str"],
            "departureDate": p["departure_date"],
            "departureTime": _with_seconds(p["departure_time"]),
            "arrivalDate": p["arrival_date"],
            "arrivalTime": _with_seconds(p["arrival_time"]),
            "from": p["origin"],
            "to": p["destination"],
            "cabin": _map_cabin_class(seat_params.flight_segment.get("cabin") or seat_params.flight_segment.get("cabinClass")),
            "classOfService": p["booking_class"],
            "segmentSequence": 1,
        }
        payload = {
            "CatalogOfferingsQuerySeatAvailability": {
                "SeatAvailabilityOfferings": {
                    "@type": "SeatAvailabilityOfferingsBuildFromProducts",
                    "ProductCriteriaAir": {"@type": "ProductCriteriaAir", "sequence": 1, "SpecificFlightCriteria": [flight]},
                }
            }
        }
        return self.request("POST", TravelportEndpoints.SEAT_AVAILABILITY, json=payload)

    def get_baggage_allowance(self, baggage_params: BaggageAllowanceRequest) -> dict:
        """The reservation carries the allowance (Offer → TermsAndConditionsFull → BaggageAllowance)."""
        return self.get_pnr_details(PNRDetailsRequest(pnr=baggage_params.pnr))

    def place_in_queue(self, queue_params: QueueRequest) -> dict:
        payload = {
            "QueuePlaceRequest": {
                "QueuePlaceRequest": {
                    "recordLocator": queue_params.pnr,
                    "pseudoCityCode": queue_params.pseudo_city_code,
                    "queueNumber": queue_params.queue_number
                }
            }
        }
        return self.request("POST", TravelportEndpoints.QUEUE_PLACE, json=payload)

    # ── Booking changes (PNR kept, no reissue) ───────────────────────────────

    def pnr_view(self, pnr: str) -> dict:
        """The reservation in the supplier-neutral shape the change workflows use (see utils/flight/pnr_changes)."""
        res = self.request("GET", TravelportEndpoints.RESERVATION_GET.format(id=pnr))
        reservation = res.get("ReservationResponse", {}).get("Reservation", {}) or {}
        return _reservation_view(pnr, reservation, res, self.issued_tickets(pnr))

    def _change_on_workbench(self, pnr: str, apply, action: str) -> dict:
        """Opens a workbench on the PNR, applies `apply(wb_id, headers, reservation)`, commits; discards on error."""
        wb_id, headers, reservation = self._open_post_commit_workbench(pnr)
        try:
            detail = apply(wb_id, headers, reservation)
            commit = self.request(
                "POST", TravelportEndpoints.WORKBENCH_COMMIT.format(id=wb_id),
                json={"@type": "ReservationQueryCommitReservation"}, custom_headers=headers,
            )
        except Exception as exc:
            self._discard_workbench(wb_id, headers)
            if isinstance(exc, (ValueError, OperationNotSupportedError, SupplierError)):
                raise
            raise SupplierError(f"{action} failed for {pnr}: {exc}") from exc
        return {"status": "success", "detail": detail, "raw_response": commit}

    def update_passengers(self, pnr: str, changes: list, view: dict, passengers: Dict[int, dict]) -> dict:
        """Re-sends each changed traveller (passport, loyalty, email, phone) on a workbench, then commits."""
        if any(ch.name for ch in changes):
            raise OperationNotSupportedError(
                "Name correction is not available for Travelport bookings through this API. Ask the airline "
                "for a name change, or cancel and rebook."
            )
        targets = {ch.passenger: next(p for p in view["passengers"] if p["number"] == ch.passenger) for ch in changes}

        def apply(wb_id, headers, reservation):
            current = {t.get("id"): t for t in _as_list(reservation.get("Traveler")) if isinstance(t, dict)}
            for ch in changes:
                tid = targets[ch.passenger]["index"]
                traveler = {k: v for k, v in (current.get(tid) or targets[ch.passenger]["ref"]).items() if not k.startswith("_")}
                traveler.setdefault("@type", "Traveler")
                given = (traveler.get("PersonName") or {}).get("Given")
                surname = (traveler.get("PersonName") or {}).get("Surname")
                if ch.document:
                    others = [d for d in _as_list(traveler.get("TravelDocument"))
                              if isinstance(d, dict) and str(d.get("docType") or "").lower() != "passport"]
                    traveler["TravelDocument"] = others + [{
                        "@type": "TravelDocumentDetail",
                        "docNumber": ch.document.number,
                        "docType": "Passport",
                        "expireDate": ch.document.expiry,
                        "issueCountry": ch.document.issue_country,
                        "birthDate": traveler.get("birthDate"),
                        "Gender": traveler.get("gender"),
                        "PersonName": {"@type": "PersonName", "Given": given, "Surname": surname},
                    }]
                if ch.frequent_flyer:
                    programmes = [c for c in _as_list(traveler.get("CustomerLoyalty"))
                                  if isinstance(c, dict) and c.get("ProgramID") != ch.frequent_flyer.airline]
                    traveler["CustomerLoyalty"] = programmes + [{
                        "@type": "CustomerLoyalty", "ProgramID": ch.frequent_flyer.airline,
                        "MembershipID": ch.frequent_flyer.number,
                    }]
                if ch.email:
                    traveler["Email"] = [{"value": ch.email}]
                if ch.phone:
                    traveler["Telephone"] = [_telephone(ch.phone, tid, self.config.station_code)]
                self.request("PUT", TravelportEndpoints.WORKBENCH_TRAVELER.format(id=wb_id, traveler_id=tid),
                             json=traveler, custom_headers=headers)
            return {"travelers": [targets[ch.passenger]["index"] for ch in changes]}

        return self._change_on_workbench(pnr, apply, "Passenger update")

    def add_ssrs(self, pnr: str, services: list, view: dict) -> dict:
        """Adds SSR comments (ReservationCommentSSR) for each passenger / segment, then commits."""
        by_number = {p["number"]: p for p in view["passengers"]}
        comments = []
        for s in services:
            for seg in (s.segments or [None]):
                item = {"@type": "ReservationCommentSSR", "SSRCode": s.code,
                        "PassengerIdentifier": by_number[s.passenger]["index"], "FreeText": s.text or ""}
                if seg:
                    item["SegmentNumber"] = seg
                comments.append(item)

        def apply(wb_id, headers, reservation):
            self.request("POST", TravelportEndpoints.WORKBENCH_REMARKS.format(id=wb_id),
                         json={"ReservationComment": comments}, custom_headers=headers)
            return {"added": len(comments)}

        return self._change_on_workbench(pnr, apply, "Add SSR")

    def remove_ssrs(self, pnr: str, services: list, view: dict) -> dict:
        """Deletes special-meal SSRs. Other SSRs are kept by the airline once sent and return 501."""
        other = sorted({s.code for s in services if s.code not in MEAL_SSR_CODES})
        if other:
            raise OperationNotSupportedError(
                f"Travelport bookings can only drop special-meal requests through this API; {', '.join(other)} "
                f"must be cancelled with the airline (or in Smartpoint)."
            )
        matched = match_ssrs(view, services)
        ids = [m["comment_id"] for m in matched if m.get("comment_id")]
        if len(ids) != len(matched):
            raise SupplierError(f"Travelport did not return an id for every SSR to remove on {pnr}; nothing was removed")

        def apply(wb_id, headers, reservation):
            for cid in ids:
                self.request("DELETE", TravelportEndpoints.WORKBENCH_REMARK.format(id=wb_id, comment_id=cid),
                             custom_headers=headers)
            return {"removed": ids}

        return self._change_on_workbench(pnr, apply, "Remove SSR")

    def cancel_segments(self, pnr: str, segments: list, view: dict) -> dict:
        """Deletes whole air products (a flight, or a connection booked as one product), then commits."""
        chosen = [s for s in view["segments"] if s["number"] in segments]
        products: Dict[tuple, List[int]] = {}
        for s in view["segments"]:
            products.setdefault((s["ref"]["offer_id"], s["ref"]["product_id"]), []).append(s["number"])
        targets = []
        for key in {(s["ref"]["offer_id"], s["ref"]["product_id"]) for s in chosen}:
            members = products[key]
            if not set(members) <= set(segments):
                raise ValueError(
                    f"Segments {', '.join(map(str, members))} are one connection on PNR {pnr} — cancel all of them together"
                )
            targets.append(key)

        def apply(wb_id, headers, reservation):
            for offer_id, product_id in targets:
                self.request("DELETE", TravelportEndpoints.WORKBENCH_OFFER_PRODUCT.format(
                    id=wb_id, offer_id=offer_id, product_id=product_id), custom_headers=headers)
            return {"products_removed": [p for _, p in targets]}

        return self._change_on_workbench(pnr, apply, "Segment cancellation")

    def split_pnr(self, pnr: str, passengers: list, view: dict) -> dict:
        """Divides the reservation: the listed travellers move to a new locator."""
        refs = [{"id": p["index"]} for p in view["passengers"] if p["number"] in passengers]
        res = self.request("POST", TravelportEndpoints.RESERVATION_DIVIDE.format(locator=pnr),
                           json={"@type": "ReservationQueryDivide", "TravelerIdentifierRef": refs})
        locators = [v for v in _find_all(res, "Locator") for v in _as_list(v)]
        values = [(v.get("value") if isinstance(v, dict) else v) for v in locators]
        new_pnr = next((v for v in values if isinstance(v, str) and v and v.upper() != pnr.upper()), None)
        if not new_pnr:
            raise SupplierError(
                f"Travelport accepted the split of {pnr} but returned no new locator — the outcome is UNKNOWN. "
                f"Retrieve {pnr} before retrying. | Details: {res}"
            )
        return {"status": "success", "new_pnr": new_pnr.upper(), "raw_response": res}

    def get_fare_rules(self, rules_params: FareRulesRequest) -> dict:
        """
        Structured change / refund rules — of the booked fare when `pnr` is given, otherwise of the
        search offer. Returns {"structured": ..., "text": ... | None}; `text` (the airline's rule
        text per category) is fetched only when `include_text` is set.
        """
        if rules_params.pnr:
            endpoint, params, headers = (TravelportEndpoints.FARE_RULES_FROM_RESERVATION,
                                         {"reservationIdentifier": rules_params.pnr}, None)
        else:
            endpoint, params, headers = self._fare_rules_offer_query(rules_params.search_offer_id)

        def fetch(rule_type: str) -> dict:
            return self.request("GET", endpoint, params={**params, "fareRuleType": rule_type}, custom_headers=headers)

        return {"structured": fetch("Structured"), "text": fetch("ShortText") if rules_params.include_text else None}

    @staticmethod
    def _fare_rules_offer_query(offer_id: Optional[str]) -> Tuple[str, Dict[str, str], Optional[Dict[str, str]]]:
        offer = _split_offer_id(offer_id)
        if not (offer["offering_ids"] and offer["catalog_id"] and offer["product_ids"]):
            raise ValueError("'offer_id' must be the offer id returned by /search (it carries the catalog and product ids)")
        params = {
            "catalogProductOfferingsIdentifier": offer["catalog_id"],
            # One fare per call: the first offering / product (outbound for round trips).
            "catalogProductOfferingID": offer["offering_ids"].split(",")[0],
            "productIDs": offer["product_ids"].split(",")[0],
        }
        headers = {"TraceId": offer["trace_id"]} if offer["trace_id"] else None
        return TravelportEndpoints.FARE_RULES_FROM_SEARCH, params, headers


# ── Module helpers ────────────────────────────────────────────────────────────

def _telephone(phone: str, ref: Any, city_code: Optional[str]) -> Dict[str, Any]:
    """Telephone node in the shape create_pnr sends (country code split off, national trunk 0 dropped)."""
    digits = "".join(c for c in phone if c.isdigit() or c == "+")
    c_code, num = "880", digits
    if digits.startswith("+880"):
        num = digits[4:]
    elif digits.startswith("880"):
        num = digits[3:]
    elif digits.startswith("+"):
        c_code, num = digits[1:4], digits[4:]
    return {"@type": "Telephone", "countryAccessCode": c_code, "phoneNumber": num.lstrip("0") or num,
            "id": f"phone_{ref}", "cityCode": city_code, "role": "Mobile"}


def _reservation_view(pnr: str, reservation: Dict[str, Any], raw: Dict[str, Any], tickets: List[str]) -> Dict[str, Any]:
    """Supplier-neutral view of a Travelport reservation (field paths as in utils/flight/travelport.py)."""
    passengers = []
    for i, t in enumerate(t for t in _as_list(reservation.get("Traveler")) if isinstance(t, dict)):
        name = t.get("PersonName") or {}
        passengers.append({
            "number": i + 1, "index": t.get("id"), "ref": t,
            "type": {"CHD": "CNN"}.get(str(t.get("passengerTypeCode") or "ADT").upper(), str(t.get("passengerTypeCode") or "ADT").upper()),
            "first_name": name.get("Given"), "last_name": name.get("Surname"),
            "dob": t.get("birthDate"), "gender": str(t.get("gender") or "")[:1].upper() or None,
        })

    segments = []
    for offer in _as_list(reservation.get("Offer")):
        offer_id = (offer.get("Identifier") or {}).get("value") or offer.get("id")
        for product in _as_list(offer.get("Product")):
            for fs in _as_list(product.get("FlightSegment")):
                flight = fs.get("Flight") or {}
                dep, arr = flight.get("Departure") or {}, flight.get("Arrival") or {}
                segments.append({
                    "ref": {"offer_id": offer_id, "product_id": product.get("id"), "segment_id": fs.get("id")},
                    "origin": dep.get("location"), "destination": arr.get("location"),
                    "date": dep.get("date"), "time": dep.get("time"), "carrier": flight.get("carrier"),
                    "arrival_date": arr.get("date"), "arrival_time": arr.get("time"),
                    "duration_minutes": _minutes(flight.get("duration")),
                    "flight_number": str(flight.get("number") or ""), "status": fs.get("status") or flight.get("status"),
                })
    segments.sort(key=lambda s: (str(s["date"]), str(s.get("time"))))
    for i, s in enumerate(segments):
        s["number"] = i + 1

    ssrs = []
    for key in ("ReservationComment", "SpecialServiceRequest", "SSR", "SpecialService"):
        for node in _find_all(reservation, key):
            for c in _as_list(node):
                if not isinstance(c, dict):
                    continue
                code = c.get("SSRCode") or c.get("ssrCode") or c.get("code") or c.get("Code")
                if not code or "SSR" not in str(c.get("@type") or "SSR").upper():
                    continue
                pax = c.get("PassengerIdentifier") or (c.get("TravelerIdentifierRef") or {}).get("id") or c.get("TravelerRef")
                ssrs.append({
                    "code": str(code).upper(), "text": c.get("FreeText") or c.get("text"),
                    "passengers": [p for p in _as_list(pax) if p], "ref": c,
                    "comment_id": c.get("id") or (c.get("Identifier") or {}).get("value"),
                })
    return {"pnr": pnr, "passengers": passengers, "segments": segments, "ssrs": ssrs,
            "issued_tickets": tickets, "signature": None, "raw": raw}


def _minutes(duration: Optional[str]) -> Optional[int]:
    """'PT6H35M' → 395; also 'P1DT2H'."""
    found = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", duration or "")
    days, hours, minutes = (int(n or 0) for n in found.groups()) if found else (0, 0, 0)
    return days * 1440 + hours * 60 + minutes or None


def _split_offer_id(offer_id: Optional[str]) -> Dict[str, Optional[str]]:
    """
    Search packs everything Travelport needs to find an offer again into one `id`:
        "<offering ids, comma separated>@@<trace id>@@<catalog id>@@<product ids>@@<validating carrier>"
    A plain id without '@@' is just the offering id.
    """
    parts = (offer_id or "").split("@@")

    def part(index: int) -> Optional[str]:
        return parts[index] if len(parts) > index and parts[index] else None

    return {"offering_ids": part(0), "trace_id": part(1), "catalog_id": part(2),
            "product_ids": part(3), "validating_carrier": part(4)}


def _with_seconds(time_value: Optional[str]) -> Optional[str]:
    """'17:10' → '17:10:00' (Travelport wants full times)."""
    return f"{time_value}:00" if time_value and len(time_value) == 5 else time_value


def _as_list(val: Any) -> list:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def _find_all(obj: Any, key: str) -> list:
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                found.append(v)
            found.extend(_find_all(v, key))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_find_all(item, key))
    return found


def _says_no_tickets(error: Exception) -> bool:
    """Travelport answers "[VALIDATION #4132] DOCUMENT TICKET DOES NOT EXIST" for a PNR that is not ticketed yet."""
    return "DOCUMENT TICKET DOES NOT EXIST" in str(error).upper()


def _is_inactive_document(doc: Dict[str, Any]) -> bool:
    """True when a receipt Document carries a status saying it is no longer a live ticket."""
    status = " ".join(str(doc.get(k) or "") for k in ("status", "Status", "documentStatus", "DocumentStatus", "ticketStatus"))
    return any(word in status.upper() for word in ("VOID", "REFUND", "EXCHANG", "CANCEL"))


def _header(res: Dict[str, Any], name: str) -> Optional[str]:
    target = name.lower()
    for k, v in (res.get("_headers") or {}).items():
        if k.lower() == target:
            return v
    return None


def _amount(price: Any) -> Optional[float]:
    if not isinstance(price, dict):
        return None
    for key in ("TotalPrice", "Total", "totalPrice"):
        if price.get(key) not in (None, ""):
            try:
                return float(price[key])
            except (TypeError, ValueError):
                return None
    return None


def _price_part(price: Any, *keys: str) -> Optional[float]:
    """One stated part of a Travelport price (Base, TotalTaxes, TotalFees), or None when it isn't given."""
    if not isinstance(price, dict):
        return None
    for key in keys:
        if price.get(key) not in (None, ""):
            try:
                return round(float(price[key]), 2)
            except (TypeError, ValueError):
                return None
    return None


def _exchange_breakdown(addl: Any, modify: Any, residual_price: Any, retained: Any) -> Dict[str, Any]:
    """
    The exchange offering's prices as plain figures (what the quote screen and the reissue record read).
    The split is the collected price's own Base / TotalTaxes / TotalFees: AdditionalCollectionPrice when
    Travelport gives one, else ModifyPrice. Parts it doesn't state are left out — nothing is worked out here.
    """
    collected = addl if _amount(addl) is not None else modify
    parts = {
        "fare_difference": _price_part(collected, "Base", "base"),
        "tax_difference": _price_part(collected, "TotalTaxes", "totalTaxes"),
        "fees": _price_part(collected, "TotalFees", "totalFees"),
        "additional_collection_price": _amount(addl),
        "modify_price": _amount(modify),
        "residual_price": _amount(residual_price),
        "supplier_retained_price": _amount(retained),
    }
    return {k: v for k, v in parts.items() if v is not None}


def _currency(price: Any) -> Optional[str]:
    if not isinstance(price, dict):
        return None
    cc = price.get("CurrencyCode")
    if isinstance(cc, dict):
        return cc.get("value")
    return cc or price.get("code")


def _passenger_fares(offers: List[Dict[str, Any]], currency: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """One passenger's base and tax per type. An entry in the filed currency (no total) repeats a type: skipped."""
    fares: Dict[str, Dict[str, Any]] = {}
    for offer in offers:
        for entry in (offer.get("Price") or {}).get("PriceBreakdown") or []:
            amount = entry.get("Amount") or {}
            total, count = _amount(amount), int(entry.get("quantity") or 0)
            if total is None or not count or _currency(amount) != currency:
                continue
            taxes = amount.get("Taxes") or {}
            tax = float((taxes.get("TotalTaxes") if isinstance(taxes, dict) else taxes) or 0)
            pax_type = passenger_type(entry.get("requestedPassengerType"))
            add_fare(fares, pax_type, count, total - tax, tax)
    return fares


def _products_for_replaced(products: List[Dict[str, Any]], replaced: List[Dict[str, Any]],
                           pnr: str) -> List[Dict[str, Any]]:
    """The reservation products (legs) that hold one of the replaced flights; the others are kept."""
    def _flights(product: Dict[str, Any]) -> List[Dict[str, Any]]:
        out = []
        for fs in _as_list(product.get("FlightSegment")):
            flight = (fs.get("Flight") or {}) if isinstance(fs, dict) else {}
            dep, arr = flight.get("Departure") or {}, flight.get("Arrival") or {}
            out.append({"origin": dep.get("location"), "destination": arr.get("location"),
                        "departure_date": dep.get("date"), "carrier": flight.get("carrier"),
                        "flight_number": flight.get("number")})
        return out

    every = [f for p in products for f in _flights(p)]
    missing = exchange_segments.unmatched(replaced, every)
    if missing:
        raise ValueError(f"Flight(s) {', '.join(exchange_segments.describe(m) for m in missing)} are not on "
                         f"reservation {pnr}. Nothing was changed.")
    return [p for p in products if any(exchange_segments.any_match(replaced, **f) for f in _flights(p))]


def _search_criteria_from_segments(segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Groups the requested segments into origin/destination legs (a connection continues a leg)."""
    parsed = [_parse_any_segment(s) for s in segments]
    legs: List[Dict[str, Any]] = []
    for p in parsed:
        if legs and legs[-1]["To"]["value"] == p["origin"] and p["departure_date"] <= _next_day(legs[-1]["_last_arr"]):
            legs[-1]["To"]["value"] = p["destination"]
            legs[-1]["_last_arr"] = p["arrival_date"]
            continue
        legs.append({
            "@type": "SearchCriteriaFlight",
            "departureDate": p["departure_date"],
            "From": {"value": p["origin"]},
            "To": {"value": p["destination"]},
            "_last_arr": p["arrival_date"],
        })
    for leg in legs:
        leg.pop("_last_arr", None)
    return legs


def _next_day(date_str: str) -> str:
    try:
        return (datetime.date.fromisoformat(date_str) + datetime.timedelta(days=1)).isoformat()
    except Exception:
        return date_str


def _match_exchange_offering(res: Dict[str, Any], segments: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Finds the exchange CatalogOffering whose flights are exactly the requested ones and returns its
    identifiers and amount due (AdditionalCollectionPrice, else a positive ModifyPrice, plus fees).
    """
    wanted = set()
    for s in segments:
        p = _parse_any_segment(s)
        wanted.add((p["marketing_airline"], str(p["flight_number_int"] or ""), p["departure_date"]))

    flights = {}
    for ref in _find_all(res, "ReferenceList"):
        for r in _as_list(ref):
            if isinstance(r, dict) and r.get("@type") == "ReferenceListFlight":
                for f in _as_list(r.get("Flight")):
                    dep = f.get("Departure") or {}
                    num = "".join(c for c in str(f.get("number") or "") if c.isdigit()).lstrip("0")
                    flights[f.get("id")] = (str(f.get("carrier") or "").upper(), num, str(dep.get("date") or "")[:10])

    root = next(iter(v for k, v in res.items() if isinstance(v, dict) and "CatalogOfferings" in v), {})
    catalog = root.get("CatalogOfferings") or {}
    cid = (catalog.get("Identifier") or {}).get("value")

    for off in _as_list(catalog.get("CatalogOffering")):
        refs = {r for r in _find_all(off, "flightRefs") for r in _as_list(r)}
        refs |= {r for r in _find_all(off, "FlightRef") for r in _as_list(r) if isinstance(r, str)}
        if {flights[r] for r in refs if r in flights} != wanted:
            continue

        modify = next(iter(_as_list(next(iter(_find_all(off, "ModifyPrice")), None))), None)
        addl = next(iter(_as_list(next(iter(_find_all(off, "AdditionalCollectionPrice")), None))), None)
        due = _amount(addl)
        if due is None:
            due = max(_amount(modify) or 0.0, 0.0)
        due = max(due, 0.0)
        currency = _currency(addl) or _currency(modify) or _currency(next(iter(_find_all(off, "Price")), None))
        residual_price = next(iter(_as_list(next(iter(_find_all(off, "ResidualPrice")), None))), None)
        residual = exchange_residual.travelport(
            residual_price, modify, _amount(modify), _amount(residual_price),
            _currency(residual_price) or currency,
        )
        return {
            "catalog_offerings_identifier": cid,
            "catalog_offering_id": off.get("id"),
            "amount_due": round(due, 2),
            "currency": currency,
            "residual": residual,
            "breakdown": _exchange_breakdown(
                addl, modify, residual_price,
                next(iter(_as_list(next(iter(_find_all(off, "SupplierRetainedPrice")), None))), None)),
        }
    return None
