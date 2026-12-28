import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Dict, Any, Optional, List

from sqlalchemy import func
from sqlalchemy.orm import Session
from databases.database import OtaDbSession
from app.models.otadb.Supplier import Supplier
from app.models.otadb.SupplierConfiguration import SupplierConfiguration
from app.models.otadb.SupplierServiceLink import SupplierServiceLink
from app.models.otadb.SupplierApiToken import SupplierApiToken  # noqa: F401  registers Supplier.api_tokens' target
from app.utils.redis_utils import redis_helper
from app.utils.flight.errors import SupplierError
from app.services.supplier_endpoints import get_endpoints, normalize_environment

logger = logging.getLogger(__name__)


class SupplierUnavailableError(SupplierError):
    """No ACTIVE supplier matches (missing, inactive, soft-deleted, service off) or the DB failed.
    A SupplierError, so API endpoints answer 502 with this message and nothing is sent to the GDS."""


@dataclass
class SupplierConfig:
    supplier_id: int
    supplier_uuid: str
    supplier_name: str
    supplier_code: str                          # Unique instance code e.g. 'SABRE-BD-DAC'
    integration_provider: str                   # Engine key e.g. 'sabre', 'amadeus'
    supplier_type: str = "GDS"
    service: str = "flight"
    environment: str = "sandbox"                # 'sandbox' | 'production' (suppliers.environment)
    # Resolved from the engine's endpoint registry (supplier_endpoints.py) by provider + environment.
    # Never read from the database; pass it only to pin URLs explicitly (e.g. in tests).
    endpoints: Dict[str, Any] = field(default_factory=dict)
    credentials: Dict[str, Any] = field(default_factory=dict)
    settings: Dict[str, Any] = field(default_factory=dict)
    raw_config: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.integration_provider = str(self.integration_provider or "").lower().strip()
        self.environment = normalize_environment(self.environment)
        if not self.endpoints:
            self.endpoints = get_endpoints(self.integration_provider, self.environment)

    @property
    def base_url(self) -> str:
        return str(self.endpoints.get("base_url") or "").rstrip("/")

    @property
    def auth_url(self) -> str:
        return str(self.endpoints.get("auth_url") or "").rstrip("/")


    @property
    def client_id(self) -> str:
        return str(
            self.credentials.get("client_id")
            or self.credentials.get("api_key")
            or self.credentials.get("app_key")
            or ""
        ).strip()


    @property
    def client_secret(self) -> str:
        return str(
            self.credentials.get("client_secret")
            or self.credentials.get("api_secret")
            or self.credentials.get("app_secret")
            or ""
        ).strip()


    @property
    def auth_secret(self) -> Optional[str]:
        asec = self.credentials.get("auth_secret")
        return str(asec).strip() if asec else None


    @property
    def username(self) -> str:
        return str(
            self.credentials.get("username")
            or self.credentials.get("api_user")
            or ""
        ).strip()


    @property
    def password(self) -> str:
        return str(
            self.credentials.get("password")
            or self.credentials.get("api_pass")
            or ""
        ).strip()


    @property
    def pcc(self) -> str:
        return str(
            self.credentials.get("pcc")
            or self.credentials.get("office_id")
            or ""
        ).strip().upper()

    @property
    def access_group(self) -> str:
        """Travelport+ access group (sent as XAUTH_TRAVELPORT_ACCESSGROUP)."""
        return str(self.credentials.get("access_group") or "").strip()

    def token_fingerprint(self) -> str:
        """
        Short, non-reversible id of what a supplier token is issued for: environment, URLs and the
        non-secret identity (client id, EPR/username, PCC, access group). Token cache keys include it,
        so switching sandbox/production or changing the client/EPR/PCC never reuses an old token.
        Secrets (client_secret, password, auth_secret) are deliberately left out.
        """
        parts = (self.integration_provider, self.environment, self.base_url, self.auth_url,
                 self.client_id, self.username, self.pcc, self.access_group)
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]

    def missing_credentials(self) -> List[str]:
        """
        Credentials this provider's integration cannot work without that are blank (names only).
        The engine never calls a supplier while this list is not empty.
        """
        missing = []
        if self.integration_provider == "sabre":
            if not self.auth_secret and not (self.client_id and self.client_secret):
                missing.append("client_id/client_secret (or auth_secret)")
            missing += [k for k in ("username", "password", "pcc") if not getattr(self, k)]
        elif self.integration_provider == "travelport":
            missing += [k for k in ("client_id", "client_secret", "username", "password") if not getattr(self, k)]
            if not self.access_group and not self.pcc:
                missing.append("access_group (or pcc)")
        elif self.integration_provider == "verteil":
            missing += [k for k in ("username", "password") if not getattr(self, k)]
        if not self.base_url:
            missing.append("base_url (no endpoint for this provider/environment)")
        return missing


    @property
    def lniata(self) -> str:
        return str(
            self.credentials.get("lniata")
            or self.credentials.get("printer_id")
            or ""
        ).strip()


    @property
    def token_expiry_days(self) -> int:
        try:
            days = int(self.credentials.get("token_expiry_days") or 7)
        except (ValueError, TypeError):
            return 7
        return days if days > 0 else 7


    @property
    def currency(self) -> str:
        return self.settings.get("currency", "BDT")

    @property
    def station_code(self) -> str:
        return self.settings.get("station_code", "DAC")

    @property
    def country_code(self) -> str:
        return self.settings.get("country_code", "BD")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "supplier_id": self.supplier_id,
            "supplier_uuid": self.supplier_uuid,
            "supplier_name": self.supplier_name,
            "supplier_code": self.supplier_code,
            "integration_provider": self.integration_provider,
            "supplier_type": self.supplier_type,
            "service": self.service,
            "environment": self.environment,
            "endpoints": self.endpoints,
            "credentials": self.credentials,
            "settings": self.settings,
            "raw_config": self.raw_config
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SupplierConfig":
        # `endpoints` is deliberately not restored: it is re-resolved from the registry, so a cached
        # entry never carries stale URLs (older entries held supplier_configurations.api_endpoints)
        # and URL overrides apply at once. An entry without `environment` loads as sandbox;
        # get_supplier_config treats such entries as a cache miss and reloads from the database.
        return cls(
            supplier_id=data.get("supplier_id", 0),
            supplier_uuid=data.get("supplier_uuid", ""),
            supplier_name=data.get("supplier_name", ""),
            supplier_code=data.get("supplier_code", ""),
            integration_provider=data.get("integration_provider", ""),
            supplier_type=data.get("supplier_type", "GDS"),
            service=data.get("service", "flight"),
            environment=data.get("environment") or "sandbox",
            credentials=data.get("credentials", {}),
            settings=data.get("settings", {}),
            raw_config=data.get("raw_config", {})
        )


class SupplierConfigService:
    CACHE_PREFIX = "supplier_config"
    ACTIVE_SUPPLIERS_CACHE_KEY = "supplier_config:active_list:{service}"
    CACHE_TTL_MINUTES = 5

    @classmethod
    def _build_config_from_row(
        cls,
        supplier: Supplier,
        config_row: Optional[SupplierConfiguration],
        link: Optional[SupplierServiceLink],
        service_key: str
    ) -> SupplierConfig:
        def _parse_json(val):
            if isinstance(val, dict):
                return val
            if val:
                try:
                    return json.loads(val)
                except Exception:
                    pass
            return {}

        credentials = {}
        settings = {}
        raw_config = {}

        if config_row:
            credentials  = _parse_json(config_row.api_credentials)
            settings     = _parse_json(config_row.api_settings)
            raw_config   = {
                "hold_option":        config_row.hold_option,
                "hold_time_limit":    config_row.hold_time_limit,
                "can_book":           config_row.can_book,
                "status_search_book": config_row.status_search_book,
                "default_airlines":   config_row.default_airlines,
                "city_name":          config_row.city_name,
                "state_code":         config_row.state_code,
            }

        # Apply service-link credential override (plain JSON — not Laravel-encrypted)
        if link and link.credentials_override:
            try:
                override_data = json.loads(link.credentials_override)
                if isinstance(override_data, dict):
                    credentials.update(override_data)
            except Exception:
                pass   # Silently ignore encrypted / non-JSON overrides

        return SupplierConfig(
            supplier_id=supplier.id,
            supplier_uuid=supplier.uuid,
            supplier_name=supplier.name,
            supplier_code=supplier.code,
            integration_provider=(supplier.integration_provider or "").lower().strip(),
            supplier_type=supplier.supplier_type or "GDS",
            service=service_key,
            environment=normalize_environment(getattr(supplier, "environment", None)),
            credentials=credentials,
            settings=settings,
            raw_config=raw_config
        )

    # ── Public API ────────────────────────────────────────────────────────────

    @classmethod
    def _active_filters(cls):
        """A supplier the engine may call: Active, enabled and not soft-deleted by the back office."""
        return (
            Supplier.is_active == 1,
            Supplier.status == "Active",
            Supplier.deleted_at.is_(None),
        )

    @classmethod
    def get_supplier_config(
        cls,
        supplier_code: str = "sabre",
        service: str = "flight",
        db: Optional[Session] = None,
        use_cache: bool = True
    ) -> SupplierConfig:
        """
        SHOPPING resolution (search, price, book, pre-booking ancillaries): one supplier that is
        Active, enabled, not soft-deleted and has its `service` link ON - by code ('SABRE-BD-DAC')
        or provider key ('sabre'). Raises SupplierUnavailableError when none matches or the database
        cannot be read: the engine never calls a supplier with a blank/guessed configuration.
        Post-booking work on an existing PNR uses get_booking_supplier_config instead.
        """
        ident = str(supplier_code or "sabre").strip()
        service_key = service.lower().strip()
        cache_key = f"{cls.CACHE_PREFIX}:{ident.lower()}:{service_key}"

        # 1. Try Redis cache
        if use_cache:
            try:
                cached_json = redis_helper.get_data(cache_key)
                if cached_json:
                    data = json.loads(cached_json) if isinstance(cached_json, str) else cached_json
                    if isinstance(data, dict) and data.get("environment") and data.get("supplier_id"):
                        return SupplierConfig.from_dict(data)
                    # Entry cached before `environment` existed: fall through and reload from the DB.
            except Exception as e:
                logger.warning(f"Redis cache miss/error for {cache_key}: {e}")

        # 2. Query database
        should_close = db is None
        try:
            if db is None:
                db = OtaDbSession()
            active = cls._active_filters()

            # 2a. Exact match on `code` (e.g. 'SABRE-BD-DAC'), service link ON
            supplier = (
                db.query(Supplier)
                .join(SupplierServiceLink, SupplierServiceLink.supplier_id == Supplier.id)
                .filter(
                    func.lower(Supplier.code) == ident.lower(),
                    func.lower(SupplierServiceLink.service) == service_key,
                    SupplierServiceLink.status == 1,
                    *active
                )
                .first()
            )

            # 2b. Match by `integration_provider` (e.g. 'sabre') with an active service link
            if not supplier:
                supplier = (
                    db.query(Supplier)
                    .join(SupplierServiceLink, SupplierServiceLink.supplier_id == Supplier.id)
                    .filter(
                        func.lower(Supplier.integration_provider) == ident.lower(),
                        func.lower(SupplierServiceLink.service) == service_key,
                        SupplierServiceLink.status == 1,
                        *active
                    )
                    .order_by(Supplier.id.asc())
                    .first()
                )

            # 2c. Match by name substring (e.g. 'Sabre BD'), same rules as 2b
            if not supplier:
                supplier = (
                    db.query(Supplier)
                    .join(SupplierServiceLink, SupplierServiceLink.supplier_id == Supplier.id)
                    .filter(
                        func.lower(Supplier.name).contains(ident.lower(), autoescape=True),
                        func.lower(SupplierServiceLink.service) == service_key,
                        SupplierServiceLink.status == 1,
                        *active
                    )
                    .order_by(Supplier.id.asc())
                    .first()
                )

            if not supplier:
                logger.warning(f"No active supplier '{ident}' for service '{service_key}'.")
                raise SupplierUnavailableError(
                    f"Supplier '{ident}' is not available for {service_key}: it does not exist, "
                    f"is inactive or deleted, or its {service_key} service is turned off."
                )

            link = db.query(SupplierServiceLink).filter(
                SupplierServiceLink.supplier_id == supplier.id,
                func.lower(SupplierServiceLink.service) == service_key
            ).first()

            if link and link.status == 0:
                logger.warning(
                    f"Service '{service_key}' is disabled for supplier '{supplier.code}'."
                )

            config_row = db.query(SupplierConfiguration).filter(
                SupplierConfiguration.supplier_id == supplier.id
            ).first()

            config_obj = cls._build_config_from_row(supplier, config_row, link, service_key)
        except SupplierUnavailableError:
            raise
        except Exception as e:
            logger.error(f"Error querying supplier config for '{ident}': {e}", exc_info=True)
            raise SupplierUnavailableError(
                f"Supplier '{ident}' configuration could not be loaded (database error)."
            ) from e
        finally:
            if should_close and db is not None:
                db.close()

        # 3. Cache result under both requested identifier and actual supplier code
        if use_cache:
            try:
                c_json = json.dumps(config_obj.to_dict())
                redis_helper.set_data_ttl(cache_key, c_json, ttl_minutes=cls.CACHE_TTL_MINUTES)
                if config_obj.supplier_code.lower() != ident.lower():
                    alt_key = f"{cls.CACHE_PREFIX}:{config_obj.supplier_code.lower()}:{service_key}"
                    redis_helper.set_data_ttl(alt_key, c_json, ttl_minutes=cls.CACHE_TTL_MINUTES)
            except Exception as e:
                logger.warning(f"Failed to cache supplier config in Redis: {e}")

        return config_obj


    @classmethod
    def get_booking_supplier_config(
        cls,
        supplier_code: Optional[str] = None,
        supplier_id: Optional[int] = None,
        service: str = "flight",
        db: Optional[Session] = None,
        for_sale: bool = False,
        system_job: bool = False,
    ) -> SupplierConfig:
        """
        POST-BOOKING resolution (PNR retrieve/sync, void, refund, exchange, cancel, queue, pay-later
        deadline, hold expiry): the supplier that OWNS the booking, by exact case-insensitive code
        (at_bookings.gds_source) or id, whatever its Active / service-link / soft-delete state -
        existing bookings and issued tickets must stay serviceable.
        Blocked when supplier_configurations.post_booking_status is 'Inactive', except for
        system_job=True (automatic safety jobs, PM-R3-4).
        for_sale=True (issuing a ticket on a held PNR, PM-R3-2): the owner must also be usable for
        shopping - Active, enabled, not deleted, service link ON.
        Never cached (low volume, and a stale entry must not block or allow post-booking work).
        """
        code = str(supplier_code or "").strip()
        service_key = service.lower().strip()
        if not code and not supplier_id:
            raise SupplierUnavailableError("The booking has no supplier recorded, so it cannot be serviced.")

        should_close = db is None
        try:
            if db is None:
                db = OtaDbSession()
            supplier = None
            if code:
                supplier = db.query(Supplier).filter(func.lower(Supplier.code) == code.lower()).first()
            if not supplier and supplier_id:
                supplier = db.query(Supplier).filter(Supplier.id == int(supplier_id)).first()
            if not supplier:
                raise SupplierUnavailableError(
                    f"Supplier '{code or supplier_id}' of this booking no longer exists in the supplier list."
                )

            config_row = db.query(SupplierConfiguration).filter(
                SupplierConfiguration.supplier_id == supplier.id
            ).first()
            post_booking_off = config_row is not None and \
                str(config_row.post_booking_status or "").strip().lower() == "inactive"
            if post_booking_off and system_job:
                logger.info(f"Safety job runs for supplier '{supplier.code}' although post-booking status is Inactive.")
            elif post_booking_off:
                raise SupplierUnavailableError(
                    f"Post-booking services are turned off for supplier '{supplier.code}' "
                    f"(post-booking status is Inactive in the back office)."
                )

            link = db.query(SupplierServiceLink).filter(
                SupplierServiceLink.supplier_id == supplier.id,
                func.lower(SupplierServiceLink.service) == service_key
            ).first()
            shoppable = not getattr(supplier, "deleted_at", None) and supplier.status == "Active" \
                and supplier.is_active == 1 and link is not None and link.status == 1
            if for_sale and not shoppable:
                raise SupplierUnavailableError(
                    f"Supplier '{supplier.code}' is not available for new sales (inactive, deleted, or its "
                    f"{service_key} service is turned off): tickets cannot be issued on this booking."
                )
            if not shoppable:
                logger.info(f"Post-booking call for supplier '{supplier.code}' that is not active for shopping.")
            return cls._build_config_from_row(supplier, config_row, link, service_key)
        except SupplierUnavailableError:
            raise
        except Exception as e:
            logger.error(f"Error loading booking supplier '{code or supplier_id}': {e}", exc_info=True)
            raise SupplierUnavailableError(
                f"Supplier '{code or supplier_id}' configuration could not be loaded (database error)."
            ) from e
        finally:
            if should_close and db is not None:
                db.close()


    @classmethod
    def get_active_suppliers(
        cls,
        service: str = "flight",
        db: Optional[Session] = None,
        use_cache: bool = True
    ) -> List[SupplierConfig]:
        service_key = service.lower().strip()
        list_cache_key = cls.ACTIVE_SUPPLIERS_CACHE_KEY.format(service=service_key)

        # 1. Try Redis cache (list of supplier codes). Each code is re-resolved through
        #    get_supplier_config, which only returns ACTIVE suppliers. If any cached code no
        #    longer resolves (deactivated / deleted since), the list is stale: reload it from the DB.
        if use_cache:
            try:
                cached = redis_helper.get_data(list_cache_key)
                if cached:
                    codes = json.loads(cached) if isinstance(cached, str) else cached
                    configs = []
                    stale = False
                    for code in codes:
                        try:
                            configs.append(
                                cls.get_supplier_config(code, service=service_key, use_cache=True)
                            )
                        except Exception as exc:
                            stale = True
                            logger.warning(f"Cached active supplier '{code}' no longer resolves: {exc}")
                    if configs and not stale:
                        return configs
            except Exception as e:
                logger.warning(f"Redis active-supplier list cache miss/error: {e}")

        # 2. Query database
        should_close = db is None
        try:
            if db is None:
                db = OtaDbSession()
            # Join suppliers ↔ supplier_service_links to find all active-for-service rows
            active_links = (
                db.query(SupplierServiceLink, Supplier)
                .join(Supplier, Supplier.id == SupplierServiceLink.supplier_id)
                .filter(
                    func.lower(SupplierServiceLink.service) == service_key,
                    SupplierServiceLink.status == 1,
                    *cls._active_filters()
                )
                .order_by(Supplier.id.asc())
                .all()
            )

            if not active_links:
                logger.warning(f"No active suppliers found for service='{service_key}'.")
                return []

            configs = []
            active_codes = []

            for link, supplier in active_links:
                config_row = db.query(SupplierConfiguration).filter(
                    SupplierConfiguration.supplier_id == supplier.id
                ).first()

                config_obj = cls._build_config_from_row(supplier, config_row, link, service_key)
                configs.append(config_obj)
                active_codes.append(supplier.code)

                # Cache each supplier individually (same lower-case key get_supplier_config reads)
                if use_cache:
                    try:
                        per_key = f"{cls.CACHE_PREFIX}:{supplier.code.lower()}:{service_key}"
                        redis_helper.set_data_ttl(
                            per_key,
                            json.dumps(config_obj.to_dict()),
                            ttl_minutes=cls.CACHE_TTL_MINUTES
                        )
                    except Exception as e:
                        logger.warning(f"Failed caching supplier '{supplier.code}': {e}")

            # Cache the active code list
            if use_cache and active_codes:
                try:
                    redis_helper.set_data_ttl(
                        list_cache_key,
                        json.dumps(active_codes),
                        ttl_minutes=cls.CACHE_TTL_MINUTES
                    )
                except Exception as e:
                    logger.warning(f"Failed caching active supplier list: {e}")

            logger.info(
                f"Loaded {len(configs)} active supplier(s) for service='{service_key}': "
                + ", ".join(f"{c.supplier_code} ({c.integration_provider})" for c in configs)
            )
            return configs

        except Exception as e:
            # No supplier is called when the list cannot be read (search then returns no suppliers).
            logger.error(f"Error fetching active suppliers for service='{service_key}': {e}", exc_info=True)
            return []
        finally:
            if should_close and db is not None:
                db.close()
