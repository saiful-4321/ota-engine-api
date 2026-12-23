import json
import re
from typing import Any

HIDDEN = "****"
MAX_CONTEXT_CHARS = 30000
_SECRET_KEYS = re.compile(
    r"pass(word|wd|port)?(_|-|$)|secret|token|otp|authorization|cookie|api[_-]?key|credential|card|cvv|phone|mobile"
    r"|email|date_?of_?birth|dob|national_?id|document_?(no|number)", re.IGNORECASE)
_SECRET_TEXTS = (
    (re.compile(r"\[parameters:.*?\]\s*(?=\(Background|$)", re.DOTALL), ""),       # values of a database query
    (re.compile(r"Bearer\s+[\w\-.~+/=]+", re.IGNORECASE), f"Bearer {HIDDEN}"),
    (re.compile(r"eyJ[\w\-]+\.[\w\-]+\.[\w\-]+"), HIDDEN),
    (re.compile(r"((?:password|passwd|secret|token|otp|api[_-]?key)[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,}]+", re.IGNORECASE),
     rf"\1{HIDDEN}"),
)


def mask_text(text: str) -> str:
    for pattern, replacement in _SECRET_TEXTS:
        text = pattern.sub(replacement, text)
    return text


def mask(data: Any) -> Any:
    if isinstance(data, dict):
        return {key: HIDDEN if _SECRET_KEYS.search(str(key)) and not isinstance(value, (dict, list)) else mask(value)
                for key, value in data.items()}
    if isinstance(data, list):
        return [mask(item) for item in data]
    return mask_text(data) if isinstance(data, str) else data


def mask_answer(body: bytes) -> str:
    text = body.decode("utf-8", "replace")
    try:
        return json.dumps(mask(json.loads(text)), ensure_ascii=False)
    except ValueError:
        return mask_text(text)


# Who the passenger is stays out of supplier logs (same rule as utils/masking.py)
_PERSON_KEYS = re.compile(r"^given(_?name)?$|sur_?name|(first|last|middle)_?name|birth|membership_?id", re.IGNORECASE)
_PERSON_GROUPS = re.compile(r"^((travel|identity)_?)?documents?$|e?mail|phone|contact_?numbers?$", re.IGNORECASE)
_PERSON_SERVICES = re.compile(r"^(DOC[SOA]|CTC\w|INFT|FOID|CHLD)$")


def mask_supplier_body(body: Any) -> str:
    """What we sent to a supplier or got back, without secrets and passenger identity."""
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body or "")
    try:
        return json.dumps(_mask_person(json.loads(text)), ensure_ascii=False)
    except ValueError:
        return mask_text(text)


def _mask_person(data: Any) -> Any:
    if isinstance(data, list):
        return [_mask_person(item) for item in data]
    if not isinstance(data, dict):
        return mask(data)
    service = str(data.get("SSR_Code") or data.get("code") or "")
    masked = {}
    for key, value in data.items():
        if _PERSON_GROUPS.search(key) or _PERSON_KEYS.search(key):
            masked[key] = _hide_values(value)
        elif key.lower() in ("text", "message") and _PERSON_SERVICES.match(service):
            masked[key] = HIDDEN
        elif isinstance(value, (dict, list)):
            masked[key] = _mask_person(value)
        else:
            masked[key] = mask({key: value})[key]
    return masked


def _hide_values(data: Any) -> Any:
    """Keeps the shape, so it is still visible that a phone or passport was sent"""
    if isinstance(data, dict):
        return {key: _hide_values(value) for key, value in data.items()}
    if isinstance(data, list):
        return [_hide_values(item) for item in data]
    return HIDDEN if data not in (None, "") else data


def safe_context(context: dict) -> dict:
    """Masked, plain JSON, and never too big to send."""
    text = json.dumps(mask(json.loads(json.dumps(context, default=str))))
    return {"cut": text[:MAX_CONTEXT_CHARS]} if len(text) > MAX_CONTEXT_CHARS else json.loads(text)
