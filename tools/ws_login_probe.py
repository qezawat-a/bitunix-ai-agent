#!/usr/bin/env python3
"""Probe which Bitunix WebSocket login signature the exchange actually accepts.

The official docs contradict each other:

  * common/sign ("WebSocket API Signature"):
        params = every field except sign, sorted by ASCII key, spaces removed
        digest = SHA256(nonce + timestamp + apiKey + params)
        sign   = SHA256(digest + secretKey)
  * websocket/prepare (Go demo):
        digest = SHA256(nonce + timestamp + apiKey)
        sign   = SHA256(digest + secretKey)

This tool tries every documented combination against the live private endpoint and
reports the exchange's own response code, so the default in signing.py can be set
from evidence instead of from reading the docs. The form the client ships with
(websocket/prepare) is probed first, so the tool confirms the current behaviour
before trying the alternative.

Usage:
    BITUNIX_API_KEY=... BITUNIX_SECRET_KEY=... python tools/ws_login_probe.py
    python tools/ws_login_probe.py --json

The secret key is never printed, logged or written to disk. Only the exchange's
numeric response code and a boolean result are shown.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bitunix_agent.exchange.signing import (  # noqa: E402
    WS_SIGN_VARIANTS,
    WS_TIMESTAMP_UNITS,
    ws_login_args,
)
from bitunix_agent.exchange.ws import login_verdict  # noqa: E402

DEFAULT_PRIVATE_URL = "wss://fapi.bitunix.com/private/"
TIMEOUT_S = 8.0


def combinations() -> list[tuple[str, str]]:
    """Every documented (sign variant, timestamp unit) pairing, shipped default first."""
    pairs = [(v, u) for v in WS_SIGN_VARIANTS for u in WS_TIMESTAMP_UNITS]
    pairs.sort(key=lambda p: (p != ("simple", "seconds"), p))
    return pairs


def classify(message: dict[str, Any], api_key: str = "", secret_key: str = "") -> tuple[int | None, bool, str]:
    """Extract (code, authenticated, reason) from a login acknowledgement.

    The live endpoint nests its verdict in "data" ({"result": true|false}), so the
    shared login_verdict() helper is used instead of a second, drifting parser.
    """
    authenticated, reason, _ = login_verdict(message, api_key, secret_key)
    code = message.get("code")
    if code is None and isinstance(message.get("data"), dict):
        code = message["data"].get("code")
    if code is not None:
        try:
            code = int(code)
        except (TypeError, ValueError):
            code = None
    return code, authenticated, reason


async def probe_once(
    url: str, api_key: str, secret_key: str, variant: str, unit: str, timeout: float = TIMEOUT_S
) -> dict[str, Any]:
    """Open one private socket, send one login, return the exchange's verdict."""
    import websockets

    args = ws_login_args(api_key, secret_key, variant=variant, timestamp_unit=unit)
    result: dict[str, Any] = {
        "variant": variant,
        "timestamp_unit": unit,
        "code": None,
        "authenticated": False,
        "detail": "no response",
    }
    try:
        async with websockets.connect(url, ping_interval=None, close_timeout=5, open_timeout=15) as ws:
            await ws.send(json.dumps({"op": "login", "args": [args]}, separators=(",", ":")))
            deadline = asyncio.get_running_loop().time() + timeout
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    result["detail"] = "timeout waiting for the login acknowledgement"
                    return result
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                # The endpoint greets with {"op":"connect","data":{"result":true}} and
                # only afterwards answers the login. The greeting is not a verdict.
                if message.get("op") not in (None, "login") and message.get("event") != "login":
                    continue
                code, authenticated, reason = classify(message, api_key, secret_key)
                result["code"] = code
                result["authenticated"] = authenticated
                # The reason is already redacted by login_verdict(); the raw
                # server payload is never echoed.
                result["detail"] = "accepted" if authenticated else reason
                return result
    except Exception as exc:  # transport problems are reported, never raised
        result["detail"] = f"{type(exc).__name__}: {exc}"
        return result


async def probe_all(api_key: str, secret_key: str, url: str, timeout: float) -> list[dict[str, Any]]:
    results = []
    for variant, unit in combinations():
        outcome = await probe_once(url, api_key, secret_key, variant, unit, timeout)
        results.append(outcome)
        if outcome["authenticated"]:
            break  # first accepted variant wins; no need to keep hammering
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", default=os.getenv("BITUNIX_WS_PRIVATE", DEFAULT_PRIVATE_URL))
    parser.add_argument("--timeout", type=float, default=TIMEOUT_S)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    api_key = os.getenv("BITUNIX_API_KEY", "").strip()
    secret_key = os.getenv("BITUNIX_SECRET_KEY", "").strip()
    if not api_key or not secret_key:
        print("BITUNIX_API_KEY and BITUNIX_SECRET_KEY must be set (the secret is never printed).", file=sys.stderr)
        return 2

    results = asyncio.run(probe_all(api_key, secret_key, args.url, args.timeout))
    accepted = next((r for r in results if r["authenticated"]), None)

    if args.json:
        print(json.dumps({"results": results, "accepted": accepted}, indent=2))
    else:
        print(f"Probing {args.url}")
        for r in results:
            mark = "ACCEPTED" if r["authenticated"] else "rejected"
            print(
                f"  variant={r['variant']:<7} timestamp={r['timestamp_unit']:<13} "
                f"code={str(r['code']):<6} {mark} ({r['detail']})"
            )
        if accepted:
            print(f"\nWorking combination: variant={accepted['variant']} timestamp_unit={accepted['timestamp_unit']}")
            print(
                f"Set WS_LOGIN_SIGN_VARIANT={accepted['variant']} and "
                f"WS_LOGIN_TIMESTAMP_UNIT={accepted['timestamp_unit']}."
            )
        else:
            print("\nNo combination was accepted. The private endpoint answers with a")
            print("message in data.msg rather than a numeric code, for example:")
            print("  'invalid params, Authorize: Token invalid' -> the API key/secret is")
            print("     unknown to the exchange (or the signature does not match it)")
            print("  'invalid signature' / 'sign error'            -> the signed form is wrong")
            print("Report the exact message; it is the only signal the exchange gives.")
    return 0 if accepted else 1


if __name__ == "__main__":
    raise SystemExit(main())
