"""Every behavioural value J-Rock uses, as a setting (nothing hardcoded).

Each entry is NAME -> (default, kind, what it controls). Values are read LIVE from the environment on every use, and
`set NAME=value` in chat (kv_settings) writes the environment, so a change applies on the next use without a restart
(the few that are read only when a client is built are listed in RESTART). Bad values fall back to the default with a
warning instead of crashing.

Kinds: int, float, str (upper-cased choice), list (comma list), interval (one kline interval), intervals (comma list).
"""
from __future__ import annotations

import logging
import os

from .config import _f

log = logging.getLogger("jrock.tunables")

# Toobit kline intervals (protocol constant, from the docs; `3d` is not offered).
KLINE_INTERVALS = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "1w", "1M")

TUNABLES: dict[str, tuple[str, str, str]] = {
    # ---------------------------------------------------------------- timeframes
    "ANALYSIS_INTERVALS": ("1m,5m,15m", "intervals", "timeframes multi_timeframe_analysis analyses (comma list)"),
    "DEFAULT_INTERVAL": ("5m", "interval", "timeframe technical_analysis and GET /v1/analysis use when none is given"),
    "LIVE_KLINE_INTERVAL": ("1m", "interval", "candle stream live_subscribe opens for channel=kline when no interval is given"),
    # ---------------------------------------------------------------- technical analysis / indicators
    "TA_CANDLES": ("200", "int", "candles technical_analysis reads when no limit is given"),
    "TA_MAX_CANDLES": ("200", "int", "upper cap on candles per technical_analysis call"),
    "TA_MIN_CANDLES": ("30", "int", "fewest candles technical_analysis accepts"),
    "TA_KLINE_TYPE": ("LAST_PRICE", "str", "LAST_PRICE or MARK_PRICE candles for technical_analysis by default"),
    "TA_EMA_FAST": ("20", "int", "fast EMA period (also the trend filter's first EMA)"),
    "TA_EMA_MID": ("50", "int", "middle EMA period (trend filter's second EMA)"),
    "TA_EMA_SLOW": ("200", "int", "slow EMA period"),
    "TA_RSI_PERIOD": ("14", "int", "RSI period"),
    "TA_MACD_FAST": ("12", "int", "MACD fast EMA"), "TA_MACD_SLOW": ("26", "int", "MACD slow EMA"),
    "TA_MACD_SIGNAL": ("9", "int", "MACD signal EMA"),
    "TA_BB_PERIOD": ("20", "int", "Bollinger period"), "TA_BB_STD": ("2", "float", "Bollinger band width in std devs"),
    "TA_ATR_PERIOD": ("14", "int", "ATR period"),
    "TA_STOCHRSI_PERIOD": ("14", "int", "StochRSI RSI/stoch period"), "TA_STOCHRSI_K": ("3", "int", "StochRSI %K smoothing"),
    "TA_STOCHRSI_D": ("3", "int", "StochRSI %D smoothing"),
    "TA_ADX_PERIOD": ("14", "int", "ADX period"),
    "TA_SWING_LOOKBACK": ("5", "int", "candles each side for a swing high/low"),
    "TA_SWING_COUNT": ("3", "int", "how many recent swing highs/lows to report"),
    # ---------------------------------------------------------------- market snapshot / scanners
    "SNAPSHOT_DEPTH_LIMIT": ("50", "int", "order-book levels market_snapshot fetches"),
    "SNAPSHOT_IMBALANCE_LEVELS": ("20", "int", "levels per side in market_snapshot's book imbalance"),
    "SCAN_TOP": ("15", "int", "rows scan_market returns by default"),
    "SCAN_SORT_BY": ("change", "lower", "scan_market default sort: change, loss, volume, volatility, abs_change"),
    "SCAN_MIN_QUOTE_VOL": ("1000000", "float", "scan_market skips symbols with less 24h quote volume (USDT)"),
    "FUNDING_SCAN_TOP": ("15", "int", "rows per side funding_scan returns by default"),
    "FUNDING_RATE_UNIT": ("percent", "lower", "get_funding_rate fundingRate unit: percent (fraction x 100) or fraction"),
    # ---------------------------------------------------------------- orders / engine
    "DEFAULT_ORDER_TYPE": ("MARKET", "str", "MARKET or LIMIT when open/close position names no order_type"),
    "DEFAULT_TIME_IN_FORCE": ("GTC", "str", "GTC, IOC, FOK or POST_ONLY for LIMIT orders that name none"),
    "QTY_ROUNDING": ("down", "lower", "how sizes are rounded to the symbol step: down, up or nearest"),
    "ORDER_BATCH_CHUNK": ("5", "int", "orders per batch when an oversize order or ladder is split"),
    "LADDER_COUNT": ("5", "int", "orders ladder_orders places when no count is given"),
    "BREAKEVEN_OFFSET_PCT": ("0.05", "float", "price % beyond entry for move_stop_to_breakeven when no offset is given"),
    "TP_LADDER_WAIT_TRIES": ("10", "int", "checks for the fill before an open_position TP ladder is placed"),
    "TP_LADDER_WAIT_SEC": ("1", "float", "seconds between those checks"),
    "LIQ_DEFAULT_MMR": ("0.005", "float", "maintenance margin rate estimate_liquidation uses if no tier matches"),
    "RISK_HIGH_LEVERAGE_WARN": ("25", "float", "leverage at/above which a trade gets a high-leverage warning"),
    "OVERVIEW_ORDERS_LIMIT": ("100", "int", "open orders / TP-SL orders account_overview reads"),
    # ---------------------------------------------------------------- reports / misc tools
    "PERF_DAYS": ("30", "float", "days performance_report covers by default"),
    "PERF_PAGE_SIZE": ("100", "int", "history positions per page in performance_report"),
    "PERF_MAX_ROWS": ("1000", "int", "most closed positions performance_report reads"),
    "JOURNAL_LIMIT": ("20", "int", "rows trade_journal returns by default"),
    "LIVE_BOOK_DEPTH": ("10", "int", "book levels live_snapshot shows"),
    "LIVE_TRADES_SHOWN": ("10", "int", "recent trades live_snapshot shows"),
    "TASK_MIN_INTERVAL_SEC": ("15", "float", "fastest a scheduled task may repeat (seconds)"),
    "CONFIRM_TTL_SEC": ("600", "float", "seconds a pending trade confirmation stays valid"),
    "CHAT_HISTORY_MESSAGES": ("60", "int", "past chat messages sent to the LLM"),
    "TOOL_RESULT_MAX_CHARS": ("12000", "int", "longest tool result kept in the chat (longer is cut)"),
    # ---------------------------------------------------------------- monitor / guard loops
    "ALERT_POLL_SEC": ("5", "float", "seconds between alert checks"),
    "TASKS_POLL_SEC": ("5", "float", "seconds between scheduled-task checks"),
    "AUTO_GUARD_POLL_SEC": ("5", "float", "seconds between auto-guard checks (min AUTO_GUARD_MIN_POLL_SEC)"),
    "AUTO_GUARD_MIN_POLL_SEC": ("3", "float", "floor for AUTO_GUARD_POLL_SEC"),
    "TRAIL_MIN_POLL_SEC": ("0.2", "float", "floor for TRAIL_POLL_SEC"),
    # ---------------------------------------------------------------- Toobit REST transport
    "TOOBIT_LIST_LIMIT": ("1000", "int", "page size for open-order, open plan-order and open TP/SL lists (Toobit max 1000; history lists keep Toobit's own default)"),
    "TOOBIT_BATCH_SIZE": ("10", "int", "orders per v2 batch-orders request"),
    "TOOBIT_HTTP_TIMEOUT_SEC": ("15", "float", "HTTP timeout per Toobit request"),
    "TOOBIT_MAX_RETRIES": ("3", "int", "retries of a read on network error / 5xx / 429 / -1003"),
    "TOOBIT_RETRY_BASE_SEC": ("0.25", "float", "network-error back-off: base x 2^attempt seconds"),
    "TOOBIT_RETRY_MAX_SEC": ("4", "float", "cap on that back-off"),
    "TOOBIT_RATE_ERROR_WAIT_SEC": ("0.5", "float", "wait x attempt after Toobit -1003/-1015 (too many requests)"),
    "TOOBIT_429_DEFAULT_WAIT_SEC": ("1", "float", "HTTP 429 back-off when Toobit gives no reset time"),
    "TOOBIT_429_MIN_WAIT_SEC": ("0.5", "float", "shortest HTTP 429 back-off"),
    "TOOBIT_429_MAX_WAIT_SEC": ("60", "float", "longest HTTP 429 back-off"),
    "TOOBIT_WEIGHT_LIMIT": ("3000", "float", "request-weight budget per TOOBIT_WEIGHT_PERIOD_SEC (docs 3000/min)"),
    "TOOBIT_WEIGHT_PERIOD_SEC": ("60", "float", "window of TOOBIT_WEIGHT_LIMIT"),
    "TOOBIT_ORDER_LIMIT": ("60", "float", "order requests per TOOBIT_ORDER_PERIOD_SEC (docs 60/2s)"),
    "TOOBIT_ORDER_PERIOD_SEC": ("2", "float", "window of TOOBIT_ORDER_LIMIT"),
    "TOOBIT_RATE_HEADROOM": ("0.9", "float", "share of the rate limits J-Rock uses (0.9 = 10% spare)"),
    "TOOBIT_SPEC_TTL_SEC": ("600", "float", "seconds contract specs / trading rules are cached"),
    "TOOBIT_KLINE_DEFAULT_LIMIT": ("100", "int", "candles get_kline returns when no limit is given"),
    "TOOBIT_ORDER_CLIENT_ID_PREFIX": ("ai", "raw", "prefix of generated clientOrderIds for regular orders"),
    "TOOBIT_PLAN_CLIENT_ID_PREFIX": ("ap", "raw", "prefix of generated clientOrderIds for plan orders"),
    # ---------------------------------------------------------------- database (DATABASE_URL)
    "DB_TRANSPORT": ("auto", "lower", "how J-Rock reaches DATABASE_URL: auto (TCP 5432, then Neon HTTPS 443 if TCP fails), tcp, or https (Neon SQL-over-HTTP only)"),
    "DB_CONNECT_TIMEOUT_SEC": ("5", "float", "seconds auto waits for TCP to the database before switching to Neon HTTPS"),
    "DB_TIMEOUT_SEC": ("30", "float", "timeout per database query (TCP socket) or HTTPS request"),
    "DB_HTTP_ENDPOINT": ("", "raw", "Neon SQL-over-HTTP URL; empty = https://api.<host without its first label>/sql, then https://<host>/sql"),
    # ---------------------------------------------------------------- Toobit WebSocket
    "TOOBIT_WS_PING_SEC": ("15", "float", "seconds between WebSocket pings"),
    "TOOBIT_WS_RECONNECT_MIN_SEC": ("1", "float", "first reconnect wait after a WebSocket drop"),
    "TOOBIT_WS_RECONNECT_MAX_SEC": ("30", "float", "cap of the doubling reconnect wait"),
    "TOOBIT_WS_OPEN_TIMEOUT_SEC": ("15", "float", "WebSocket connect timeout"),
    "TOOBIT_WS_CLOSE_TIMEOUT_SEC": ("5", "float", "WebSocket close timeout"),
    "TOOBIT_WS_TRADE_BUFFER": ("500", "int", "recent trades kept per symbol from the trade stream"),
    "TOOBIT_WS_EVENT_QUEUE": ("10000", "int", "account events buffered for notifications"),
}

# Read only when the REST/WS clients are built: `restart` applies them.
RESTART = {"DB_TRANSPORT", "DB_CONNECT_TIMEOUT_SEC", "DB_TIMEOUT_SEC", "DB_HTTP_ENDPOINT", "TOOBIT_HTTP_TIMEOUT_SEC", "TOOBIT_WEIGHT_LIMIT", "TOOBIT_WEIGHT_PERIOD_SEC", "TOOBIT_ORDER_LIMIT",
           "TOOBIT_ORDER_PERIOD_SEC", "TOOBIT_RATE_HEADROOM", "TOOBIT_WS_TRADE_BUFFER", "TOOBIT_WS_EVENT_QUEUE"}

_CHOICES = {
    "TA_KLINE_TYPE": ("LAST_PRICE", "MARK_PRICE"), "SCAN_SORT_BY": ("change", "loss", "volume", "volatility", "abs_change"),
    "FUNDING_RATE_UNIT": ("percent", "fraction"), "DB_TRANSPORT": ("auto", "tcp", "https"), "DEFAULT_ORDER_TYPE": ("MARKET", "LIMIT"),
    "DEFAULT_TIME_IN_FORCE": ("GTC", "IOC", "FOK", "POST_ONLY"), "QTY_ROUNDING": ("down", "up", "nearest"),
}
_warned: set[tuple[str, str]] = set()


def _raw(name: str) -> str | None:
    v = os.getenv(name)
    if v is None:
        return None
    v = v.split("#", 1)[0].strip().strip("\"'")
    return v or None


def _warn(name: str, v: str, why: str) -> None:
    if (name, v) not in _warned:
        _warned.add((name, v))
        log.warning("%s=%r %s; using default %s", name, v, why, TUNABLES[name][0])


def default(name: str) -> str:
    return TUNABLES[name][0]


def num(name: str) -> float:
    d, kind, _ = TUNABLES[name]
    return _f(name, float(d))


def integer(name: str) -> int:
    v = num(name)
    try:
        return int(v)
    except (OverflowError, ValueError):
        return int(float(TUNABLES[name][0]))


def positive(name: str) -> float:
    """num(), but a zero/negative value (which would stall a loop or divide by 0) falls back to the default."""
    v = num(name)
    if v <= 0:
        _warn(name, str(v), "must be > 0")
        return float(TUNABLES[name][0])
    return v


def pos_int(name: str) -> int:
    return max(1, int(positive(name)))


def text(name: str) -> str:
    d, kind, _ = TUNABLES[name]
    v = _raw(name)
    if v is None:
        return d
    v = v.upper() if kind == "str" else v.lower() if kind == "lower" else v
    ch = _CHOICES.get(name)
    if ch and v not in ch:
        _warn(name, v, f"is not one of {ch}")
        return d
    return v


def _iv_ok(iv: str) -> bool:
    return iv in KLINE_INTERVALS


def interval(name: str) -> str:
    d = TUNABLES[name][0]
    v = _raw(name)
    if v is None:
        return d
    if not _iv_ok(v):
        _warn(name, v, f"is not a Toobit interval {KLINE_INTERVALS}")
        return d
    return v


def intervals(name: str) -> list[str]:
    d = TUNABLES[name][0]
    v = _raw(name) or d
    out = [x.strip() for x in v.replace(";", ",").replace(" ", ",").split(",") if x.strip()]
    bad = [x for x in out if not _iv_ok(x)]
    good = [x for x in out if _iv_ok(x)]
    if bad:
        _warn(name, v, f"has intervals Toobit does not offer {bad}")
    if not good:
        return [x for x in d.split(",") if x]
    seen: list[str] = []
    for x in good:
        if x not in seen:
            seen.append(x)
    return seen


def describe() -> dict[str, str]:
    """NAME -> description with the default, for the settings list."""
    return {k: f"{about} (default {d})" for k, (d, _, about) in TUNABLES.items()}


def current() -> dict[str, dict]:
    """Every tunable with its effective value, default and whether it is set."""
    out = {}
    for k, (d, kind, about) in TUNABLES.items():
        if kind in ("int",):
            v: object = integer(k)
        elif kind == "float":
            v = num(k)
        elif kind == "interval":
            v = interval(k)
        elif kind == "intervals":
            v = intervals(k)
        else:
            v = text(k)
        out[k] = {"value": v, "default": d, "set": _raw(k) is not None, "about": about}
    return out
