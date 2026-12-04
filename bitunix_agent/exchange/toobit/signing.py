"""Toobit request signing (docs: Basic Information > SIGNED Endpoint Security).

signature = lowercase hex HMAC-SHA256(secretKey, totalParams), totalParams = queryString + requestBody
(no '&' between them). The parameter order sent must equal the order signed, so the query string is built
once here and sent verbatim.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal
from typing import Any, Mapping
from urllib.parse import quote


def fmt_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        v = Decimal(repr(v))
    if isinstance(v, Decimal):
        s = format(v, "f")
        return s.rstrip("0").rstrip(".") if "." in s else s
    return str(v)


def build_query(params: Mapping[str, Any] | None) -> str:
    """key=value&key=value in insertion order, None values dropped, values URL-encoded (',' kept)."""
    if not params:
        return ""
    return "&".join(f"{k}={quote(fmt_value(v), safe=',-_.~')}" for k, v in params.items() if v is not None)


def sign(secret: str, query_string: str, body: str = "") -> str:
    return hmac.new(secret.encode("utf-8"), (query_string + body).encode("utf-8"), hashlib.sha256).hexdigest()


def compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, default=fmt_value)
