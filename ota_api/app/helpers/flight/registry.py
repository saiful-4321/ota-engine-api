"""
app/helpers/flight/registry.py

Supplier registry mapping `integration_provider` → service class.

Resolution flow:
  1. `resolve_supplier(supplier_code, service)`:
       - Takes the unique `suppliers.code` DB key (e.g. 'SABRE-BD-DAC').
       - Loads its SupplierConfig from DB/cache (credentials, PCC, endpoints, etc.).
       - Finds the matching service class via `integration_provider` (e.g. 'sabre' → SabreFlightService).
       - Instantiates the service class with the SupplierConfig.

  2. `get_active_flight_suppliers(service)`:
       - Queries all active supplier instances for a service from DB.
       - Returns dict of { supplier_code: service_instance } for all active suppliers.
       - Use this to fan-out search to all active suppliers simultaneously.
"""

import logging
from typing import Any, Dict, List, Optional

from app.services.sabre_service import SabreFlightService
from app.services.supplier_config_service import SupplierConfigService, SupplierConfig, SupplierUnavailableError
# from app.services.amadeus_service import AmadeusFlightService    # ← future
from app.services.travelport_service import TravelportFlightService
from app.services.verteil_service import VerteilFlightService

# Maps `integration_provider` value → service class
INTEGRATION_REGISTRY: Dict[str, Any] = {
    "sabre":      SabreFlightService,
    # "amadeus":    AmadeusFlightService,
    "travelport": TravelportFlightService,
    "verteil":    VerteilFlightService,
    # "flyhub":     FlyhubFlightService,
}

# Default supplier key to use when no supplier is specified
DEFAULT_SUPPLIER = "sabre"

# Search-only alias: fan out to every active supplier of every provider
ALL_SUPPLIERS = "all"

logger = logging.getLogger(__name__)


def is_provider_key(ident: str) -> bool:
    """True for a provider key ('sabre', 'travelport'), False for a specific supplier code."""
    return str(ident or "").strip().lower() in INTEGRATION_REGISTRY


def _instantiate(supplier_config: SupplierConfig, ident: Any) -> Any:
    """Service object for a config - refused when the provider has no integration or credentials are blank."""
    provider = supplier_config.integration_provider or str(ident or "").lower().split("-")[0]
    service_cls = INTEGRATION_REGISTRY.get(provider)

    if not service_cls:
        supported = ", ".join(INTEGRATION_REGISTRY.keys())
        raise ValueError(
            f"No service implementation for integration_provider='{provider}' "
            f"(supplier='{ident}'). Supported providers: {supported}. "
            f"Is the service class registered in INTEGRATION_REGISTRY?"
        )

    missing = supplier_config.missing_credentials()
    if missing:
        # Names only, never values. No call is ever made with blank credentials.
        raise SupplierUnavailableError(
            f"Supplier '{supplier_config.supplier_code}' is not configured: missing {', '.join(missing)}."
        )

    return service_cls(config=supplier_config)


def resolve_supplier(supplier_code: str = DEFAULT_SUPPLIER, service: str = "flight") -> Any:
    """
    SHOPPING resolution (search, price, book, pre-booking seat map / baggage / fare rules):
    an Active, not deleted supplier whose service link is ON, by provider key ('sabre') or code
    ('SABRE-BD-DAC'). Raises SupplierUnavailableError (HTTP 502) otherwise, ValueError for a
    provider without integration.
    """
    supplier_config: SupplierConfig = SupplierConfigService.get_supplier_config(
        supplier_code=supplier_code,
        service=service
    )
    return _instantiate(supplier_config, supplier_code)


def resolve_booking_supplier(supplier_code: Optional[str] = None, supplier_id: Optional[int] = None,
                             service: str = "flight", for_sale: bool = False, system_job: bool = False) -> Any:
    """
    POST-BOOKING resolution: the supplier that owns an existing booking, whatever its Active /
    link / soft-delete state (retrieve, ticket, void, refund, exchange, cancel, queue, pay-later
    deadline, hold expiry). Blocked only by post_booking_status = 'Inactive' or blank credentials.
    for_sale=True   (issuing a ticket on a held PNR = a new sale, PM-R3-2): the owner must also be
                    usable for shopping (Active, not deleted, service link ON).
    system_job=True (pay-later deadline, hold expiry; PM-R3-4): runs even when post_booking_status is
                    'Inactive'. Blank credentials are refused in every case.
    """
    supplier_config = SupplierConfigService.get_booking_supplier_config(
        supplier_code=supplier_code, supplier_id=supplier_id, service=service,
        for_sale=for_sale, system_job=system_job,
    )
    return _instantiate(supplier_config, supplier_code or supplier_id)


def get_active_flight_suppliers(service: str = "flight", provider: str = None) -> Dict[str, Any]:
    """
    Load ALL active supplier instances for a service and return instantiated service objects.

    Suppliers are considered active if:
      - `suppliers.is_active = 1` AND `suppliers.status = 'Active'` AND not soft-deleted
      - AND the matching `supplier_service_links.status = 1` for the given service

    Returns:
        Dict mapping supplier_code → service instance.
        e.g. {'SABRE-BD-DAC': SabreFlightService(...), 'SABRE-SYL-XYZ': SabreFlightService(...)}

    Suppliers with unregistered integration_providers or blank credentials are skipped with a
    warning log. Pass `provider` (e.g. 'travelport') to keep only that provider's suppliers.
    """
    active_configs: List[SupplierConfig] = SupplierConfigService.get_active_suppliers(service=service)
    provider = str(provider or "").strip().lower() or None

    result: Dict[str, Any] = {}
    for cfg in active_configs:
        if provider and cfg.integration_provider != provider:
            continue
        try:
            result[cfg.supplier_code] = _instantiate(cfg, cfg.supplier_code)
        except Exception as exc:
            logger.warning(f"Skipping supplier '{cfg.supplier_code}': {exc}")

    return result


def _segment_supplier(request: Any) -> Optional[str]:
    segments = getattr(request, "flight_segments", None) or []
    if getattr(request, "flight_segment", None):
        segments = [request.flight_segment]
    if segments and isinstance(segments[0], dict):
        return segments[0].get("supplier_code") or segments[0].get("supplier")
    return None


def resolve_request_service(request: Any, query_supplier: Optional[str] = None,
                            snapshot: Optional[Dict[str, Any]] = None,
                            post_booking: bool = False, for_sale: bool = False,
                            system_job: bool = False) -> Any:
    """
    Picks the supplier service for an API request.

    post_booking=True (work on an existing PNR): when our records hold the booking (`snapshot`),
    its owning supplier is used in POST-BOOKING mode, whatever the request names. A PNR we have no
    record of gets no owner privilege and falls through to shopping resolution below.

    Shopping (and unknown PNRs), most specific first:
      1. an explicit supplier code (body `supplier`, then `?supplier=`)
      2. the supplier that created the booking (`snapshot`)
      3. the supplier code tagged on the flight segments by /search
      4. a provider key from body/query, else the default provider
    """
    explicit = [s for s in (getattr(request, "supplier", None), query_supplier) if s]
    if post_booking and snapshot and (snapshot.get("supplier_code") or snapshot.get("supplier_id")):
        owner = snapshot.get("supplier_code")
        for s in explicit:
            if not is_provider_key(s) and owner and str(s).strip().lower() != str(owner).strip().lower():
                logger.warning(f"Request names supplier '{s}' but the booking belongs to '{owner}'; using the owner.")
        return resolve_booking_supplier(owner, snapshot.get("supplier_id"), for_sale=for_sale, system_job=system_job)
    for s in explicit:
        if not is_provider_key(s):
            return resolve_supplier(s)
    if snapshot and snapshot.get("supplier_code"):
        return resolve_supplier(snapshot["supplier_code"])
    seg_sup = _segment_supplier(request)
    if seg_sup:
        return resolve_supplier(seg_sup)
    return resolve_supplier(explicit[0] if explicit else DEFAULT_SUPPLIER)
