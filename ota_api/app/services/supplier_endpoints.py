"""
Supplier API endpoints, owned by the engine (not by the back office).

Keyed by `suppliers.integration_provider` x `suppliers.environment`:
  - environment is 'sandbox' or 'production'; empty or unknown values mean 'sandbox'
    (never fall into production by accident).
  - each entry gives `base_url` and, where the provider uses a separate OAuth host, `auth_url`.

Ops can change any URL without a code change through the engine environment:
    <PROVIDER>_<ENVIRONMENT>_<KEY>     e.g. SABRE_SANDBOX_BASE_URL, TRAVELPORT_PRODUCTION_AUTH_URL
Overrides are read on every lookup, so a container restart with a new .env is enough.

Providers without an entry (amadeus, flyhub, ...) are not integrated in the engine: they get an
empty base_url and a warning in the log, and nothing raises.
"""

import logging
import os
from typing import Dict, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

SANDBOX = "sandbox"
PRODUCTION = "production"
ENVIRONMENTS = (SANDBOX, PRODUCTION)

ENDPOINT_KEYS = ("base_url", "auth_url")

SUPPLIER_ENDPOINTS: Dict[str, Dict[str, Dict[str, str]]] = {
    "sabre": {
        # Sabre REST APIs; the token call is {base_url}/v3/auth/token (SabreEndpoints.REST_AUTH_TOKEN)
        SANDBOX:    {"base_url": "https://api.cert.platform.sabre.com"},
        PRODUCTION: {"base_url": "https://api.platform.sabre.com"},
    },
    "travelport": {
        # Travelport+ JSON API v11 (paths in TravelportEndpoints are relative to base_url)
        SANDBOX: {
            "base_url": "https://api.pp.travelport.net/11",
            "auth_url": "https://auth.pp.travelport.net/oauth/token",
        },
        PRODUCTION: {
            "base_url": "https://api.travelport.net/11",
            "auth_url": "https://auth.travelport.net/oauth/token",
        },
    },
    "verteil": {
        # Verteil gives each customer its own address (by region): set VERTEIL_SANDBOX_BASE_URL and
        # VERTEIL_PRODUCTION_BASE_URL in the engine's .env. Without it the supplier is never called.
        SANDBOX:    {"base_url": ""},
        PRODUCTION: {"base_url": ""},
    },
}

_warned: set = set()


def _warn_once(key: tuple, message: str) -> None:
    if key in _warned:
        return
    _warned.add(key)
    logger.warning(message)


def _is_http_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc) and not any(c.isspace() for c in value)


def normalize_provider(provider: Optional[str]) -> str:
    return str(provider or "").strip().lower()


def normalize_environment(environment: Optional[str]) -> str:
    """'production' (any case) stays production; anything else, including empty, is sandbox."""
    env = str(environment or "").strip().lower()
    if env in ENVIRONMENTS:
        return env
    if env:
        _warn_once(("env", env), f"Unknown supplier environment '{environment}' - using '{SANDBOX}'.")
    return SANDBOX


def override_var(provider: str, environment: str, key: str) -> str:
    """Name of the env variable that overrides one URL, e.g. TRAVELPORT_SANDBOX_AUTH_URL."""
    return f"{normalize_provider(provider)}_{normalize_environment(environment)}_{key}".upper()


def get_endpoints(provider: Optional[str], environment: Optional[str] = None) -> Dict[str, str]:
    """
    Endpoints for one provider and environment, with env overrides applied.
    Always returns a new dict with every key in ENDPOINT_KEYS ('' when not applicable).
    """
    prov = normalize_provider(provider)
    env = normalize_environment(environment)

    registered = SUPPLIER_ENDPOINTS.get(prov, {}).get(env, {})
    result: Dict[str, str] = {}
    for key in ENDPOINT_KEYS:
        value = registered.get(key, "")
        if prov:
            var = override_var(prov, env, key)
            override = os.environ.get(var, "").strip()
            if override and _is_http_url(override):
                value = override
            elif override:
                _warn_once(("bad_override", var, override),
                           f"Ignoring {var}: not an http(s) URL - using the built-in value.")
        result[key] = str(value or "").rstrip("/")

    if not result["base_url"]:
        _warn_once(
            ("missing", prov, env),
            f"No API endpoints for integration_provider='{prov or '(empty)'}' environment='{env}': "
            f"the provider is not integrated in the engine. Its base_url is empty "
            f"(set {override_var(prov or 'PROVIDER', env, 'base_url')} to provide one).",
        )
    return result


def get_base_url(provider: Optional[str], environment: Optional[str] = None) -> str:
    return get_endpoints(provider, environment)["base_url"]


def get_auth_url(provider: Optional[str], environment: Optional[str] = None) -> str:
    return get_endpoints(provider, environment)["auth_url"]
