"""Signature algorithms exactly as in common/sign and websocket/prepare (official docs + official GitHub demo)."""
from __future__ import annotations

import hashlib
import json
import secrets
import string
import time
from typing import Any, Mapping

_ALPHABET = string.ascii_letters + string.digits


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def make_nonce(length: int = 32) -> str:
    """Random string. Docs: must be shorter than 64 chars (error 10010)."""
    if not 0 < length < 64:
        raise ValueError("nonce length must be 1..63")
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


def ms_timestamp(offset_ms: int = 0) -> str:
    return str(int(time.time() * 1000) + offset_ms)


def to_query_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def sorted_query_for_sign(params: Mapping[str, Any] | None) -> str:
    """'All queryParams are sorted in ascending ASCII order by Key' -> key1value1key2value2 (no separators)."""
    if not params:
        return ""
    return "".join(f"{k}{to_query_value(params[k])}" for k in sorted(params))


def compact_json(body: Any) -> str:
    """'Parameters in body, compressed into a string, remember to remove all spaces'. The exact same string is sent."""
    if body is None or body == "":
        return ""
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False)


def rest_sign(nonce: str, timestamp: str, api_key: str, query_params: str, body: str, secret_key: str) -> str:
    """digest = SHA256(nonce + timestamp + api-key + queryParams + body); sign = SHA256(digest + secretKey)."""
    digest = sha256_hex(nonce + timestamp + api_key + query_params + body)
    return sha256_hex(digest + secret_key)


def rest_headers(api_key: str, secret_key: str, query_params: str = "", body: str = "", *,
                 offset_ms: int = 0, language: str = "en-US") -> dict[str, str]:
    nonce = make_nonce()
    ts = ms_timestamp(offset_ms)
    return {
        "api-key": api_key,
        "nonce": nonce,
        "timestamp": ts,
        "sign": rest_sign(nonce, ts, api_key, query_params, body, secret_key),
        "language": language,
        "Content-Type": "application/json",
    }


WS_SIGN_VARIANTS = ("params", "simple")
WS_TIMESTAMP_UNITS = ("seconds", "milliseconds")


def ws_login_args(api_key: str, secret_key: str, *, offset_ms: int = 0,
                  variant: str = "simple", timestamp_unit: str = "seconds") -> dict[str, Any]:
    """WebSocket login arguments (websocket/prepare + common/sign).

    variant="simple" (default) follows the WebSocket login page (websocket/prepare),
    whose Go and Python demos both sign without the params string:
        digest  = SHA256(nonce + timestamp + apiKey)
        sign    = SHA256(digest + secretKey)

    variant="params" follows the "WebSocket API Signature" section of common/sign,
    which sorts every field except ``sign`` by ASCII key, concatenates key+value
    with spaces removed, and appends that to the digest input:
        params  = "apiKey<key>nonce<nonce>timestamp<ts>"
        digest  = SHA256(nonce + timestamp + apiKey + params)
        sign    = SHA256(digest + secretKey)

    The two official pages disagree, so both are implemented and selectable. The
    default is the form the login page documents and the one this client has
    always sent; use tools/ws_login_probe.py to confirm which form the live
    endpoint accepts for your credentials before changing it.

    timestamp_unit="seconds" matches websocket/prepare (Unix seconds, e.g. 1747402389).
    """
    if variant not in WS_SIGN_VARIANTS:
        raise ValueError(f"unknown ws sign variant {variant!r}; expected one of {WS_SIGN_VARIANTS}")
    if timestamp_unit not in WS_TIMESTAMP_UNITS:
        raise ValueError(f"unknown ws timestamp unit {timestamp_unit!r}; expected one of {WS_TIMESTAMP_UNITS}")
    nonce = make_nonce()
    if timestamp_unit == "seconds":
        ts: Any = int((time.time() * 1000 + offset_ms) // 1000)
    else:
        ts = int(time.time() * 1000 + offset_ms)
    params = {"apiKey": api_key, "timestamp": ts, "nonce": nonce}
    if variant == "params":
        # Canonical: the signed params string must match the fields actually sent.
        sign = ws_params_sign(params, secret_key)
    else:
        digest = sha256_hex(nonce + str(ts) + api_key)
        sign = sha256_hex(digest + secret_key)
    return {**params, "sign": sign}


def ws_params_sign(params: Mapping[str, Any], secret_key: str) -> str:
    """Generic WS params signature (common/sign 'WebSocket API Signature'): sort every field except sign,
    concatenate key+value with no spaces; digest = SHA256(nonce + timestamp + apiKey + params)."""
    p = {k: v for k, v in params.items() if k != "sign"}
    joined = "".join(f"{k}{to_query_value(p[k])}" for k in sorted(p)).replace(" ", "")
    digest = sha256_hex(str(p["nonce"]) + str(p["timestamp"]) + str(p["apiKey"]) + joined)
    return sha256_hex(digest + secret_key)
