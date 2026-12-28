import threading
from typing import Any, Dict, Optional

import requests

from app.helpers.common import write_log
from app.services.supplier_config_service import SupplierConfig, SupplierConfigService
from app.services.travelport_auth_service import create_http_session
from app.services.verteil_endpoints import VerteilEndpoints
from app.utils.flight.errors import SupplierError, may_have_arrived, no_ticket_yet
from app.utils.redis_utils import redis_helper

TIMEOUT_SECONDS = 45
TOKEN_SAFETY_SECONDS = 60


class VerteilBaseService:
    """Sign-in and requests. Verteil links the calls of one sale by the `flowid` header of its answers."""
    _lock = threading.Lock()

    def __init__(self, config: Optional[SupplierConfig] = None):
        self.config = config or SupplierConfigService.get_supplier_config("verteil", "flight")
        self.base_url = self.config.base_url
        self.supplier_id = self.config.supplier_id
        self.supplier_code = self.config.supplier_code
        self.integration_provider = self.config.integration_provider
        self.session = create_http_session(self.supplier_code)

    # ── Sign-in ──────────────────────────────────────────────────────────────

    @property
    def token_cache_key(self) -> str:
        return f"verteil_access_token:{self.supplier_id}:{self.config.environment}:{self.config.token_fingerprint()}"

    def _access_token(self) -> str:
        with self._lock:
            return redis_helper.get_data(self.token_cache_key) or self._new_token()

    def _new_token(self) -> str:
        response = self.session.post(
            f"{self.base_url}{VerteilEndpoints.TOKEN}", params={"grant_type": "client_credentials", "scope": "api"},
            auth=(self.config.username, self.config.password), headers={"Accept": "application/json"}, timeout=15)
        answer = _json(response)
        token = answer.get("access_token")
        if response.status_code != 200 or not token:
            raise SupplierError(f"Verteil sign-in failed: HTTP {response.status_code} {_problem(answer)}".strip())
        seconds = int(answer.get("expires_in") or 0) - TOKEN_SAFETY_SECONDS
        if seconds >= 60:
            redis_helper.set_data_ttl(self.token_cache_key, token, ttl_minutes=seconds / 60)
        return token

    # ── Requests ─────────────────────────────────────────────────────────────

    def request(self, method: str, path: str, json: Optional[dict] = None, params: Optional[dict] = None,
                flow_id: Optional[str] = None, unknown_unless_clear: bool = False,
                timeout: int = TIMEOUT_SECONDS) -> Dict[str, Any]:
        """
        The answer, with its flow id under `_flow_id`. `unknown_unless_clear` marks calls that book or issue:
        once such a request may have arrived, a timeout, HTTP 5xx or an unreadable answer is an UNKNOWN outcome.
        """
        with no_ticket_yet():
            token = self._access_token()
        try:
            response = self._send(method, path, token, json, params, flow_id, timeout)
            if response.status_code == 401:         # refused at the door, so nothing was done: safe to send again
                with no_ticket_yet(), self._lock:
                    token = self._new_token()
                response = self._send(method, path, token, json, params, flow_id, timeout)
        except requests.exceptions.RequestException as exc:
            unknown = unknown_unless_clear and may_have_arrived(exc)
            raise self._failed(path, exc, unknown) from exc

        write_log(f"Verteil {method} {path}: HTTP {response.status_code}", source="verteil_service", type="info")
        answer = _json(response)
        problem = _problem(answer)
        has_errors = bool(answer.get("errors") or answer.get("error"))
        if response.status_code >= 500 or (response.status_code < 400 and not answer):
            raise self._failed(path, f"HTTP {response.status_code} {problem}", unknown_unless_clear)
        if response.status_code >= 400 or (has_errors and not answer.get("airOrders") and not answer.get("offers")):
            raise SupplierError(f"Verteil refused {path}: HTTP {response.status_code} {problem}".strip())
        answer["_flow_id"] = response.headers.get("flowid") or flow_id
        return answer

    def _send(self, method: str, path: str, token: str, json: Optional[dict], params: Optional[dict],
              flow_id: Optional[str], timeout: int) -> requests.Response:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if flow_id:
            headers["flowid"] = flow_id
        return self.session.request(method, f"{self.base_url}{path}", headers=headers, params=params, json=json, timeout=timeout)

    @staticmethod
    def _failed(path: str, detail: Any, unknown: bool) -> SupplierError:
        if unknown:
            return SupplierError(f"Verteil gave no clear answer to {path}, so the outcome is UNKNOWN. "
                                 f"Check the order before trying again. ({detail})", outcome_unknown=True)
        return SupplierError(f"Verteil call {path} failed: {detail}", outcome_unknown=False)


def _json(response: requests.Response) -> Dict[str, Any]:
    try:
        answer = response.json()
    except ValueError:
        return {}
    return answer if isinstance(answer, dict) else {}


def _problem(answer: Dict[str, Any]) -> str:
    """The error text of an answer. Verteil's collection has no failed answer, so the usual names are tried."""
    errors = answer.get("errors") or answer.get("error") or []
    texts = []
    for error in errors if isinstance(errors, list) else [errors]:
        if isinstance(error, dict):
            parts = (error.get(key) for key in ("code", "message", "descText", "description", "detail"))
            texts.append(" ".join(str(part) for part in parts if part) or str(error))
        elif error:
            texts.append(str(error))
    if not texts and (answer.get("error_description") or answer.get("message")):
        texts.append(str(answer.get("error_description") or answer["message"]))
    return "; ".join(texts)[:500]
