"""User-facing symbols (BTCUSDT) <-> Toobit USDT-M contract symbols (BTC-SWAP-USDT)."""
from __future__ import annotations

from ..symbols import normalize_symbol

SWAP = "-SWAP-"


def to_toobit(symbol: str) -> str:
    """'BTCUSDT', 'btc', 'BTC/USDT', 'BTC-SWAP-USDT', 'BTCSWAPUSDT' -> 'BTC-SWAP-USDT'. USDT-M only."""
    raw = str(symbol).strip().upper()
    if SWAP in raw:
        base, quote = raw.split(SWAP, 1)
    else:
        s = normalize_symbol(raw)
        quote = next((q for q in ("USDT", "USDC", "USD") if s.endswith(q)), "USDT")
        base = s[: -len(quote)]
        if base.endswith("SWAP") and len(base) > 4:
            base = base[:-4]
    if quote != "USDT":
        raise ValueError(f"{symbol}: only USDT-margined Toobit contracts are supported (got quote {quote})")
    if not base:
        raise ValueError(f"cannot map {symbol!r} to a Toobit contract")
    return f"{base}{SWAP}{quote}"


def from_toobit(symbol: str) -> str:
    """'BTC-SWAP-USDT' -> 'BTCUSDT' (anything else is normalized the J-Rock way)."""
    s = str(symbol or "").strip().upper()
    if SWAP in s:
        base, quote = s.split(SWAP, 1)
        return f"{base}{quote}"
    return normalize_symbol(s) if s else s
