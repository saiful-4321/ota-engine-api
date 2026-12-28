import uuid
import datetime
from decimal import Decimal
from typing import Optional, Dict, Any, List, Tuple
from sqlalchemy import text

from app.models.flight_schemas import (
    FlightSearchRequest, FlightBookingRequest, TicketingRequest
)
from app.models.otadb.SearchRequest import SearchRequest
from app.models.otadb.AtBooking import AtBooking
from app.models.otadb.AtBookingJourney import AtBookingJourney
from app.models.otadb.AtBookingSegment import AtBookingSegment
from app.models.otadb.AtBookingPassenger import AtBookingPassenger
from app.models.otadb.AtFlightTicket import AtFlightTicket
from app.models.otadb.AtFlightReissue import AtFlightReissue
from app.models.otadb.AtTicketCoupon import AtTicketCoupon
from app.models.otadb.Supplier import Supplier
from app.models.otadb.SupplierTransaction import SupplierTransaction
from app.models.otadb.AtPricingSnapshot import AtPricingSnapshot
from app.models.otadb.AtPricingComponent import AtPricingComponent
from app.models.otadb.Payment import Payment
from app.models.otadb.AtRefund import AtRefund
from app.models.otadb.AtRefundItem import AtRefundItem
from app.models.otadb.AtBookingStatusHistory import AtBookingStatusHistory
from app.models.otadb.AtAuditEvent import AtAuditEvent
from app.helpers.common import get_ota_db_session, write_log
from app.helpers.finance.money import q4, split
from app.helpers.finance.store import LOCAL_TZ, local_now
from app.utils.currency import convert_to_bdt, normalize_rate, DEFAULT_CURRENCY
from app.helpers.pricing.flight_fare import passenger_type
from app.helpers.pricing.service import CHARGED_GROSS, booking_record, charged_net
from app.utils.flight import departures, exchange_segments
from app.utils.flight.deadlines import find_deadlines, in_local_time
from app.utils.flight.verteil import order_pnr, order_reference


# ═══════════════════════════════════════════════════════════════════════════
# Helper: Parse datetimes / dates
# ═══════════════════════════════════════════════════════════════════════════

def _parse_dt(dt_str: Any) -> datetime.datetime:
    """Helper to parse datetime strings safely."""
    if not dt_str or not isinstance(dt_str, str):
        return datetime.datetime.utcnow()
    try:
        clean = dt_str.replace('Z', '').replace('T', ' ')
        return datetime.datetime.fromisoformat(clean)
    except Exception:
        return datetime.datetime.utcnow()

def _parse_date(d_str: Any) -> Optional[datetime.date]:
    """Helper to parse date strings safely."""
    if not d_str or not isinstance(d_str, str):
        return None
    try:
        return datetime.date.fromisoformat(d_str)
    except Exception:
        return None

def _parse_duration(dur_val: Any) -> Optional[int]:
    """Parses various duration formats (e.g., '5h 10m', '05:10', 310) into total minutes."""
    if dur_val is None:
        return None
    if isinstance(dur_val, (int, float)):
        return int(dur_val)
    dur_str = str(dur_val).strip().lower()
    if dur_str.isdigit():
        return int(dur_str)
    
    minutes = 0
    # Handle "5h 10m" or "5h" or "10m"
    if 'h' in dur_str or 'm' in dur_str:
        parts = dur_str.replace('h', 'h ').replace('m', 'm ').split()
        for p in parts:
            if 'h' in p:
                minutes += int(p.replace('h', '').strip()) * 60
            elif 'm' in p:
                minutes += int(p.replace('m', '').strip())
        return minutes if minutes > 0 else None
        
    # Handle "05:10"
    if ':' in dur_str:
        parts = dur_str.split(':')
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return int(parts[0]) * 60 + int(parts[1])
            
    return None


# ═══════════════════════════════════════════════════════════════════════════
# Helper: Extract amounts from price_info (handles all key variants)
# ═══════════════════════════════════════════════════════════════════════════

def extract_price_info(pi: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extracts and normalises all pricing fields from the price_info dict.

    Handles key variants from:
      • Search response   (format_bfm_response)  → baseFare, taxes, numericPrice
      • Pricing response  (format_pricing_response) → base, taxes, total
      • Direct client     (manually built)        → base_fare, tax_amount, total_fare
    """
    raw_total = (
        pi.get("total_fare") or pi.get("totalFare") or pi.get("total_amount")
        or pi.get("total_price") or pi.get("total") or pi.get("numericPrice") or 0
    )
    raw_base = (
        pi.get("base_fare") or pi.get("baseFare")
        or pi.get("base") or pi.get("base_price") or 0
    )
    raw_taxes_list = pi.get("taxes") or pi.get("tax_breakdown") or pi.get("taxBreakdown")
    raw_tax_val = pi.get("tax_amount") or pi.get("taxAmount") or 0

    tax_breakdown = []
    if isinstance(raw_taxes_list, list) and len(raw_taxes_list) > 0:
        tax_sum = 0
        for t in raw_taxes_list:
            t_amt = t.get("amount") or t.get("Amount") or 0
            t_code = t.get("code") or t.get("TaxCode") or "TAX"
            tax_sum += float(t_amt)
            tax_breakdown.append({"code": t_code, "amount": float(t_amt)})
        raw_tax = tax_sum
    else:
        raw_tax = float(raw_tax_val or raw_taxes_list or 0)

    raw_service = pi.get("service_fee") or pi.get("serviceFee") or 0
    raw_discount = pi.get("discount_amount") or pi.get("discountAmount") or 0
    raw_commission = pi.get("commission") or pi.get("commission_amount") or 0

    # Derive total if missing
    if not raw_total and (raw_base or raw_tax):
        raw_total = float(raw_base or 0) + float(raw_tax or 0) + float(raw_service or 0)

    # If only total but no breakdown, attribute to base
    if raw_total and not raw_base and not raw_tax:
        raw_base = raw_total

    return {
        "total": raw_total,
        "base": raw_base,
        "tax": raw_tax,
        "tax_breakdown": tax_breakdown,
        "service_fee": raw_service,
        "discount": raw_discount,
        "commission": raw_commission,
    }


# ═══════════════════════════════════════════════════════════════════════════
# Helper: Get exchange rate from DB
# ═══════════════════════════════════════════════════════════════════════════

def _get_conversion_rate(db, search_currency: str) -> Decimal:
    """
    BDT per 1 unit of `search_currency` (what convert_to_bdt multiplies by, and what conversion_rate
    columns store: "1 <currency> = X BDT").

    The currencies table stores the opposite — units of the currency per 1 BDT (USD 0.008333 ≈
    1/120) — so the stored rate is inverted here.
    """
    if search_currency == "BDT":
        return Decimal("1.000000")
    try:
        result = db.execute(
            text("SELECT exchange_rate FROM currencies WHERE code = :code AND status = 'Active'"),
            {"code": search_currency}
        ).fetchone()
        if result and result[0] and Decimal(str(result[0])) > 0:
            return normalize_rate(Decimal(1) / Decimal(str(result[0])), search_currency)
        write_log(f"No active exchange rate for {search_currency}: amounts are recorded unconverted. "
                  f"Set its rate under Configuration → Travel Data → Currencies.",
                  source="flight.logger._get_conversion_rate", type="error")
    except Exception as e:
        write_log(f"Failed to fetch exchange rate for {search_currency}: {e}",
                  source="flight.logger._get_conversion_rate", type="warning")
    return Decimal("1.000000")


# ═══════════════════════════════════════════════════════════════════════════
# Helper: Segment field extraction (handles all supplier response formats)
# ═══════════════════════════════════════════════════════════════════════════

_CABIN_NAMES = {
    "ECONOMY": "Y", "ECONOMY CLASS": "Y", "PREMIUM ECONOMY": "S", "PREMIUM_ECONOMY": "S", "PREMIUMECONOMY": "S",
    "BUSINESS": "C", "BUSINESS CLASS": "C", "FIRST": "F", "FIRST CLASS": "F",
}


def _extract_segment_fields(seg: Dict[str, Any], index: int) -> Dict[str, Any]:
    """
    Parse a segment dict from the booking request into normalised fields.
    Handles both camelCase (Sabre) and snake_case (normalised) keys.
    """
    # Departure datetime

    # Departure datetime
    dep_val = seg.get("departure") or seg.get("DepartureDateTime")
    dep_str = ""
    if isinstance(dep_val, dict):
        dep_str = f"{dep_val.get('date', '')}T{dep_val.get('time', '')}"
    elif isinstance(dep_val, str):
        dep_str = dep_val

    # Arrival datetime
    arr_val = seg.get("arrival") or seg.get("ArrivalDateTime")
    arr_str = ""
    if isinstance(arr_val, dict):
        arr_str = f"{arr_val.get('date', '')}T{arr_val.get('time', '')}"
    elif isinstance(arr_val, str):
        arr_str = arr_val

    # Back office / reissue shape: "departure": "DAC" (airport) with departureDate + departureTime
    def _split_dt(date_keys, time_keys, current):
        if any(ch.isdigit() for ch in current):
            return current
        d = next((seg.get(k) for k in date_keys if seg.get(k)), None)
        t = next((seg.get(k) for k in time_keys if seg.get(k)), None)
        return f"{d}T{str(t)[:8]}" if d and t else (str(d) if d else current)
    dep_str = _split_dt(("departureDate", "departure_date"), ("departureTime", "departure_time"), dep_str)
    arr_str = _split_dt(("arrivalDate", "arrival_date"), ("arrivalTime", "arrival_time"), arr_str)
    if arr_str and not any(ch.isdigit() for ch in arr_str):
        arr_str = ""   # an airport code ("CXB"), not a time

    # Marketing airline code — prefer direct snake_case fields first
    air_code = seg.get("carrier_code") or seg.get("marketing_carrier") or "XX"
    air_val = seg.get("airline") or seg.get("MarketingAirline")
    if isinstance(air_val, dict):
        air_code = air_val.get("code") or air_val.get("Code") or air_val.get("marketing") or air_code
    elif isinstance(air_val, str) and air_val:
        air_code = air_val

    # Operating carrier
    op_val = seg.get("operating_carrier") or seg.get("OperatingAirline") or seg.get("operatingCarrier")
    op_code = None
    if isinstance(op_val, dict):
        op_code = op_val.get("code") or op_val.get("Code")
    elif isinstance(op_val, str) and op_val:
        op_code = op_val

    # Origin — prefer direct snake_case; also extract terminal from OriginLocation dict
    orig_code = seg.get("origin", "")
    term_dep = seg.get("terminal_departure")
    orig_val = seg.get("OriginLocation") or (seg.get("origin") if isinstance(seg.get("origin"), dict) else None)
    if not orig_val and isinstance(seg.get("departure"), dict):
        orig_val = seg.get("departure")
        
    if isinstance(orig_val, dict):
        orig_code = orig_val.get("LocationCode") or orig_val.get("code") or orig_val.get("airport") or orig_code
        term_dep = term_dep or orig_val.get("Terminal") or orig_val.get("terminal")
    elif not orig_code:
        raw = seg.get("origin") or seg.get("departure")
        if isinstance(raw, str):
            orig_code = raw

    # Destination — prefer direct snake_case; also extract terminal from DestinationLocation dict
    dest_code = seg.get("destination", "")
    term_arr = seg.get("terminal_arrival")
    dest_val = seg.get("DestinationLocation") or (seg.get("destination") if isinstance(seg.get("destination"), dict) else None)
    if not dest_val and isinstance(seg.get("arrival"), dict):
        dest_val = seg.get("arrival")
        
    if isinstance(dest_val, dict):
        dest_code = dest_val.get("LocationCode") or dest_val.get("code") or dest_val.get("airport") or dest_code
        term_arr = term_arr or dest_val.get("Terminal") or dest_val.get("terminal")
    elif not dest_code:
        raw = seg.get("destination") or seg.get("arrival")
        if isinstance(raw, str):
            dest_code = raw

    # Cabin: the cabin keys first — a booking class (RBD "K") is not a cabin; the RBD is only the last resort
    cabin = (seg.get("cabin_class") or seg.get("cabinClass") or seg.get("cabin")
             or seg.get("CabinCode") or seg.get("Cabin")
             or seg.get("ResBookDesigCode") or seg.get("bookingClass") or seg.get("bookingCode") or "Y")
    if isinstance(cabin, dict):
        cabin = cabin.get("code") or cabin.get("name") or "Y"
    cabin = _CABIN_NAMES.get(str(cabin).strip().upper(), cabin)

    booking_class = (seg.get("booking_class") or seg.get("ResBookDesigCode")
                     or seg.get("BookingCode") or seg.get("bookingClass") or seg.get("bookingCode") or None)

    raw_duration = (seg.get("duration_minutes") or seg.get("durationMinutes") or seg.get("ElapsedTime")
                    or seg.get("duration") or None)

    # Arrival: parsed, else departure + duration, else the departure itself — never "now"
    departure_at = _parse_dt(dep_str) if any(ch.isdigit() for ch in dep_str) else None
    arrival_at = _parse_dt(arr_str) if any(ch.isdigit() for ch in arr_str) else None
    if arrival_at is None and departure_at is not None:
        minutes = _parse_duration(raw_duration)
        arr_time = next((seg.get(k) for k in ("arrivalTime", "arrival_time") if seg.get(k)), None)
        if minutes:
            arrival_at = departure_at + datetime.timedelta(minutes=minutes)
        elif arr_time:
            try:
                t = datetime.time.fromisoformat(str(arr_time)[:8])
                arrival_at = datetime.datetime.combine(departure_at.date(), t)
                if arrival_at < departure_at:
                    arrival_at += datetime.timedelta(days=1)   # overnight flight
            except ValueError:
                arrival_at = departure_at
        else:
            arrival_at = departure_at

    equip = seg.get("Equipment") or {}
    aircraft = (seg.get("aircraft_code") or seg.get("aircraftCode")
                or equip.get("AirEquipType") or equip.get("AircraftCode") or None)

    offered = seg.get("OfferedBaggage") or [{}]
    offered_bag = offered[0] if (isinstance(offered, list) and offered) else {}
    baggage_allow = (seg.get("baggage_allowance") or seg.get("baggage")
                     or seg.get("BaggageAllowance") or offered_bag.get("BaggageAllowance") or None)

    return {
        "segment_number": index + 1,
        "carrier_code": str(air_code)[:3].upper(),
        "marketing_carrier": str(air_code)[:3].upper(),
        "operating_carrier": str(op_code)[:3].upper() if op_code else None,
        "flight_number": str(seg.get("flight_number") or seg.get("flightNumber") or seg.get("FlightNumber") or ""),
        "origin": str(orig_code)[:3].upper() if orig_code else "",
        "destination": str(dest_code)[:3].upper() if dest_code else "",
        "departure_at": departure_at or _parse_dt(dep_str),
        "arrival_at": arrival_at or _parse_dt(arr_str),
        "cabin_class": str(cabin)[:20].upper(),
        "booking_class": str(booking_class)[:10].upper() if booking_class else None,
        "fare_basis": seg.get("fare_basis") or seg.get("fareBasis") or seg.get("FareBasis") or seg.get("FareBasisCode") or None,
        "aircraft_code": aircraft,
        "stop_quantity": seg.get("stop_quantity") or seg.get("stopQuantity") or 0,
        "duration_minutes": _parse_duration(raw_duration),
        "duration_raw": raw_duration,
        "baggage_allowance": baggage_allow,
        "baggage_info": seg.get("baggage_info") or None,
        "terminal_departure": str(term_dep)[:10] if term_dep else None,
        "terminal_arrival": str(term_arr)[:10] if term_arr else None,
    }


def _get_location_names(db: Any, iata: str) -> tuple:
    """Returns (airport_name, city_name) from DB for a given IATA code."""
    if not iata:
        return None, None
    try:
        res = db.execute(text(
            "SELECT a.name AS airport_name, c.name AS city_name "
            "FROM airports a LEFT JOIN cities c ON a.city_id = c.id "
            "WHERE a.iata_code = :iata LIMIT 1"
        ), {"iata": iata}).fetchone()
        if res:
            return res[0], res[1]
    except Exception:
        pass
    return None, None


# ═══════════════════════════════════════════════════════════════════════════
# Helper: Group segments into journeys
# ═══════════════════════════════════════════════════════════════════════════

def _build_journeys(segments: List[Dict[str, Any]], trip_type: Optional[str] = None) -> List[Dict]:
    """
    Groups segments into journeys based on the trip type.

    Strategy:
      - ONE_WAY:     all segments → 1 journey
      - ROUND_TRIP:  split by midpoint (half outbound, half inbound)
      - MULTI_CITY:  each segment with a unique O&D pair forms a journey
      - Fallback:    treat all as 1 journey
    """
    if not segments:
        return []

    parsed = [_extract_segment_fields(s, i) for i, s in enumerate(segments)]
    trip = (trip_type or "one_way").lower().replace("-", "_")

    if trip == "round_trip" and len(parsed) >= 2:
        # Split at midpoint
        mid = len(parsed) // 2
        outbound_segs = parsed[:mid]
        inbound_segs = parsed[mid:]
        return [
            {
                "direction": "OUTBOUND",
                "origin": outbound_segs[0]["origin"],
                "destination": outbound_segs[-1]["destination"],
                "departure_date": outbound_segs[0]["departure_at"].date() if outbound_segs[0]["departure_at"] else datetime.date.today(),
                "segments": outbound_segs,
            },
            {
                "direction": "INBOUND",
                "origin": inbound_segs[0]["origin"],
                "destination": inbound_segs[-1]["destination"],
                "departure_date": inbound_segs[0]["departure_at"].date() if inbound_segs[0]["departure_at"] else datetime.date.today(),
                "segments": inbound_segs,
            },
        ]

    # ONE_WAY, MULTI_CITY, or fallback: 1 journey per direction
    return [
        {
            "direction": "OUTBOUND",
            "origin": parsed[0]["origin"],
            "destination": parsed[-1]["destination"],
            "departure_date": parsed[0]["departure_at"].date() if parsed[0]["departure_at"] else datetime.date.today(),
            "segments": parsed,
        }
    ]


def _insert_journeys(db: Any, booking_id: int, journey_groups: List[Dict], journey_offset: int = 0,
                     segment_offset: int = 0) -> List[AtBookingSegment]:
    """
    Adds journeys and their segments (from _build_journeys) to a booking. The offsets number them after
    the booking's existing journeys / segments (used when an exchange adds new flights).
    """
    segments: List[AtBookingSegment] = []
    for j_idx, j_data in enumerate(journey_groups):
        journey = AtBookingJourney(
            booking_id       = booking_id,
            journey_sequence = journey_offset + j_idx + 1,
            direction        = j_data["direction"],
            origin           = j_data["origin"],
            destination      = j_data["destination"],
            departure_date   = j_data["departure_date"],
        )
        db.add(journey)
        db.flush()

        for s_idx, s_data in enumerate(j_data["segments"]):
            orig_an, orig_cn = _get_location_names(db, s_data["origin"])
            dest_an, dest_cn = _get_location_names(db, s_data["destination"])

            segment = AtBookingSegment(
                booking_id        = booking_id,
                journey_id        = journey.id,
                segment_number    = segment_offset + s_data["segment_number"],
                segment_sequence  = s_idx + 1,
                carrier_code      = s_data["carrier_code"],
                marketing_carrier = s_data["marketing_carrier"],
                operating_carrier = s_data["operating_carrier"],
                flight_number     = s_data["flight_number"],
                origin            = s_data["origin"],
                destination       = s_data["destination"],
                departure_at      = s_data["departure_at"],
                arrival_at        = s_data["arrival_at"],
                cabin_class       = s_data["cabin_class"],
                booking_class     = s_data["booking_class"],
                fare_basis        = s_data["fare_basis"],
                aircraft_code     = s_data["aircraft_code"],
                stop_quantity     = s_data["stop_quantity"],
                duration_minutes  = s_data.get("duration_minutes"),
                baggage_allowance = s_data.get("baggage_allowance"),
                baggage_info      = s_data.get("baggage_info"),
                terminal_departure= s_data.get("terminal_departure"),
                terminal_arrival  = s_data.get("terminal_arrival"),

                # Legacy fields
                departure_airport = s_data["origin"],
                arrival_airport   = s_data["destination"],
                departure_time    = s_data["departure_at"],
                arrival_time      = s_data["arrival_at"],
                segment_order     = s_idx + 1,
                status            = 'HK', # Common legacy status for confirmed
                duration          = str(s_data.get("duration_raw")) if s_data.get("duration_raw") else None,

                # Detailed Location Info
                departure_airport_name = orig_an,
                arrival_airport_name   = dest_an,
                departure_city_name    = orig_cn,
                arrival_city_name      = dest_cn,
            )
            db.add(segment)
            segments.append(segment)

    db.flush()
    return segments


# ═══════════════════════════════════════════════════════════════════════════
# 1. LOG SEARCH REQUEST
# ═══════════════════════════════════════════════════════════════════════════

def log_search_request(
    request: FlightSearchRequest,
    supplier: str,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    search_id: Optional[str] = None,
    result_count: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None,
    status: str = "success",
) -> None:
    db = next(get_ota_db_session())
    try:
        trip_type = "ROUND_TRIP" if request.return_date else "ONE_WAY"
        entry = SearchRequest(
            search_id    = search_id or str(uuid.uuid4()),
            user_id      = user_id,
            session_id   = session_id,
            supplier     = (supplier or "")[:255],  # column is 255; many suppliers must not drop the log row
            trip_type    = trip_type,
            cabin_class  = (request.cabin_class or "Y").upper(),
            adults       = request.adults,
            children     = request.children,
            infants      = request.infants,
            origin       = request.origin.upper(),
            destination  = request.destination.upper(),
            departure_date = datetime.date.fromisoformat(request.departure_date),
            return_date  = (
                datetime.date.fromisoformat(request.return_date)
                if request.return_date else None
            ),
            currency     = request.currency or "BDT",
            result_count = result_count,
            request_metadata = metadata,
            status       = status,
        )
        db.add(entry)
        db.commit()
    except Exception as exc:
        db.rollback()
        write_log(exc, source="flight.logger.log_search_request", type="warning")
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════════════════
# Helper: pricing on a booking (amounts come from pricing/service.py)
# ═══════════════════════════════════════════════════════════════════════════

# Pricing component → (component_type, scope, direction, source, description)
_PRICING_COMPONENTS = {
    "supplier_commission": ("commission", "internal", "credit", "AIRLINE", "Supplier commission"),
    "agent_commission":    ("commission", "customer", "credit", "OTA", "Agent commission"),
    "agent_markup":        ("markup", "customer", "debit", "OTA", "Markup"),
    "total_ait":           ("tax", "customer", "debit", "GOVERNMENT", "AIT"),
    "vendor_charge":       ("fee", "supplier", "debit", "SUPPLIER", "Vendor charge (per booking)"),
}


def _booking_earnings(pricing: Optional[Dict[str, Any]]) -> Dict[str, Decimal]:
    """The booking's priced amounts in BDT; all zero when the booking was not priced."""
    amounts = (pricing or {}).get("amounts_bdt") or {}
    keys = ("net_fare", "supplier_commission", "agent_commission", "agent_markup", "total_ait", "vendor_charge",
            "ota_profit")
    return {key: Decimal(str(amounts.get(key) or 0)) for key in keys}


def _refundable(value: Any) -> Optional[bool]:
    """The fare's refundability the agent booked ("1" / "0" / true / false); None when it wasn't known."""
    if isinstance(value, bool):
        return value
    text_value = str(value or "").strip().lower()
    if text_value in ("1", "true", "yes"):
        return True
    if text_value in ("0", "false", "no"):
        return False
    return None


def _pricing_components(snapshot_id: int, pricing: Dict[str, Any], supplier_id: Optional[int]) -> List[AtPricingComponent]:
    components = []
    rate = Decimal(pricing["rate_to_bdt"])
    for key, (ctype, scope, direction, source, description) in _PRICING_COMPONENTS.items():
        amount = Decimal(str(pricing["amounts_bdt"].get(key) or 0))
        if amount <= 0:
            continue
        components.append(AtPricingComponent(
            pricing_snapshot_id = snapshot_id,
            component_type      = ctype,
            code                = "AIT" if key == "total_ait" else None,
            scope               = scope,
            direction           = direction,
            source              = source,
            amount              = amount,
            original_amount     = Decimal(str(pricing["amounts"].get(key) or 0)),
            original_currency   = pricing["currency"],
            exchange_rate       = rate,
            converted_amount    = amount,
            converted_currency  = DEFAULT_CURRENCY,
            currency_code       = DEFAULT_CURRENCY,
            description         = description,
            is_refundable       = False,
            supplier_id         = supplier_id if key in ("supplier_commission", "vendor_charge") else None,
        ))
    return components


# ═══════════════════════════════════════════════════════════════════════════
# 2. LOG BOOKING (PNR CREATION)
# ═══════════════════════════════════════════════════════════════════════════

def log_booking(
    request: FlightBookingRequest,
    response: Dict[str, Any],
    supplier_code: str,
    user_id: Optional[str] = None,
    agency_id: Optional[int] = None,
    priced: Optional[Dict[str, Any]] = None,
    charged: str = CHARGED_GROSS,
) -> bool:
    """
    Logs a successful booking (PNR creation) to the database. Returns True when saved.
    Creates: Booking → Journeys → Segments → Passengers → PricingSnapshot → Components → AuditEvent
    `user_id` is the acting user (also created_by), `agency_id` the agency the booking belongs to.
    `priced` is the booking's pricing (pricing/service.price_booking), `charged` how the agency pays:
    "net" (live pricing) or "gross" (the supplier fare).
    """
    db = next(get_ota_db_session())
    try:
        # ── 1. Resolve Supplier ───────────────────────────────────────────
        supplier = db.query(Supplier).filter(Supplier.code.ilike(f"{supplier_code}%")).first()
        supplier_id = supplier.id if supplier else None

        # ── 2. Find PNR in response ──────────────────────────────────────
        # Early-exit: detect GDS-level error responses before PNR search
        gds_errors = (
            response.get("ReservationResponse", {})
                    .get("Result", {})
                    .get("Error", [])
        )
        if gds_errors:
            error_msgs = "; ".join(
                e.get("Message", "") for e in gds_errors if isinstance(e, dict)
            )
            write_log(
                f"Booking not logged — GDS returned error(s): {error_msgs}",
                source="flight.logger.log_booking", type="warning"
            )
            return False

        pnr, airline_pnr = _extract_pnrs(response)
        if not pnr:
            pnr = _find_pnr(response)
        if not pnr:
            write_log(f"Could not find PNR in response: {response}",
                      source="flight.logger.log_booking", type="warning")
            return False

        # ── 3. Currency & conversion ─────────────────────────────────────
        pi = request.price_info or {}
        write_log(f"[log_booking] price_info received: {pi}",
                  source="flight.logger.log_booking", type="info")

        search_currency = (pi.get("currency") or "BDT").upper()
        conversion_rate = _get_conversion_rate(db, search_currency)

        prices = extract_price_info(pi)

        # Enrich pricing breakdown from Travelport raw response if tax is 0 or base equals total
        tp_reservation = response.get("ReservationResponse", {}).get("Reservation", {})
        if tp_reservation:
            tp_offers = tp_reservation.get("Offer", [])
            if tp_offers and isinstance(tp_offers, list) and len(tp_offers) > 0:
                tp_price = tp_offers[0].get("Price", {})
                tp_base = tp_price.get("Base")
                tp_tax = tp_price.get("TotalTaxes")
                if tp_base is not None and tp_tax is not None:
                    if not prices.get("tax") or prices.get("tax") == 0:
                        prices["base"] = float(tp_base)
                        prices["tax"] = float(tp_tax)
                        tp_taxes = tp_price.get("TaxSummary", [])
                        if tp_taxes and not prices.get("tax_breakdown"):
                            prices["tax_breakdown"] = [
                                {"code": t.get("taxCode") or "TAX", "amount": float(t.get("value") or 0)}
                                for t in tp_taxes if isinstance(t, dict) and t.get("value")
                            ]
                        write_log(
                            f"[log_booking] Enriched pricing from Travelport Offer: Base={tp_base}, Tax={tp_tax}",
                            source="flight.logger.log_booking", type="info"
                        )

        # Base and Tax
        base_fare       = convert_to_bdt(prices["base"],        search_currency, conversion_rate)
        tax_amount      = convert_to_bdt(prices["tax"],         search_currency, conversion_rate)
        
        # Pricing: what the agency pays and what we earn (pricing/service.py). Our service fees are
        # charged at issue (finance/fees.py), not here.
        pricing = None
        if priced:
            pricing = booking_record(priced, charged, _get_conversion_rate(db, priced["currency"]))
        supplier_fare = base_fare + tax_amount
        earned = _booking_earnings(pricing)
        service_fee = discount_amount = Decimal("0")
        total_amount = earned["net_fare"] if charged_net(pricing) else supplier_fare
        commission_amt = earned["agent_commission"]

        # ── 4. Determine journey type & Extract fields ────────────────────────────────────
        trip_type_raw = pi.get("trip_type") or pi.get("tripType") or None
        if not trip_type_raw:
            # Infer from segments: if first origin == last destination, it's round trip
            segs = request.flight_segments
            if len(segs) >= 2:
                first_orig = _extract_segment_fields(segs[0], 0)["origin"]
                last_dest = _extract_segment_fields(segs[-1], len(segs) - 1)["destination"]
                trip_type_raw = "round_trip" if first_orig == last_dest else "one_way"
            else:
                trip_type_raw = "one_way"

        journey_type = trip_type_raw.upper().replace("-", "_")

        pcc = _find_pcc(response)
        ttl = _find_ttl(response)

        booking = AtBooking(
            code              = f"BK-{uuid.uuid4().hex[:10].upper()}",
            uuid              = str(uuid.uuid4()),
            booking_reference = f"SN{uuid.uuid4().hex[:8].upper()}",
            user_id           = int(user_id) if user_id and str(user_id).isdigit() else None,
            created_by        = int(user_id) if user_id and str(user_id).isdigit() else None,
            agency_id         = agency_id,
            supplier_id       = supplier_id,
            status            = 'CONFIRMED' if pnr else 'PENDING',
            booking_status    = 'CONFIRMED' if pnr else 'PENDING',
            journey_type      = journey_type,
            is_refundable     = _refundable(pi.get("refundable")),
            primary_pnr       = pnr,
            pnr               = pnr,       # Legacy field for backward compat
            pnr_code          = pnr,       # Main field read by Laravel Backoffice
            airline_pnr       = airline_pnr, # Airline locator (e.g. EK, AI, QR)
            supplier_booking_id = order_reference(response) or pnr,     # Verteil: airline and order id
            contact_email     = request.passengers[0].email if request.passengers and request.passengers[0].email else "",
            contact_phone     = request.passengers[0].phone if request.passengers and request.passengers[0].phone else "",
            booking_date      = local_now(),
            pcc               = pcc,
            ticketing_time_limit = ttl,
            booking_expiry    = ttl,
            gds_source        = supplier_code,
            
            # Legacy Pricing fields for backward compatibility
            currency          = search_currency,
            search_currency   = search_currency,
            conversion_rate   = conversion_rate,
            base_fare         = base_fare,
            tax_amount        = tax_amount,
            service_fee       = service_fee,
            discount_amount   = discount_amount,
            total_amount      = total_amount,
            commission_amount = commission_amt,
            airline_code      = request.flight_segments[0].get("marketing_carrier", request.flight_segments[0].get("carrier_code")) if request.flight_segments else None,
        )
        db.add(booking)
        db.flush()

        # ── 6. Create Journeys & Segments ────────────────────────────────
        _insert_journeys(db, booking.id, _build_journeys(request.flight_segments, trip_type_raw))

        # ── 7. Create Passengers ─────────────────────────────────────────
        passenger_objects = []
        for pax_idx, pax in enumerate(request.passengers):
            ptype = (pax.passenger_type or "ADT").upper().strip()
            # Normalise type codes
            type_map = {"CNN": "CHD", "CHILD": "CHD", "ADULT": "ADT", "INFANT": "INF"}
            ptype = type_map.get(ptype, ptype)
            if ptype not in ("ADT", "CHD", "INF", "INS"):
                ptype = "ADT"

            doc_expiry = getattr(pax, "document_expiry", None) or getattr(pax, "passport_expiry", None)
            doc_country = getattr(pax, "document_issue_country", None) or getattr(pax, "passport_issue_country", None)
            pax_title = getattr(pax, "title", None)

            passenger = AtBookingPassenger(
                booking_id     = booking.id,
                type           = ptype,
                is_lead        = 1 if pax_idx == 0 else 0,
                title          = pax_title,
                first_name     = pax.first_name,
                last_name      = pax.last_name,
                gender         = pax.gender,
                dob            = _parse_date(pax.date_of_birth),
                passport_no    = pax.document_number,
                passport_expiry= _parse_date(doc_expiry),
                issuing_country= doc_country,
                nationality    = getattr(pax, "nationality", None),
                email          = pax.email,
                phone          = pax.phone,
                
                # Legacy alias fields
                passenger_type = ptype,
                date_of_birth  = _parse_date(pax.date_of_birth),
                passport_issuing_country = doc_country,
            )
            db.add(passenger)
            passenger_objects.append(passenger)

        db.flush()

        # ── 8. Create Pricing Snapshot & Components ──────────────────────
        customer_total = total_amount   # what the agency pays
        supplier_total = supplier_fare - earned["supplier_commission"] + earned["vendor_charge"]

        snapshot = AtPricingSnapshot(
            booking_id      = booking.id,
            operation       = 'booking',          # PricingSnapshotTypeEnum
            source          = supplier_code.split('-')[0].upper() if supplier_code else 'SYSTEM',
            supplier_id     = supplier_id,
            created_by      = str(user_id) if user_id else 'SYSTEM',
            status          = 'ACTIVE',
            version         = 1,
            is_active       = True,
            base_currency   = DEFAULT_CURRENCY,
            search_currency = search_currency,
            conversion_rate = conversion_rate,
            supplier_total  = supplier_total,
            customer_total  = customer_total,
            commission_total = earned["ota_profit"],
            tax_total        = tax_amount,
            pricing_metadata = {"pricing": pricing} if pricing else None,
        )
        db.add(snapshot)
        db.flush()

        # Build pricing components
        components = []
        if base_fare > 0:
            components.append(AtPricingComponent(
                pricing_snapshot_id = snapshot.id,
                component_type      = 'base_fare',
                scope               = 'supplier',
                direction           = 'debit',
                source              = 'AIRLINE',
                amount              = base_fare,
                original_amount     = base_fare,
                original_currency   = DEFAULT_CURRENCY,
                exchange_rate       = conversion_rate,
                converted_amount    = base_fare,
                converted_currency  = DEFAULT_CURRENCY,
                currency_code       = DEFAULT_CURRENCY,
                is_refundable       = booking.is_refundable,          # the fare as filed; None = not known
                supplier_id         = supplier_id,
            ))
            
        if prices.get("tax_breakdown"):
            for t_item in prices["tax_breakdown"]:
                t_amt_bdt = convert_to_bdt(t_item["amount"], search_currency, conversion_rate)
                if t_amt_bdt > 0:
                    components.append(AtPricingComponent(
                        pricing_snapshot_id = snapshot.id,
                        component_type      = 'tax',
                        code                = t_item["code"],
                        scope               = 'supplier',
                        direction           = 'debit',
                        source              = 'GOVERNMENT' if t_item["code"] not in ['YQ', 'YR'] else 'AIRLINE',
                        amount              = t_amt_bdt,
                        original_amount     = Decimal(str(t_item["amount"])),
                        original_currency   = search_currency,
                        exchange_rate       = conversion_rate,
                        converted_amount    = t_amt_bdt,
                        converted_currency  = DEFAULT_CURRENCY,
                        currency_code       = DEFAULT_CURRENCY,
                        is_refundable       = t_item["code"] not in ('YQ', 'YR') or booking.is_refundable,  # carrier surcharges follow the fare
                        supplier_id         = supplier_id,
                    ))
        elif tax_amount > 0:
            components.append(AtPricingComponent(
                pricing_snapshot_id = snapshot.id,
                component_type      = 'tax',
                scope               = 'supplier',
                direction           = 'debit',
                source              = 'AIRLINE',
                amount              = tax_amount,
                original_amount     = Decimal(str(prices["tax"])) if prices["tax"] else None,
                original_currency   = search_currency,
                exchange_rate       = conversion_rate,
                converted_amount    = tax_amount,
                converted_currency  = DEFAULT_CURRENCY,
                currency_code       = DEFAULT_CURRENCY,
                is_refundable       = booking.is_refundable,          # a lump tax may hold carrier surcharges
                supplier_id         = supplier_id,
            ))
            
        if service_fee > 0:
            components.append(AtPricingComponent(
                pricing_snapshot_id = snapshot.id,
                component_type      = 'service_fee',
                component_subtype   = 'service',
                scope               = 'customer',
                direction           = 'debit',
                source              = 'OTA',
                amount              = service_fee,
                original_amount     = service_fee,
                original_currency   = DEFAULT_CURRENCY,
                exchange_rate       = Decimal("1.000000"),
                converted_amount    = service_fee,
                converted_currency  = DEFAULT_CURRENCY,
                currency_code       = DEFAULT_CURRENCY,
                description         = 'Service fee',
                is_refundable       = False,
            ))
        if discount_amount > 0:
            components.append(AtPricingComponent(
                pricing_snapshot_id = snapshot.id,
                component_type      = 'discount',
                code                = 'PROMO',
                scope               = 'customer',
                direction           = 'credit',
                source              = 'OTA',
                amount              = discount_amount,
                original_amount     = discount_amount,
                original_currency   = DEFAULT_CURRENCY,
                exchange_rate       = Decimal("1.000000"),
                converted_amount    = discount_amount,
                converted_currency  = DEFAULT_CURRENCY,
                currency_code       = DEFAULT_CURRENCY,
                is_refundable       = False,
            ))
        if pricing:
            components.extend(_pricing_components(snapshot.id, pricing, supplier_id))

        for comp in components:
            db.add(comp)

        # ── 9. Record Audit Event ────────────────────────────────────────
        audit = AtAuditEvent(
            booking_id = booking.id,
            event_type = 'STATUS_CHANGE',
            old_value  = None,
            new_value  = 'CONFIRMED' if pnr else 'PENDING',
            details    = {"pnr": pnr, "supplier": supplier_code},
            actor_type = 'SYSTEM',
        )
        db.add(audit)

        # ── 10. Legacy: Record Status History (kept for backward compat) ─
        history = AtBookingStatusHistory(
            booking_id = booking.id,
            old_status = None,
            new_status = 'CONFIRMED' if pnr else 'PENDING',
            remarks    = "Booking created and confirmed by supplier"
        )
        db.add(history)

        db.commit()
        return True
    except Exception as exc:
        db.rollback()
        write_log(exc, source="flight.logger.log_booking", type="error")
        return False
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════════════════
# 3. LOG TICKET ISSUANCE
# ═══════════════════════════════════════════════════════════════════════════
def log_ticket(
    request: TicketingRequest,
    response: Dict[str, Any],
    supplier_code: str,
    user_id: Optional[int] = None,
    fares: Optional[Dict[str, Dict[str, Any]]] = None,
) -> bool:
    """
    Logs ticket issuance to the database. Returns True when the issued tickets were saved.
    `fares`: one adult's, child's and infant's fare in BDT (flight/passenger_fares.py).
    Creates: Tickets → TicketCoupons → new PricingSnapshot → AuditEvent
    """
    db = next(get_ota_db_session())
    try:
        # ── 1. Find booking ──────────────────────────────────────────────
        booking = db.query(AtBooking).filter(
            (AtBooking.pnr == request.pnr) | (AtBooking.primary_pnr == request.pnr)
        ).first()
        if not booking:
            write_log(f"Booking not found for PNR {request.pnr}",
                      source="flight.logger.log_ticket", type="warning")
            return False

        # ── 2. Check ticketing success ───────────────────────────────────
        air_ticket_rs = response.get("AirTicketRS", {})
        app_results = air_ticket_rs.get("ApplicationResults", {})
        rs_status = app_results.get("status")
        is_success = rs_status == "Complete" or response.get("status") == "Success"

        if not is_success:
            error_details = _extract_ticketing_errors(app_results)
            err_msg = "; ".join(error_details) if error_details else "Unknown error during ticketing"

            # Record failure as audit event
            db.add(AtAuditEvent(
                booking_id = booking.id,
                event_type = 'SYSTEM',
                details    = {"action": "TICKET_FAILED", "error": err_msg},
                actor_type = 'SYSTEM',
            ))
            db.add(AtBookingStatusHistory(
                booking_id = booking.id,
                old_status = booking.status,
                new_status = booking.status,
                remarks    = f"Ticketing failed: {err_msg}"
            ))
            db.commit()
            write_log(f"Ticketing failed for PNR {request.pnr}: {err_msg}",
                      source="flight.logger.log_ticket", type="warning")
            return False

        # ── 3. Parse ticket numbers from response ────────────────────────
        parsed_tickets = _parse_ticket_numbers(response)

        # ── 4. Fetch passengers & segments ───────────────────────────────
        # Tickets saved before stay as they are: a second call only adds the ones that were missing
        saved = db.query(AtFlightTicket).filter(
            AtFlightTicket.booking_id == booking.id, AtFlightTicket.status == 'ISSUED',
            AtFlightTicket.ticket_number.isnot(None),
        ).all()
        saved_numbers = {t.ticket_number for t in saved}
        ticketed_passengers = {t.passenger_id for t in saved}
        parsed_tickets = [t for t in parsed_tickets if t["ticket_number"] not in saved_numbers]
        passengers = [p for p in db.query(AtBookingPassenger).filter(
            AtBookingPassenger.booking_id == booking.id
        ).order_by(AtBookingPassenger.id).all() if p.id not in ticketed_passengers]
        if saved and not (parsed_tickets and passengers):
            return True

        segments = db.query(AtBookingSegment).filter(
            AtBookingSegment.booking_id == booking.id
        ).order_by(AtBookingSegment.segment_number).all()

        # ── 5. Match tickets to passengers ───────────────────────────────
        ticket_pax_mapping = _match_tickets_to_passengers(parsed_tickets, passengers)

        # ── 6. Upsert tickets & create coupons (a passenger without a ticket gets no row) ──
        for ticket_number, passenger in ticket_pax_mapping.items():
            existing_ticket = db.query(AtFlightTicket).filter(
                AtFlightTicket.booking_id == booking.id,
                AtFlightTicket.passenger_id == passenger.id
            ).first()

            if existing_ticket:
                existing_ticket.ticket_number = ticket_number
                existing_ticket.status = existing_ticket.ticket_status = 'ISSUED'
                existing_ticket.pnr = request.pnr
                existing_ticket.issued_at = local_now()
                existing_ticket.validating_carrier = request.validating_carrier
                ticket_obj = existing_ticket
            else:
                ticket_obj = AtFlightTicket(
                    booking_id         = booking.id,
                    passenger_id       = passenger.id,
                    ticket_number      = ticket_number,
                    status             = 'ISSUED',
                    ticket_status      = 'ISSUED',
                    pnr                = request.pnr,
                    validating_carrier = request.validating_carrier,
                    issued_at          = local_now(),
                )
                db.add(ticket_obj)
                db.flush()

            fare = (fares or {}).get(passenger_type(passenger.type))
            if fare:
                ticket_obj.base_fare, ticket_obj.tax_amount = Decimal(fare["base"]), Decimal(fare["tax"])
                ticket_obj.total_amount = ticket_obj.base_fare + ticket_obj.tax_amount

            # Create ticket coupons (one per segment)
            for coupon_num, seg in enumerate(segments, start=1):
                existing_coupon = db.query(AtTicketCoupon).filter(
                    AtTicketCoupon.ticket_id == ticket_obj.id,
                    AtTicketCoupon.coupon_number == coupon_num,
                ).first()

                if not existing_coupon:
                    coupon = AtTicketCoupon(
                        ticket_id         = ticket_obj.id,
                        segment_id        = seg.id,
                        coupon_number     = coupon_num,
                        coupon_status     = 'OPEN',
                        
                        # Legacy fields
                        departure_airport = seg.origin,
                        arrival_airport   = seg.destination,
                        departure_time    = seg.departure_at,
                        carrier           = seg.marketing_carrier or seg.carrier_code,
                        flight_number     = seg.flight_number,
                        fare_basis        = seg.fare_basis,
                        booking_class     = seg.booking_class,
                    )
                    db.add(coupon)

        # ── 7. Update booking status ─────────────────────────────────────
        old_status = booking.status
        booking.status = 'TICKETED'
        booking.issued_at = local_now()

        # ── 8. Create new TICKETING pricing snapshot ─────────────────────
        old_snapshot = db.query(AtPricingSnapshot).filter(
            AtPricingSnapshot.booking_id == booking.id,
            AtPricingSnapshot.is_active == True
        ).first()

        if old_snapshot:
            old_snapshot.is_active = False
            old_snapshot.status = 'SUPERSEDED'

            # The supplier that owns the booking. (Was resolve_supplier(...).provider_id, an attribute no
            # service has - always None - and a needless supplier lookup while logging an issued ticket.)
            supplier_id = booking.supplier_id

            new_snapshot = AtPricingSnapshot(
                booking_id       = booking.id,
                operation        = 'ticketing',       # PricingSnapshotTypeEnum
                source           = supplier_code.split('-')[0].upper() if supplier_code else 'SYSTEM',
                supplier_id      = supplier_id,
                created_by       = str(user_id) if user_id else 'SYSTEM',
                status           = 'ACTIVE',
                version          = old_snapshot.version + 1,
                is_active        = True,
                base_currency    = old_snapshot.base_currency,
                search_currency  = old_snapshot.search_currency,
                conversion_rate  = old_snapshot.conversion_rate,
                supplier_total   = old_snapshot.supplier_total,
                customer_total   = old_snapshot.customer_total,
                commission_total = old_snapshot.commission_total,
                pricing_metadata = {"passenger_fares": fares} if fares else None,
            )
            db.add(new_snapshot)
            db.flush()

            # Copy components to new snapshot
            for comp in old_snapshot.components:
                db.add(AtPricingComponent(
                    pricing_snapshot_id = new_snapshot.id,
                    component_type      = comp.component_type,
                    component_subtype   = comp.component_subtype,
                    scope               = comp.scope,
                    direction           = comp.direction,
                    amount              = comp.amount,
                    original_amount     = comp.original_amount,
                    currency_code       = comp.currency_code,
                    description         = comp.description,
                    is_refundable       = comp.is_refundable,
                    passenger_id        = comp.passenger_id,
                    segment_id          = comp.segment_id,
                    journey_id          = comp.journey_id,
                ))

        # ── 9. Record audit event ────────────────────────────────────────
        db.add(AtAuditEvent(
            booking_id = booking.id,
            event_type = 'TICKET_ISSUED',
            old_value  = old_status,
            new_value  = 'TICKETED',
            details    = {
                "tickets": [t["ticket_number"] for t in parsed_tickets],
                "pnr": request.pnr,
                "validating_carrier": request.validating_carrier,
            },
            actor_type = 'SYSTEM',
        ))

        # Legacy: Status History
        db.add(AtBookingStatusHistory(
            booking_id = booking.id,
            old_status = old_status,
            new_status = 'TICKETED',
            remarks    = "Ticket(s) issued successfully"
        ))

        db.commit()
        return True
    except Exception as exc:
        db.rollback()
        write_log(exc, source="flight.logger.log_ticket", type="error")
        return False
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════════════════
# 4. LOG SUPPLIER CALL
# ═══════════════════════════════════════════════════════════════════════════

def log_supplier_call(
    supplier_code: str,
    endpoint: str,
    request_payload: Any,
    response_payload: Any,
    response_time_ms: int,
    status_code: int,
    booking_id: Optional[int] = None,
    supplier_booking_ref: Optional[str] = None,
    pcc: Optional[str] = None,
    gds_source: Optional[str] = None,
    error_message: Optional[str] = None,
) -> None:
    """
    Logs raw supplier API calls for debugging and auditing.
    All supplier-specific data is isolated here.
    """
    db = next(get_ota_db_session())
    try:
        supplier = db.query(Supplier).filter(Supplier.code == supplier_code).first()
        entry = SupplierTransaction(
            supplier_id          = supplier.id if supplier else None,
            booking_id           = booking_id,
            operation            = endpoint[:50],
            supplier_booking_ref = supplier_booking_ref,
            pcc                  = pcc,
            gds_source           = gds_source,
            http_status_code     = status_code,
            response_time_ms     = response_time_ms,
            error_message        = error_message,
        )
        db.add(entry)
        db.commit()
    except Exception as exc:
        db.rollback()
        write_log(exc, source="flight.logger.log_supplier_call", type="warning")
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════════════════
# 5. UPDATE BOOKING STATUS
# ═══════════════════════════════════════════════════════════════════════════

def update_booking_status(
    booking_id: str,
    new_status: str,
    remarks: Optional[str] = None,
    changed_by: Optional[str] = None
) -> bool:
    """
    Updates booking status and records the change in both
    audit events and legacy status history.
    """
    db = next(get_ota_db_session())
    try:
        booking = db.query(AtBooking).filter(AtBooking.id == booking_id).first()
        if not booking:
            return False

        old_status = booking.status
        booking.status = new_status

        # Audit event
        db.add(AtAuditEvent(
            booking_id = booking.id,
            event_type = 'STATUS_CHANGE',
            old_value  = old_status,
            new_value  = new_status,
            details    = {"remarks": remarks} if remarks else None,
            actor_type = 'USER' if changed_by else 'SYSTEM',
            actor_id   = changed_by,
        ))

        # Legacy status history
        db.add(AtBookingStatusHistory(
            booking_id = booking.id,
            old_status = old_status,
            new_status = new_status,
            remarks    = remarks,
            changed_by = changed_by
        ))

        db.commit()
        return True
    except Exception as exc:
        db.rollback()
        write_log(exc, source="flight.logger.update_booking_status", type="error")
        return False
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════════════════
# Private helpers
# ═══════════════════════════════════════════════════════════════════════════

def _extract_pnrs(response: Any) -> Tuple[Optional[str], Optional[str]]:
    """
    Extracts (gds_pnr, airline_pnr) from supplier response.
    Explicitly handles Travelport and Sabre schemas before generic fallback.
    """
    if not response or not isinstance(response, dict):
        return None, None

    gds_pnr = None
    airline_pnr = None

    # 1. Travelport Check: ReservationResponse -> Reservation -> Receipt
    tp_res = response.get("ReservationResponse", {}).get("Reservation", {})
    if tp_res:
        receipts = tp_res.get("Receipt", [])
        if isinstance(receipts, list):
            for r in receipts:
                if not isinstance(r, dict):
                    continue
                loc = r.get("Confirmation", {}).get("Locator", {})
                if isinstance(loc, dict) and loc.get("value"):
                    val = str(loc.get("value")).strip().upper()
                    src = str(loc.get("source", "")).strip().upper()
                    if src in ("1G", "1V", "1P"):
                        if not gds_pnr:
                            gds_pnr = val
                    elif src:
                        if not airline_pnr:
                            airline_pnr = val

        if not gds_pnr:
            ident_val = tp_res.get("Identifier", {}).get("value")
            if ident_val and isinstance(ident_val, str) and len(ident_val) == 6 and ident_val.isalnum():
                gds_pnr = ident_val.upper()
        if not gds_pnr:
            loc_val = response.get("Locator", {}).get("value")
            if loc_val and isinstance(loc_val, str) and len(loc_val) == 6 and loc_val.isalnum():
                gds_pnr = loc_val.upper()

        if gds_pnr:
            return gds_pnr, airline_pnr

    # 2. Sabre Check: CreatePassengerNameRecordRS -> ItineraryRef -> ID
    sabre_rs = response.get("CreatePassengerNameRecordRS", {})
    if sabre_rs:
        itinerary_ref = sabre_rs.get("ItineraryRef", {})
        if isinstance(itinerary_ref, dict) and itinerary_ref.get("ID"):
            gds_pnr = str(itinerary_ref["ID"]).strip().upper()
            return gds_pnr, airline_pnr

    # 3. Verteil: the airline's PNR, not its longer order id
    if response.get("airOrders"):
        return order_pnr(response), order_pnr(response)

    # 4. Generic Fallback
    fallback_pnr = _find_pnr(response)
    return fallback_pnr, airline_pnr


def _find_pnr(res: Any) -> Optional[str]:
    """
    Recursively search a response dict for a PNR (6-char alnum uppercase).
    STRICTLY ignores passenger name dicts to avoid names leaking as PNR.
    """
    if not res:
        return None

    SKIP_KEYS = {
        "traveler", "travelers", "traveldocument", "personname", "passengers",
        "passenger", "name", "given", "surname", "email", "phone", "telephone",
        "contact", "address", "gender", "birthdate", "docnumber", "givenname", "sur_name"
    }

    if isinstance(res, dict):
        # Specific locator / PNR keys
        for key in ["RecordLocator", "recordLocator", "Record_Locator", "Locator", "locator", "pnr", "PNR", "primary_pnr", "confirmationId", "bookingId", "ItineraryRef"]:
            val = res.get(key)
            if isinstance(val, dict):
                inner_val = val.get("value") or val.get("ID") or val.get("id")
                if inner_val and isinstance(inner_val, str) and len(inner_val.strip()) == 6 and inner_val.strip().isalnum():
                    return inner_val.strip().upper()
            elif isinstance(val, str) and len(val.strip()) == 6 and val.strip().isalnum():
                return val.strip().upper()

        # ID or id key
        for key in ["ID", "id"]:
            val = res.get(key)
            if val and isinstance(val, str) and len(val.strip()) == 6 and val.strip().isalnum() and val.strip().isupper():
                if not any(sk in res for sk in ["passengerTypeCode", "birthDate", "gender", "docNumber"]):
                    return val.strip()

        for k, v in res.items():
            if str(k).lower() in SKIP_KEYS:
                continue
            found = _find_pnr(v)
            if found:
                return found

    elif isinstance(res, list):
        for item in res:
            found = _find_pnr(item)
            if found:
                return found

    return None

def _find_pcc(res: Any) -> Optional[str]:
    """Recursively search for a PCC (Pseudo City Code)."""
    if not res:
        return None
    if isinstance(res, dict):
        for key in ["pcc", "PCC", "PseudoCityCode", "pseudoCityCode"]:
            val = res.get(key)
            if val and isinstance(val, str) and len(val) >= 3:
                return val
        for v in res.values():
            found = _find_pcc(v)
            if found:
                return found
    elif isinstance(res, list):
        for item in res:
            found = _find_pcc(item)
            if found:
                return found
    return None

def _find_ttl(res: Any) -> Optional[datetime.datetime]:
    """The airline's time limit in the booking response, in local time like the back office reads it."""
    now = local_now()
    limits = [in_local_time(d, LOCAL_TZ.utcoffset(now)) for d in find_deadlines(res)]
    return min((limit for limit in limits if limit > now), default=None)


def _extract_ticketing_errors(app_results: Dict) -> List[str]:
    """Extract error messages from Sabre AirTicketRS ApplicationResults."""
    error_details = []
    for section in ["Warning", "Error"]:
        for item in app_results.get(section, []):
            for sys_res in item.get("SystemSpecificResults", []):
                for msg in sys_res.get("Message", []):
                    content = msg.get("content") or msg.get("value")
                    if content:
                        clean_content = content.replace("\x87", "").replace("‡", "").strip()
                        if clean_content and clean_content not in error_details:
                            error_details.append(clean_content)
    return error_details


def _parse_ticket_numbers(response: Dict) -> List[Dict[str, str]]:
    """Extract ticket numbers from a Sabre AirTicketRS response."""
    tickets_data = response.get("AirTicketRS", {}).get("Summary", [])
    if not tickets_data:
        tickets_data = response.get("AirTicketRS", {}).get("TicketDetails", [])

    parsed = []
    if tickets_data:
        for t_data in tickets_data:
            if isinstance(t_data, dict):
                num = t_data.get("TicketNumber") or t_data.get("DocumentNumber") or t_data.get("number")
                pax_name = t_data.get("PassengerName") or ""
                if num:
                    parsed.append({"ticket_number": str(num), "passenger_name": str(pax_name)})
            elif isinstance(t_data, str):
                parsed.append({"ticket_number": t_data, "passenger_name": ""})

    # Fallback: recursive search for ticket numbers
    if not parsed:
        ticket_numbers = []
        def find_tickets(obj):
            if isinstance(obj, dict):
                if "TicketNumber" in obj:
                    ticket_numbers.append(obj["TicketNumber"])
                elif "DocumentNumber" in obj:
                    ticket_numbers.append(obj["DocumentNumber"])
                for v in obj.values():
                    find_tickets(v)
            elif isinstance(obj, list):
                for item in obj:
                    find_tickets(item)
        find_tickets(response)
        for tn in ticket_numbers:
            if tn:
                parsed.append({"ticket_number": str(tn), "passenger_name": ""})

    return parsed


def _match_tickets_to_passengers(
    parsed_tickets: List[Dict[str, str]],
    passengers: List[AtBookingPassenger],
) -> Dict[str, AtBookingPassenger]:
    """Match ticket numbers to passengers by name, falling back to order."""
    def normalize_name(name_str):
        if not name_str:
            return ""
        clean = "".join(c for c in name_str.upper() if c.isalnum())
        for title in ["MR", "MRS", "MS", "MSTR", "MISS", "DR"]:
            if clean.endswith(title):
                clean = clean[:-len(title)]
        return clean

    def is_holder(passenger, name):
        return normalize_name(passenger.last_name) in name and normalize_name(passenger.first_name) in name

    waiting = list(passengers)
    mapping = {}
    # Named tickets first, so a ticket without a name can't take their passenger
    for t in sorted(parsed_tickets, key=lambda ticket: not ticket["passenger_name"]):
        name = normalize_name(t["passenger_name"])
        holder = next((p for p in waiting if name and is_holder(p, name)), waiting[0] if waiting else None)
        if holder:
            waiting.remove(holder)
            mapping[t["ticket_number"]] = holder

    return mapping


# ═══════════════════════════════════════════════════════════════════════════
# 6. POST-BOOKING HELPERS (price reference, ticket status, refunds)
# ═══════════════════════════════════════════════════════════════════════════

def _find_booking(db, pnr: str) -> Optional[AtBooking]:
    return db.query(AtBooking).filter(
        (AtBooking.pnr == pnr) | (AtBooking.primary_pnr == pnr)
    ).order_by(AtBooking.id.desc()).first()


def _booking_pricing(db: Any, booking_id: int) -> Optional[Dict[str, Any]]:
    """The pricing kept on the booking's snapshot (pricing/service.booking_record), if it was priced."""
    snapshot = (db.query(AtPricingSnapshot)
                .filter(AtPricingSnapshot.booking_id == booking_id, AtPricingSnapshot.operation == "booking")
                .order_by(AtPricingSnapshot.id.desc()).first())
    metadata = snapshot.pricing_metadata if snapshot else None
    return metadata.get("pricing") if isinstance(metadata, dict) else None


def _live_segments(segments: List[Any]) -> List[Any]:
    live = [s for s in segments if str(s.segment_status or "").upper() not in ("CANCELLED", "EXCHANGED")
            and str(s.status or "").upper() != "XX"]
    return sorted(live, key=lambda s: (s.departure_at or datetime.datetime.max, s.segment_number or 0))


def _policy_segment(segment: Any) -> Dict[str, Any]:
    return {
        "origin": str(segment.origin or "").upper(), "destination": str(segment.destination or "").upper(),
        "marketing_carrier": segment.marketing_carrier or segment.carrier_code,
        "operating_carrier": segment.operating_carrier, "flight_number": segment.flight_number,
        "booking_class": segment.booking_class, "cabin_class": segment.cabin_class,
        "departure_at": segment.departure_at, "arrival_at": segment.arrival_at,
    }


def _open_flights(db: Any, live_tickets: List[Any], segments: List[Any]) -> Dict[str, List[Dict[str, Any]]]:
    """Ticket number → its flights with an open coupon. A ticket without coupon records is left out: it may cover any."""
    if len(live_tickets) < 2:
        return {}
    flights = {s.id: {"id": s.id, "origin": s.origin, "destination": s.destination, "carrier": s.carrier_code,
                      "flight_number": s.flight_number,
                      "departure_date": s.departure_at.date().isoformat() if s.departure_at else None} for s in segments}
    coupons = db.query(AtTicketCoupon).filter(AtTicketCoupon.ticket_id.in_([t.id for t in live_tickets])).all()
    known = {c.ticket_id for c in coupons}
    return {t.ticket_number: [flights[c.segment_id] for c in coupons if c.ticket_id == t.id and c.segment_id in flights
                              and str(c.coupon_status or "").upper() == "OPEN"]
            for t in live_tickets if t.ticket_number and t.id in known}


def get_booking_snapshot(pnr: str) -> Optional[Dict[str, Any]]:
    """
    Returns what post-booking actions need to know about a PNR from our own records:
    supplier (gds_source), booked supplier fare in BDT, passenger type counts and ticket state.
    None when the PNR is not in our database.
    """
    db = next(get_ota_db_session())
    try:
        booking = _find_booking(db, pnr)
        if not booking:
            return None

        ptc_counts: Dict[str, int] = {}
        for pax in db.query(AtBookingPassenger).filter(AtBookingPassenger.booking_id == booking.id).all():
            code = str(pax.type or pax.passenger_type or "ADT").upper()
            ptc_counts[code] = ptc_counts.get(code, 0) + 1

        tickets = db.query(AtFlightTicket).filter(AtFlightTicket.booking_id == booking.id).all()
        # A REISSUE_PENDING ticket is still a live ticket at the airline (the reissue didn't complete)
        live_statuses = ("ISSUED", "REISSUE_PENDING")
        segments = db.query(AtBookingSegment).filter(AtBookingSegment.booking_id == booking.id).all()
        # Departures are airport-local times: compared in UTC through the airport's time zone
        zones = departures.airport_timezones(db, [s.origin for s in segments])
        unflown = sum(1 for s in segments if s.departure_at
                      and not departures.has_departed(s.departure_at, zones.get(str(s.origin or "").upper()))
                      and str(s.segment_status or "").upper() != "EXCHANGED" and str(s.status or "").upper() != "XX")
        return {
            "booking_id": booking.id,
            "user_id": booking.user_id,
            "agency_id": booking.agency_id,
            "supplier_code": booking.gds_source,
            "supplier_id": booking.supplier_id,       # owner of the booking (post-booking resolution)
            "status": booking.status,
            # Supplier fare (base + taxes) — our fees/discounts are not part of what the airline charges
            "booked_fare_bdt": Decimal(str(booking.base_fare or 0)) + Decimal(str(booking.tax_amount or 0)),
            "passenger_types": [{"Code": c, "Quantity": str(n)} for c, n in ptc_counts.items()],
            "issued_tickets": [t.ticket_number for t in tickets
                               if t.ticket_number and str(t.status or "").upper() in live_statuses],
            # Tickets we know are no longer live — filters stale supplier ticket lists (see operations._live_tickets)
            "inactive_tickets": [t.ticket_number for t in tickets
                                 if t.ticket_number and str(t.status or "").upper() not in live_statuses],
            # Which tickets may be voided, refunded or reissued (ticket_rules, operations.assert_reissuable)
            "ticket_statuses": {t.ticket_number: str(t.status or "").upper() for t in tickets if t.ticket_number},
            # Tickets that came from a reissue (ticket_rules.assert_voidable)
            "reissued_tickets": [t.ticket_number for t in tickets if t.ticket_number and t.original_ticket_id],
            # The flights each live ticket still covers (operations.refuse_shared_flights)
            "open_flights": _open_flights(db, [t for t in tickets if str(t.status or "").upper() in live_statuses], segments),
            "unflown_segments": unflown if segments else None,
            "pay_later_unpaid": _pay_later_unpaid(db, booking.id),
            "pricing": _booking_pricing(db, booking.id),
            # The trip, for the sales policies (flight_policy.service)
            "airline_code": booking.airline_code,
            "segments": [_policy_segment(s) for s in _live_segments(segments)],
        }
    except Exception as exc:
        write_log(exc, source="flight.logger.get_booking_snapshot", type="error")
        return None
    finally:
        db.close()


def ticket_fares(booking_id: int, ticket_numbers: List[str]) -> Dict[str, Decimal]:
    """Ticket number → the fare recorded on it (at_flight_tickets.total_amount). Read only; {} on any error."""
    if not ticket_numbers:
        return {}
    db = next(get_ota_db_session())
    try:
        out: Dict[str, Decimal] = {}
        for number in ticket_numbers:
            row = db.execute(text("SELECT total_amount FROM at_flight_tickets WHERE booking_id = :b AND ticket_number = :t"),
                             {"b": booking_id, "t": str(number)}).fetchone()
            if row is not None and row[0] is not None:
                out[str(number)] = Decimal(str(row[0]))
        return out
    except Exception as exc:
        write_log(exc, source="flight.logger.ticket_fares", type="warning")
        return {}
    finally:
        db.close()


def _pay_later_unpaid(db: Any, booking_id: int) -> Optional[bool]:
    """True when the booking's pay-later ticket is not paid yet (fin_pay_later open / escalated). Read only."""
    try:
        row = db.execute(text("SELECT status FROM fin_pay_later WHERE booking_id = :b"), {"b": booking_id}).fetchone()
    except Exception:
        return None
    return bool(row) and str(row[0] or "").lower() in ("open", "escalated")


def to_bdt(amount: Any, currency: Optional[str]) -> Decimal:
    """Converts a supplier amount to BDT using the active rate from the currencies table."""
    currency = (currency or DEFAULT_CURRENCY).upper()
    if currency == DEFAULT_CURRENCY:
        return convert_to_bdt(amount, currency)
    db = next(get_ota_db_session())
    try:
        return convert_to_bdt(amount, currency, _get_conversion_rate(db, currency))
    finally:
        db.close()


def cancel_flights(db: Any, booking_id: int) -> None:
    """The seats are gone: every flight still on the booking shows as cancelled (reissued ones stay EXCHANGED)."""
    for segment in db.query(AtBookingSegment).filter(AtBookingSegment.booking_id == booking_id).all():
        if str(segment.segment_status or "").upper() != "EXCHANGED":
            segment.segment_status = "CANCELLED"     # not status XX: that hides the flight on invoices


def log_ticket_status_change(
    pnr: str,
    ticket_numbers: List[str],
    new_status: str,
    action: str,
    details: Optional[Dict[str, Any]] = None,
    user_id: Optional[str] = None,
    booking_status: Optional[str] = None,
) -> bool:
    """
    Marks tickets VOIDED / REFUNDED / EXCHANGED (and optionally the booking status) and records
    an audit event. Returns True when saved.
    """
    db = next(get_ota_db_session())
    try:
        booking = _find_booking(db, pnr)
        if not booking:
            write_log(f"[{action}] Booking not found for PNR {pnr}", source="flight.logger", type="warning")
            return False

        now = local_now()
        tickets = db.query(AtFlightTicket).filter(
            AtFlightTicket.booking_id == booking.id,
            AtFlightTicket.ticket_number.in_(ticket_numbers),
        ).all() if ticket_numbers else []
        for ticket in tickets:
            ticket.status = new_status
            ticket.ticket_status = new_status
            if new_status == "VOIDED":
                ticket.voided_at = now
            elif new_status == "EXCHANGED":
                ticket.exchanged_at = now

        if action == "CANCEL":
            cancel_flights(db, booking.id)

        old_status = booking.status
        if booking_status and booking_status != old_status:
            booking.status = booking_status
            booking.booking_status = booking_status
            db.add(AtBookingStatusHistory(
                booking_id=booking.id, old_status=old_status, new_status=booking_status,
                remarks=f"{action} via API",
            ))

        db.add(AtAuditEvent(
            booking_id=booking.id,
            event_type=action,
            old_value=old_status,
            new_value=booking_status or old_status,
            details={"pnr": pnr, "tickets": ticket_numbers, **(details or {})},
            actor_type="USER" if user_id else "SYSTEM",
            actor_id=str(user_id) if user_id else None,
        ))
        db.commit()
        return True
    except Exception as exc:
        db.rollback()
        write_log(exc, source=f"flight.logger.{action}", type="error")
        return False
    finally:
        db.close()


def sync_coupon_statuses(pnr: str, tickets: List[Dict[str, Any]]) -> int:
    """
    Puts the supplier's coupon statuses on our records: an OPEN coupon the supplier no longer shows as open
    (used, checked in, …) takes the supplier's status. Never reopens a coupon and never touches one that is
    already closed here (EXCHANGED, …). `tickets` is svc.ticket_status()["tickets"]. Returns coupons changed.
    """
    closed_by_ticket = {}
    for t in tickets or []:
        closed = [c for c in (t.get("coupons") or []) if not c.get("open") and c.get("status")]
        if closed:
            closed_by_ticket[str(t.get("ticket_number"))] = closed
    if not closed_by_ticket:
        return 0            # nothing to copy: no database work
    db = next(get_ota_db_session())
    try:
        booking = _find_booking(db, pnr)
        if not booking:
            return 0
        changed = 0
        for number, closed in closed_by_ticket.items():
            t = {"ticket_number": number}
            row = db.query(AtFlightTicket).filter(AtFlightTicket.booking_id == booking.id,
                                                  AtFlightTicket.ticket_number == str(t.get("ticket_number"))).first()
            for coupon in (row.coupons if row else []):
                if str(coupon.coupon_status or "").upper() != "OPEN":
                    continue
                day = coupon.departure_time.date().isoformat() if coupon.departure_time else None
                hit = next((c for c in closed
                            if str(c.get("origin") or "").upper() == str(coupon.departure_airport or "").upper()
                            and str(c.get("destination") or "").upper() == str(coupon.arrival_airport or "").upper()
                            and str(c.get("flight_number") or "").lstrip("0") == str(coupon.flight_number or "").lstrip("0")
                            and (not day or str(c.get("departure_date") or "")[:10] == day)), None)
                if hit:
                    coupon.coupon_status = str(hit["status"])[:20]
                    changed += 1
        if changed:
            db.commit()
        return changed
    except Exception as exc:
        db.rollback()
        write_log(exc, source="flight.logger.sync_coupon_statuses", type="error")
        return 0
    finally:
        db.close()


def log_reissue(
    pnr: str,
    old_ticket_numbers: List[str],
    new_tickets: List[Dict[str, Any]],
    new_segments: List[Dict[str, Any]],
    amount: Any,
    currency: Optional[str],
    supplier_reference: Optional[Any] = None,
    user_id: Optional[str] = None,
    replaced_segments: Optional[List[Dict[str, Any]]] = None,
    out: Optional[Dict[str, Any]] = None,
    breakdown: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Records a completed exchange (reissue). The engine is the only writer of these rows:
    `breakdown` is the supplier quote's own split of `amount` (fare_difference, change_fee / penalty,
    tax_difference — whichever it stated); it is shared per ticket like the amount. Nothing is derived here.
      - old tickets → EXCHANGED, their open coupons → EXCHANGED
      - the replaced unflown segments → EXCHANGED (status XX) — all unflown ones when `replaced_segments`
        is not given (whole-itinerary exchange); kept flights stay; the new flights are added as segments
      - one new ISSUED ticket per passenger (original_ticket_id → the ticket it replaces) with coupons for
        the kept and the new flights
      - an AtFlightReissue row per old → new pair, an audit event with the amount collected, and the
        booking status REISSUED (with a status history row)
    `new_tickets` items: {"TicketNumber": ..., "PassengerName": ...}. `out`, when given, receives
    "tickets": [{original_ticket_number, new_ticket_number, passenger_id}]. Returns True when saved.
    """
    db = next(get_ota_db_session())
    try:
        booking = _find_booking(db, pnr)
        if not booking:
            write_log(f"[REISSUE] Booking not found for PNR {pnr}", source="flight.logger", type="warning")
            return False

        now = local_now()
        actor = int(user_id) if user_id and str(user_id).isdigit() else None

        # ── Old tickets and their open coupons ───────────────────────────
        old_rows = db.query(AtFlightTicket).filter(
            AtFlightTicket.booking_id == booking.id,
            AtFlightTicket.ticket_number.in_(old_ticket_numbers),
        ).all() if old_ticket_numbers else []
        for t in old_rows:
            t.status = t.ticket_status = "EXCHANGED"
            t.exchanged_at = now
            for c in t.coupons:
                if c.coupon_status == "OPEN":
                    c.coupon_status = "EXCHANGED"

        # ── Itinerary: retire unflown segments, add the new flights ──────
        existing = db.query(AtBookingSegment).filter(AtBookingSegment.booking_id == booking.id).all()
        # Airport-local departures vs now, in UTC (same rule as get_booking_snapshot's unflown count)
        zones = departures.airport_timezones(db, [s.origin for s in existing])
        kept_segments = []
        for seg in existing:
            if not (seg.departure_at and not departures.has_departed(seg.departure_at, zones.get(str(seg.origin or "").upper()))
                    and seg.segment_status != "EXCHANGED"):
                continue
            if replaced_segments and not exchange_segments.any_match(
                    replaced_segments, origin=seg.origin, destination=seg.destination,
                    departure_date=seg.departure_at.date().isoformat(), carrier=seg.carrier_code,
                    flight_number=seg.flight_number):
                kept_segments.append(seg)       # segment-wise exchange: this flight stays on the new ticket
                continue
            seg.segment_status = "EXCHANGED"
            seg.status = "XX"
        journey_offset = max((j.journey_sequence or 0 for j in db.query(AtBookingJourney).filter(
            AtBookingJourney.booking_id == booking.id).all()), default=0)
        segment_offset = max((s.segment_number or 0 for s in existing), default=0)
        added_segments = _insert_journeys(db, booking.id, _build_journeys(new_segments or []),
                                          journey_offset=journey_offset, segment_offset=segment_offset)
        coupon_segments = sorted(kept_segments + list(added_segments),
                                 key=lambda s: s.departure_at or datetime.datetime.max)

        # ── New tickets, paired with the ticket each one replaces ────────
        parsed = [{"ticket_number": str(t.get("TicketNumber")), "passenger_name": t.get("PassengerName") or ""}
                  for t in new_tickets if t.get("TicketNumber")]
        if len(parsed) == 1 and len(old_rows) == 1:
            pairs = [(parsed[0]["ticket_number"], old_rows[0])]
        else:
            by_pax = {t.passenger_id: t for t in old_rows if t.passenger_id}
            pax = [p for p in db.query(AtBookingPassenger).filter(
                AtBookingPassenger.booking_id == booking.id).order_by(AtBookingPassenger.id).all() if p.id in by_pax]
            mapping = _match_tickets_to_passengers(parsed, pax)
            pairs = [(p["ticket_number"], by_pax.get(mapping[p["ticket_number"]].id) if p["ticket_number"] in mapping else None)
                     for p in parsed]
            # Anything still unpaired takes the remaining old tickets in order
            spare = [t for t in old_rows if t not in {o for _, o in pairs if o}]
            pairs = [(n, o or (spare.pop(0) if spare else None)) for n, o in pairs]

        # The backoffice schema requires the passenger and the replaced ticket on every row
        unpaired = [n for n, o in pairs if not (o and o.passenger_id)]
        if unpaired:
            write_log(f"[REISSUE] PNR {pnr}: no replaced ticket / passenger found for new tickets {unpaired}; "
                      f"they are listed in the audit event only", source="flight.logger", type="warning")
        pairs = [(n, o) for n, o in pairs if o and o.passenger_id]
        def _per_ticket(value: Any) -> Decimal:
            try:
                return (Decimal(str(value or 0)) / len(pairs)).quantize(Decimal("0.01")) if pairs else Decimal("0")
            except ArithmeticError:
                return Decimal("0")       # not a number: the supplier didn't state it

        share = _per_ticket(amount)
        parts = breakdown if isinstance(breakdown, dict) else {}
        fare_share = _per_ticket(parts.get("fare_difference"))
        penalty_share = _per_ticket(parts.get("change_fee") or parts.get("penalty"))
        tax_share = _per_ticket(parts.get("tax_difference"))

        new_numbers = []
        for number, old in pairs:
            if db.query(AtFlightTicket).filter(AtFlightTicket.ticket_number == number).first():
                continue   # already recorded (retried confirm)
            ticket = AtFlightTicket(
                booking_id         = booking.id,
                passenger_id       = old.passenger_id,
                ticket_number      = number,
                pnr                = pnr,
                validating_carrier = old.validating_carrier,
                status             = "ISSUED",
                ticket_status      = "ISSUED",
                original_ticket_id = old.id,
                base_fare          = old.base_fare,      # keeps each passenger's share for a later reissue
                tax_amount         = old.tax_amount,
                total_amount       = old.total_amount,
                issued_at          = now,
                created_by         = actor,
            )
            db.add(ticket)
            db.flush()
            new_numbers.append(number)
            for coupon_num, seg in enumerate(coupon_segments, start=1):
                db.add(AtTicketCoupon(
                    ticket_id         = ticket.id,
                    segment_id        = seg.id,
                    coupon_number     = coupon_num,
                    coupon_status     = "OPEN",
                    departure_airport = seg.origin,
                    arrival_airport   = seg.destination,
                    departure_time    = seg.departure_at,
                    carrier           = seg.marketing_carrier or seg.carrier_code,
                    flight_number     = seg.flight_number,
                    fare_basis        = seg.fare_basis,
                    booking_class     = seg.booking_class,
                ))
            db.add(AtFlightReissue(
                booking_id             = booking.id,
                original_ticket_id     = old.id,
                new_ticket_id          = ticket.id,
                original_ticket_number = old.ticket_number,
                new_ticket_number      = number,
                new_segments           = new_segments or None,
                fare_difference        = fare_share,
                penalty_amount         = penalty_share,
                tax_difference         = tax_share,
                total_payable          = share,
                currency               = (currency or DEFAULT_CURRENCY).upper()[:3],
                status                 = "completed",
                supplier_reference     = str(supplier_reference) if supplier_reference else None,
                actioned_by            = actor,
                processed_at           = now,
            ))

        if not new_numbers and parsed:
            write_log(f"[REISSUE] New tickets for PNR {pnr} were already recorded", source="flight.logger", type="info")
        elif not parsed:
            write_log(f"[REISSUE] Supplier returned no new ticket numbers for PNR {pnr}", source="flight.logger", type="warning")

        db.add(AtAuditEvent(
            booking_id=booking.id,
            event_type="REISSUE",
            old_value=",".join(old_ticket_numbers),
            new_value=",".join(t["ticket_number"] for t in parsed),
            details={"pnr": pnr, "old_tickets": old_ticket_numbers, "new_tickets": [t["ticket_number"] for t in parsed],
                     "amount_collected": str(amount), "currency": currency,
                     "supplier_reference": str(supplier_reference) if supplier_reference else None},
            actor_type="USER" if user_id else "SYSTEM",
            actor_id=str(user_id) if user_id else None,
        ))
        old_status = booking.status
        # REISSUED only when every live ticket has been through a reissue. A partial exchange (one
        # passenger of several) keeps the booking status; each ticket shows its own (EXCHANGED / ISSUED).
        db.flush()
        replaced_ids = {o.id for _, o in pairs}
        untouched = [t for t in db.query(AtFlightTicket).filter(AtFlightTicket.booking_id == booking.id).all()
                     if str(t.status or "").upper() in ("ISSUED", "REISSUE_PENDING")
                     and not t.original_ticket_id and t.id not in replaced_ids]
        if pairs and not untouched:
            booking.status = "REISSUED"
            if hasattr(booking, "booking_status"):
                booking.booking_status = "REISSUED"
        db.add(AtBookingStatusHistory(
            booking_id=booking.id, old_status=old_status, new_status=booking.status,
            remarks=f"Reissued {', '.join(old_ticket_numbers)} → {', '.join(t['ticket_number'] for t in parsed) or 'n/a'} "
                    f"(collected {currency} {amount})",
        ))
        db.commit()
        if out is not None:
            out["tickets"] = [{"original_ticket_number": o.ticket_number, "new_ticket_number": n,
                               "passenger_id": o.passenger_id} for n, o in pairs]
        return True
    except Exception as exc:
        db.rollback()
        write_log(exc, source="flight.logger.log_reissue", type="error")
        return False
    finally:
        db.close()


def log_refund(
    pnr: str,
    ticket_numbers: List[str],
    amount: Any,
    penalty: Any,
    currency: Optional[str],
    supplier_reference: Optional[str] = None,
    reason: Optional[str] = None,
    user_id: Optional[str] = None,
    booking_status: Optional[str] = None,
) -> bool:
    """Creates the refund record (amounts stored in BDT), marks the tickets REFUNDED and sets the booking's status."""
    db = next(get_ota_db_session())
    try:
        booking = _find_booking(db, pnr)
        if not booking:
            write_log(f"[REFUND] Booking not found for PNR {pnr}", source="flight.logger", type="warning")
            return False

        rate = _get_conversion_rate(db, (currency or DEFAULT_CURRENCY).upper())
        refund = AtRefund(
            booking_id=booking.id,
            type="refund",
            refund_type="VOLUNTARY",
            status="COMPLETED",
            supplier_reference=supplier_reference,
            reason=reason,
            remarks=f"Supplier refund {currency} {amount} (penalty {penalty})",
            actioned_by=int(user_id) if user_id and str(user_id).isdigit() else None,
            completed_at=local_now(),
            pcc=booking.pcc,
        )
        db.add(refund)
        db.flush()

        tickets = db.query(AtFlightTicket).filter(
            AtFlightTicket.booking_id == booking.id,
            AtFlightTicket.ticket_number.in_(ticket_numbers),
        ).all()
        # Each ticket's part follows its own fare: an infant's ticket gets an infant's part
        fares = [Decimal(str(t.total_amount or 0)) for t in tickets]
        weights = fares if fares and all(f > 0 for f in fares) else [Decimal(1)] * (len(tickets) or 1)
        amount_bdt = convert_to_bdt(amount, currency or DEFAULT_CURRENCY, rate)
        penalty_bdt = convert_to_bdt(penalty, currency or DEFAULT_CURRENCY, rate)
        parts = zip(tickets or [None], split(q4(amount_bdt), weights), split(q4(penalty_bdt), weights))
        for ticket, ticket_amount, ticket_penalty in parts:
            db.add(AtRefundItem(
                refund_id=refund.id,
                ticket_id=ticket.id if ticket else None,
                refund_amount=ticket_amount,
                penalty_amount=ticket_penalty,
            ))
            if ticket:
                ticket.status = "REFUNDED"
                ticket.ticket_status = "REFUNDED"

        old_status = booking.status
        if booking_status and booking_status != old_status:
            booking.status = booking_status
            booking.booking_status = booking_status
            db.add(AtBookingStatusHistory(booking_id=booking.id, old_status=old_status, new_status=booking_status,
                                          remarks="REFUND via API"))

        db.add(AtAuditEvent(
            booking_id=booking.id,
            event_type="REFUND",
            new_value="REFUNDED",
            details={"pnr": pnr, "tickets": ticket_numbers, "amount": str(amount),
                     "penalty": str(penalty), "currency": currency},
            actor_type="USER" if user_id else "SYSTEM",
            actor_id=str(user_id) if user_id else None,
        ))
        db.commit()
        return True
    except Exception as exc:
        db.rollback()
        write_log(exc, source="flight.logger.log_refund", type="error")
        return False
    finally:
        db.close()
