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


def safe_context(context: dict) -> dict:
    """Masked, plain JSON, and never too big to send."""
    text = json.dumps(mask(json.loads(json.dumps(context, default=str))))
    return {"cut": text[:MAX_CONTEXT_CHARS]} if len(text) > MAX_CONTEXT_CHARS else json.loads(text)
