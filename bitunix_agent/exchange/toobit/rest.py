"""Async REST client for Toobit USDT-M perpetual futures, shaped like the Bitunix client.

Why an adapter: J-Rock's engine, tools and monitor were written against Bitunix (method names, parameter names,
response fields, quantities in base coin). This client keeps that surface:
- same method names (get_tickers, get_kline, place_order, get_pending_positions, place_tpsl_order, ...)
- same parameter names (symbol=BTCUSDT, qty in BASE coin, side BUY/SELL + tradeSide OPEN/CLOSE, positionId)
- same response fields (lastPrice, markPrice, positionId, qty, unrealizedPNL, tpPrice/slPrice, ...)
and translates to Toobit underneath:
- symbols BTCUSDT <-> BTC-SWAP-USDT
- quantities base coin <-> contracts (contracts = base / contractMultiplier, floored to minTradePrecision)
- hedge sides BUY_OPEN / SELL_OPEN / BUY_CLOSE / SELL_CLOSE
- TP/SL trigger LAST_PRICE <-> CONTRACT_PRICE (Toobit's name for the last traded price), MARK_PRICE <-> MARK_PRICE
- Toobit has no positionId; a position is (symbol, side) in hedge mode, so positionId = "BTCUSDT:LONG"

Transport: HMAC-SHA256 signing, timestamp + recvWindow, server-clock sync (GET /api/v1/time) and re-sync on -1021,
weight-based rate limiting (REQUEST_WEIGHT 3000/min, ORDERS 60/2s per the docs) with back-off on HTTP 429,
GET retries on network errors, never a blind resend of a mutating request, DRY_RUN for every mutating call.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from decimal import ROUND_DOWN, Decimal
from typing import Any

import httpx

from ..errors import BitunixAPIError, BitunixNetworkError, ValidationError
from ..symbols import D
from .signing import build_query, compact_json, sign
from .symbols import from_toobit, to_toobit

log = logging.getLogger("toobit.rest")

REST_BASE_URL = "https://api.toobit.com"

# ---------------------------------------------------------------------- Toobit error codes (docs: USDT-M Error Codes)
TOOBIT_ERRORS: dict[int, str] = {
    -1000: "UNKNOWN", -1001: "DISCONNECTED", -1002: "UNAUTHORIZED", -1003: "TOO_MANY_REQUESTS", -1005: "NO_PERMISSION",
    -1006: "UNEXPECTED_RESP (execution status unknown)", -1007: "TIMEOUT (execution status unknown)",
    -1015: "TOO_MANY_ORDERS", -1016: "SERVICE_SHUTTING_DOWN", -1020: "UNSUPPORTED_OPERATION",
    -1021: "INVALID_TIMESTAMP", -1022: "INVALID_SIGNATURE", -1023: "BIND_IP_WHITE_LIST_FIRST",
    -1102: "MANDATORY_PARAM_EMPTY_OR_MALFORMED", -1103: "UNKNOWN_PARAM", -1107: "API_KEY_EMPTY",
    -1111: "BAD_PRECISION", -1120: "BAD_INTERVAL", -1121: "BAD_SYMBOL", -1125: "INVALID_LISTEN_KEY",
    -1130: "INVALID_PARAMETER", -1131: "INSUFFICIENT_BALANCE", -1132: "ORDER_PRICE_TOO_HIGH",
    -1133: "ORDER_PRICE_TOO_SMALL", -1134: "ORDER_PRICE_PRECISION_TOO_LONG", -1135: "ORDER_QUANTITY_TOO_BIG",
    -1136: "ORDER_QUANTITY_TOO_SMALL", -1137: "ORDER_QUANTITY_PRECISION_TOO_LONG", -1138: "ORDER_PRICE_WAVE_EXCEED",
    -1139: "ORDER_HAS_FILLED", -1141: "ORDER_DUPLICATED", -1142: "ORDER_CANCELLED", -1143: "ORDER_NOT_FOUND_ON_ORDER_BOOK",
    -1145: "ORDER_NOT_SUPPORT_CANCELLATION", -1146: "ORDER_CREATION_TIMEOUT", -1149: "CREATE_ORDER_FAILED",
    -1151: "SYMBOL_PROHIBIT_ORDER", -1156: "ORDER_QUANTITY_INVALID", -1157: "SYMBOL_API_TRADING_NOT_AVAILABLE",
    -100010: "Invalid Symbols",
}
TOOBIT_HINTS: dict[int, str] = {
    -1003: "Rate limit hit; the client backs off until X-Api-Limit-Reset-Timestamp. Poll less, use WebSocket data.",
    -1015: "Order rate limit (60 per 2 s) hit; wait and send fewer orders.",
    -1021: "Clock drift; the client re-syncs with GET /api/v1/time and retries once.",
    -1022: "Signature mismatch: check TOOBIT_API_SECRET (and TOOBIT_API_KEY).",
    -1023: "Add this server's IP to the Toobit API key whitelist.",
    -1107: "Set TOOBIT_API_KEY and TOOBIT_API_SECRET.",
    -1121: "Unknown symbol. Use get_trading_pairs (BTCUSDT maps to BTC-SWAP-USDT).",
    -100010: "Unknown symbol. Use get_trading_pairs (BTCUSDT maps to BTC-SWAP-USDT).",
    -1131: "Insufficient balance: reduce qty or leverage need, check get_single_account.available.",
    -1136: "Qty below the contract minimum: check minTradeVolume in get_trading_pairs.",
    -1137: "Qty precision too long: round to basePrecision.",
    -1134: "Price precision too long: round to quotePrecision.",
    -1138: "Price outside the allowed band around mark price (priceProtectScope).",
}
SAFE_RETRY = {-1003, -1015, -1021}   # rejected before execution: safe to retry even for orders

# ---------------------------------------------------------------------- endpoint weights (docs)
W_ORDER = {"/api/v1/futures/order", "/api/v1/futures/batchOrders", "/api/v1/futures/order/update",
           "/api/v1/futures/flashClose", "/api/v1/futures/reversePosition", "/api/v1/futures/position/trading-stop"}
WEIGHTS = {"/api/v1/futures/positions": 5, "/api/v1/futures/balance": 5, "/api/v1/futures/historyOrders": 5,
           "/api/v1/futures/historyPositions": 5, "/api/v1/futures/userTrades": 5, "/api/v1/futures/accountLeverage": 5,
           "/api/v1/futures/commissionRate": 5, "/api/v1/futures/todayPnl": 5, "/api/v1/futures/cancelOrderByIds": 3,
           "/api/v1/futures/position/trading-stop": 3, "/api/v1/futures/order/update": 2,
           "/api/v1/futures/reversePosition": 5, "/quote/v1/contract/ticker/24hr": 40}
KLINE_INTERVALS = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "1w", "1M")
_IV_MS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000, "M": 2_592_000_000}

STOP_TO_TOOBIT = {"LAST_PRICE": "CONTRACT_PRICE", "LAST": "CONTRACT_PRICE", "CONTRACT_PRICE": "CONTRACT_PRICE",
                  "MARK_PRICE": "MARK_PRICE", "MARK": "MARK_PRICE"}
STOP_FROM_TOOBIT = {"CONTRACT_PRICE": "LAST_PRICE", "MARK_PRICE": "MARK_PRICE"}
EFFECTS = {"GTC", "IOC", "FOK", "POST_ONLY"}
STATUS_TO_BITUNIX = {"PENDING_NEW": "INIT", "NEW": "NEW", "PARTIALLY_FILLED": "PART_FILLED", "FILLED": "FILLED",
                     "CANCELED": "CANCELED", "PENDING_CANCEL": "NEW", "REJECTED": "CANCELED"}


class ToobitAPIError(BitunixAPIError):
    """Same shape as BitunixAPIError (so every existing except-clause catches it), with Toobit's code table."""

    def __init__(self, code, msg: str, endpoint: str = "", request: dict | None = None, http_status: int = 200):
        super().__init__(code, msg, endpoint, request, http_status)
        self.official = TOOBIT_ERRORS.get(self.code, "Toobit error")
        self.hint = TOOBIT_HINTS.get(self.code, "")
        Exception.__init__(self, f"[{code}] {msg} ({self.official}) @ {endpoint}" + (f" | fix: {self.hint}" if self.hint else ""))

    @property
    def retryable(self) -> bool:
        return self.code in SAFE_RETRY


class _Bucket:
    """Token bucket: `capacity` units refilled over `period` seconds."""

    def __init__(self, capacity: float, period: float, safety: float = 0.9):
        self.capacity = capacity * safety
        self.rate = self.capacity / period
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self.blocked_until = 0.0
        self.lock = asyncio.Lock()

    async def take(self, n: float = 1) -> None:
        n = min(n, self.capacity)
        async with self.lock:
            while True:
                now = time.monotonic()
                if now < self.blocked_until:
                    await asyncio.sleep(self.blocked_until - now)
                    continue
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= n:
                    self.tokens -= n
                    return
                await asyncio.sleep((n - self.tokens) / self.rate)


def _dec_places(step: Decimal) -> int:
    """0.001 -> 3, 1 -> 0, 10 -> -1 (powers of ten, as every live Toobit contract uses)."""
    return -step.normalize().as_tuple().exponent


def _s(v) -> str | None:
    if v is None or v == "":
        return None
    return format(D(v).normalize(), "f") if not isinstance(v, str) else v


class ToobitREST:
    exchange = "toobit"
    position_mode = "HEDGE"   # Toobit USDT-M positions are always per side (LONG and SHORT); J-Rock runs HEDGE only

    def __init__(self, api_key: str = "", secret_key: str = "", *, base_url: str = REST_BASE_URL, timeout: float = 15.0,
                 max_retries: int = 3, dry_run: bool = False, recv_window: int = 5000, default_stop_type: str = "LAST_PRICE",
                 spec_ttl_sec: float = 600.0, transport: httpx.AsyncBaseTransport | None = None, proxy: str | None = None):
        self.api_key, self.secret_key = api_key, secret_key
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.dry_run = dry_run
        self.recv_window = int(recv_window)
        self.default_stop_type = (default_stop_type or "LAST_PRICE").upper()
        if self.default_stop_type not in STOP_TO_TOOBIT:
            self.default_stop_type = "LAST_PRICE"
        self.clock_offset_ms = 0
        self._clock_synced = False
        self.spec_ttl = spec_ttl_sec
        self._contracts: dict[str, dict] = {}
        self._contracts_at = 0.0
        self.weight = _Bucket(3000, 60)
        self.orders = _Bucket(60, 2)
        kw: dict[str, Any] = {"timeout": timeout, "transport": transport}
        if proxy:
            kw["proxy"] = proxy
        self._http = httpx.AsyncClient(**kw)
        self.on_request = None

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    # ================================================================== transport
    async def sync_clock(self) -> int:
        t0 = time.time()
        data = await self.request("GET", "/api/v1/time", signed=False)
        local = (t0 + time.time()) / 2 * 1000
        self.clock_offset_ms = int(int(data["serverTime"]) - local)
        self._clock_synced = True
        return self.clock_offset_ms

    def _ts(self) -> int:
        return int(time.time() * 1000) + self.clock_offset_ms

    async def request(self, method: str, path: str, *, query: dict | None = None, body: Any = None, signed: bool = True,
                      key: str = "raw", mutating: bool | None = None, client_id: str | None = None) -> Any:
        """Raw Toobit request. query = params (sent in the query string, in this order); body = JSON body (batch only).
        Usable for any Toobit path, including ones added after this build."""
        method = method.upper()
        mutating = method != "GET" if mutating is None else mutating
        params = {k: v for k, v in (query or {}).items() if v is not None}
        if mutating and self.dry_run:
            return {"dry_run": True, "endpoint": key, "method": method, "path": path, "params": params, "body": body,
                    "note": "DRY_RUN is on: nothing was sent to Toobit."}
        if signed and not (self.api_key and self.secret_key):
            raise ToobitAPIError(-1107, "TOOBIT_API_KEY / TOOBIT_API_SECRET not configured", key, params)
        if signed and not self._clock_synced:
            try:
                await self.sync_clock()
            except Exception as e:  # keep going with the local clock
                log.warning("toobit clock sync failed: %s", e)
                self._clock_synced = True
        body_str = compact_json(body) if body is not None else ""
        attempt = 0
        resynced = False
        while True:
            attempt += 1
            await self.weight.take(WEIGHTS.get(path, 1))
            if mutating and path in W_ORDER:
                await self.orders.take(1)
            p = dict(params)
            headers = {"Content-Type": "application/json" if body is not None else "application/x-www-form-urlencoded"}
            if signed:
                p["timestamp"] = self._ts()
                p["recvWindow"] = self.recv_window
            qs = build_query(p)
            if signed:
                qs += ("&" if qs else "") + "signature=" + sign(self.secret_key, qs, body_str)
            if self.api_key:
                headers["X-BB-APIKEY"] = self.api_key
            url = f"{self.base_url}{path}" + (f"?{qs}" if qs else "")
            t0 = time.time()
            try:
                resp = await self._http.request(method, url, headers=headers,
                                                content=body_str.encode("utf-8") if body is not None else None)
            except (httpx.TransportError, httpx.TimeoutException) as e:
                if not mutating and attempt <= self.max_retries:
                    await asyncio.sleep(min(2 ** attempt * 0.25, 4))
                    continue
                raise BitunixNetworkError(key, repr(e), state_unknown=mutating, client_id=client_id) from e
            if self.on_request:
                try:
                    self.on_request({"endpoint": key, "method": method, "path": path, "params": params, "status": resp.status_code,
                                     "ms": int((time.time() - t0) * 1000)})
                except Exception:  # pragma: no cover
                    pass
            if resp.status_code == 429:
                reset = resp.headers.get("X-Api-Limit-Reset-Timestamp")
                wait = 1.0
                try:
                    wait = max(0.5, min((int(reset) - self._ts()) / 1000, 60)) if reset else 1.0
                except ValueError:
                    pass
                self.weight.blocked_until = time.monotonic() + wait
                if attempt <= self.max_retries:
                    log.warning("toobit 429 on %s; backing off %.1fs", key, wait)
                    continue
            try:
                payload = resp.json()
            except ValueError:
                if resp.status_code >= 500 and not mutating and attempt <= self.max_retries:
                    await asyncio.sleep(min(2 ** attempt * 0.25, 4))
                    continue
                if resp.status_code >= 500 and mutating:
                    raise BitunixNetworkError(key, f"HTTP {resp.status_code}: execution status unknown", state_unknown=True,
                                              client_id=client_id)
                why = " (WAF limit or region block)" if resp.status_code == 403 else ""
                raise ToobitAPIError(resp.status_code, f"non-JSON HTTP {resp.status_code}{why}: {resp.text[:200]}", key, params,
                                     resp.status_code)
            code = payload.get("code") if isinstance(payload, dict) else None
            try:
                code = int(code) if code is not None else None
            except (TypeError, ValueError):
                code = None
            ok = resp.status_code < 400 and (code is None or code in (0, 200))
            if ok:
                return payload
            code = code if code is not None else resp.status_code
            err = ToobitAPIError(code, (payload.get("msg") or payload.get("message") or "") if isinstance(payload, dict) else str(payload),
                                 key, params, resp.status_code)
            if code == -1021 and not resynced:
                resynced = True
                try:
                    await self.sync_clock()
                    continue
                except Exception:
                    pass
            if code in (-1003, -1015) and attempt <= self.max_retries:
                await asyncio.sleep(0.5 * attempt)
                continue
            if resp.status_code >= 500 and mutating:
                raise BitunixNetworkError(key, f"HTTP {resp.status_code} {err}: execution status unknown", state_unknown=True,
                                          client_id=client_id)
            raise err

    async def _get(self, path, params=None, signed=False, key="raw"):
        return await self.request("GET", path, query=params, signed=signed, key=key)

    async def _post(self, path, params=None, key="raw", client_id=None):
        return await self.request("POST", path, query=params, signed=True, key=key, client_id=client_id)

    async def _delete(self, path, params=None, key="raw"):
        return await self.request("DELETE", path, query=params, signed=True, key=key)

    # ================================================================== contract specs, symbols, quantities
    async def contracts(self, force: bool = False) -> dict[str, dict]:
        if force or not self._contracts or time.time() - self._contracts_at > self.spec_ttl:
            info = await self._get("/api/v1/exchangeInfo", key="exchangeInfo")
            self._contracts = {c["symbol"]: c for c in info.get("contracts", []) if not c.get("inverse")}
            self._contracts_at = time.time()
        return self._contracts

    async def contract(self, symbol: str) -> dict:
        ts = to_toobit(symbol)
        cs = await self.contracts()
        if ts not in cs:
            cs = await self.contracts(force=True)
        if ts not in cs:
            base = ts.split("-")[0]
            raise ValidationError("symbol", [f"{symbol} ({ts}) is not a Toobit USDT-M contract. Similar: "
                                             f"{[from_toobit(s) for s in cs if base in s][:8]}"])
        return cs[ts]

    def multiplier_cached(self, toobit_symbol: str) -> Decimal | None:
        c = self._contracts.get(toobit_symbol)
        return D(c["contractMultiplier"]) if c else None

    async def to_contracts(self, symbol: str, qty_base, *, allow_zero: bool = False) -> str:
        """Base-coin qty -> contract count, floored to minTradePrecision (never rounds up the user's size)."""
        c = await self.contract(symbol)
        n = (D(qty_base) / D(c["contractMultiplier"])).quantize(D(c.get("minTradePrecision") or "1"), rounding=ROUND_DOWN)
        if n <= 0 and not allow_zero:
            raise ValidationError("qty", [f"qty {qty_base} is below one contract step on {from_toobit(c['symbol'])} "
                                          f"({D(c['contractMultiplier']) * D(c.get('minTradePrecision') or '1')} base)"])
        return format(n.normalize(), "f")

    async def to_base(self, symbol: str, contracts) -> str:
        c = await self.contract(symbol)
        return format((D(contracts or 0) * D(c["contractMultiplier"])).normalize(), "f")

    @staticmethod
    def _filters(c: dict) -> dict:
        return {f.get("filterType"): f for f in c.get("filters", [])}

    def _pair_from_contract(self, c: dict) -> dict:
        """Toobit contract spec -> Bitunix get_trading_pairs row (quantities in base coin)."""
        f = self._filters(c)
        lot, price, lim = f.get("LOT_SIZE", {}), f.get("PRICE_FILTER", {}), f.get("LIMIT_TRADING", {})
        mult = D(c["contractMultiplier"])
        step = max(D(lot.get("stepSize") or mult), mult * D(c.get("minTradePrecision") or "1"))
        tick = D(price.get("tickSize") or c.get("quoteAssetPrecision") or "0.01")
        levs = [int(float(r["maxLeverage"])) for r in c.get("riskLimits", []) if r.get("maxLeverage")]
        status = c.get("status", "")
        return {
            "symbol": from_toobit(c["symbol"]), "base": c.get("underlying", ""), "quote": c.get("marginToken", "USDT"),
            "minTradeVolume": lot.get("minQty", str(step)), "minBuyPriceOffset": "0", "maxSellPriceOffset": "0",
            "maxLimitOrderVolume": lot.get("maxQty", "0"), "maxMarketOrderVolume": lot.get("maxQty", "0"),
            "basePrecision": _dec_places(step), "quotePrecision": _dec_places(tick),
            "maxLeverage": max(levs) if levs else 1, "minLeverage": 1, "defaultLeverage": 1, "defaultMarginMode": "",
            "priceProtectScope": lim.get("buyPriceUpRate", "0"),
            "symbolStatus": {"TRADING": "OPEN", "OPEN_FORBIDDEN": "CANCEL_ONLY", "CLOSE_FORBIDDEN": "OPEN"}.get(status, status),
            "isApiSupported": status != "API_TRADE_FORBIDDEN",
            "maxFundingRate": "0", "minFundingRate": "0", "launchTime": c.get("launchTime"), "delistTime": None,
            "toobitSymbol": c["symbol"], "contractMultiplier": c["contractMultiplier"],
            "minTradePrecision": c.get("minTradePrecision"), "tickSize": str(tick),
        }

    # ================================================================== market data (public)
    async def get_trading_pairs(self, symbols: str | None = None) -> list[dict]:
        cs = await self.contracts(force=True)
        rows = [self._pair_from_contract(c) for c in cs.values() if c["symbol"].endswith("-SWAP-USDT")]
        if symbols:
            want = {to_toobit(s) for s in str(symbols).split(",") if s.strip()}
            rows = [r for r in rows if r["toobitSymbol"] in want]
        return rows

    async def _ticker_row(self, t: dict) -> dict:
        mult = self.multiplier_cached(t.get("s", ""))
        base_vol = str(D(t.get("v") or 0) * mult) if mult is not None else None
        return {"symbol": from_toobit(t.get("s", "")), "lastPrice": t.get("c"), "last": t.get("c"), "open": t.get("o"),
                "high": t.get("h"), "low": t.get("l"), "baseVol": base_vol, "quoteVol": t.get("qv"),
                "bestBid": t.get("b"), "bestAsk": t.get("a"), "priceChange": t.get("pc"), "priceChangePercent": t.get("pcp"),
                "volumeContracts": t.get("v"), "time": t.get("t")}

    async def get_tickers(self, symbols: str | None = None) -> list[dict]:
        await self.contracts()
        syms = [s for s in str(symbols or "").split(",") if s.strip()]
        if len(syms) == 1:
            data = await self._get("/quote/v1/contract/ticker/24hr", {"symbol": to_toobit(syms[0])}, key="get_tickers")
        else:
            data = await self._get("/quote/v1/contract/ticker/24hr", key="get_tickers")
        rows = [await self._ticker_row(t) for t in (data or []) if str(t.get("s", "")).endswith("-SWAP-USDT")]
        if len(syms) > 1:
            want = {from_toobit(to_toobit(s)) for s in syms}
            rows = [r for r in rows if r["symbol"] in want]
        return rows

    async def get_depth(self, symbol: str, limit: str | int | None = None) -> dict:
        c = await self.contract(symbol)
        mult = D(c["contractMultiplier"])
        data = await self._get("/quote/v1/depth", {"symbol": c["symbol"], "limit": int(limit) if limit else None}, key="get_depth")
        conv = lambda side: [[str(p), str(D(q) * mult)] for p, q in (data.get(side) or [])]
        return {"bids": conv("b"), "asks": conv("a"), "time": data.get("t"), "qtyUnit": "base"}

    async def get_kline(self, symbol: str, interval: str, limit: int | None = None, type: str | None = "LAST_PRICE",
                        startTime: int | None = None, endTime: int | None = None) -> list[dict]:
        if interval not in KLINE_INTERVALS:
            raise ValidationError("get_kline", [f"interval {interval!r} is not offered by Toobit; use one of {KLINE_INTERVALS}"])
        c = await self.contract(symbol)
        mult = D(c["contractMultiplier"])
        lim = int(limit or 100)
        if (type or "LAST_PRICE").upper().startswith("MARK"):
            to = int(endTime or self._ts())
            frm = int(startTime or to - lim * _IV_MS[interval[-1]] * int(interval[:-1]))
            res = await self._get("/quote/v1/markPrice/klines", {"symbol": c["symbol"], "interval": interval, "from": frm,
                                                                 "to": to, "limit": lim}, key="get_kline")
            rows = res.get("data", []) if isinstance(res, dict) else res
            out = [{"time": int(k["time"]), "open": k["open"], "high": k["high"], "low": k["low"], "close": k["close"],
                    "baseVol": "0", "quoteVol": "0", "type": "MARK_PRICE"} for k in rows or []]
        else:
            res = await self._get("/quote/v1/klines", {"symbol": c["symbol"], "interval": interval, "startTime": startTime,
                                                       "endTime": endTime, "limit": lim}, key="get_kline")
            out = [{"time": int(k[0]), "open": k[1], "high": k[2], "low": k[3], "close": k[4],
                    "baseVol": str(D(k[5]) * mult), "quoteVol": k[7] if len(k) > 7 else None, "type": "LAST_PRICE"}
                   for k in res or []]
        out.sort(key=lambda k: k["time"])
        return out

    async def get_funding_rate(self, symbol: str) -> dict:
        c = await self.contract(symbol)
        fr, mp, idx = await asyncio.gather(
            self._get("/api/v1/futures/fundingRate", {"symbol": c["symbol"]}, key="get_funding_rate"),
            self._get("/quote/v1/markPrice", {"symbol": c["symbol"]}, key="get_funding_rate"),
            self._get("/quote/v1/index", {"symbol": c.get("indexToken") or from_toobit(c["symbol"])}, key="get_funding_rate"),
            return_exceptions=True)
        if isinstance(fr, Exception):
            raise fr
        if isinstance(mp, Exception):
            raise mp
        f = (fr or [{}])[0]
        index = None
        if isinstance(idx, dict):
            index = next(iter((idx.get("index") or {}).values()), None)
        return {"symbol": from_toobit(c["symbol"]), **_funding_fields(f), "markPrice": mp.get("price"), "indexPrice": index}

    async def get_funding_rate_batch(self) -> list[dict]:
        data = await self._get("/api/v1/futures/fundingRate", key="get_funding_rate_batch")
        return [{"symbol": from_toobit(f["symbol"]), **_funding_fields(f)} for f in data or []
                if str(f.get("symbol", "")).endswith("-SWAP-USDT")]

    async def get_funding_rate_history(self, symbol: str, startTime=None, endTime=None, limit=None) -> list[dict]:
        data = await self._get("/api/v1/futures/historyFundingRate", {"symbol": to_toobit(symbol), "limit": limit},
                               key="get_funding_rate_history")
        rows = [{"symbol": from_toobit(r["symbol"]), "fundingRate": r.get("settleRate"), "fundingTime": int(r["settleTime"]),
                 "period": r.get("period")} for r in data or []]
        if startTime:
            rows = [r for r in rows if r["fundingTime"] >= int(startTime)]
        if endTime:
            rows = [r for r in rows if r["fundingTime"] <= int(endTime)]
        return rows

    async def get_position_tiers(self, symbol: str) -> list[dict]:
        data = await self._get("/api/v1/futures/riskLimits", {"symbol": to_toobit(symbol)}, key="get_position_tiers")
        out, start = [], D(0)
        for r in sorted(data or [], key=lambda r: int(r.get("level", 0))):
            end = D(r.get("value") or r.get("quantity") or 0)
            out.append({"symbol": from_toobit(to_toobit(symbol)), "level": r.get("level"), "startValue": str(start),
                        "endValue": str(end), "leverage": r.get("maxLeverage"),
                        "maintenanceMarginRate": r.get("maintainMargin"), "initialMarginRate": r.get("initialMargin")})
            start = end
        return out

    # ================================================================== account (signed)
    async def get_single_account(self, marginCoin: str = "USDT") -> dict:
        data = await self._get("/api/v1/futures/balance", signed=True, key="get_single_account")
        b = next((x for x in data or [] if x.get("coin") == (marginCoin or "USDT")), {})
        return {"marginCoin": b.get("coin", marginCoin), "available": b.get("availableBalance", "0"),
                "frozen": b.get("orderMargin", "0"), "margin": b.get("positionMargin", "0"), "balance": b.get("balance"),
                "crossUnrealizedPNL": b.get("crossUnRealizedPnl", "0"), "isolationUnrealizedPNL": "0",
                "bonus": b.get("coupon", "0"), "positionMode": "HEDGE", "transfer": None}

    async def get_leverage_margin_mode(self, symbol: str, marginCoin: str = "USDT") -> dict:
        data = await self._get("/api/v1/futures/accountLeverage", {"symbol": to_toobit(symbol)}, signed=True,
                               key="get_leverage_margin_mode")
        r = (data or [{}])[0] if isinstance(data, list) else (data or {})
        mm = {"ISOLATED": "ISOLATION", "CROSSED": "CROSS"}.get(r.get("marginType", ""), r.get("marginType"))
        return {"symbol": from_toobit(to_toobit(symbol)), "marginCoin": marginCoin, "leverage": r.get("leverage"), "marginMode": mm}

    async def change_leverage(self, symbol: str, leverage: int, marginCoin: str = "USDT") -> Any:
        return await self._post("/api/v1/futures/leverage", {"symbol": to_toobit(symbol), "leverage": int(leverage)}, key="change_leverage")

    async def change_margin_mode(self, marginMode: str, symbol: str, marginCoin: str = "USDT") -> Any:
        mt = {"ISOLATION": "ISOLATED", "ISOLATED": "ISOLATED", "CROSS": "CROSS", "CROSSED": "CROSS"}.get(str(marginMode).upper())
        if not mt:
            raise ValidationError("change_margin_mode", [f"marginMode must be ISOLATION or CROSS, got {marginMode!r}"])
        return await self._post("/api/v1/futures/marginType", {"symbol": to_toobit(symbol), "marginType": mt}, key="change_margin_mode")

    async def change_position_mode(self, positionMode: str) -> dict:
        if str(positionMode).upper() != "HEDGE":
            raise ValidationError("change_position_mode", ["J-Rock runs HEDGE mode only; Toobit USDT-M positions are always per side"])
        return {"positionMode": "HEDGE", "note": "Toobit positions are always hedge (LONG and SHORT kept separately); nothing to change."}

    async def adjust_position_margin(self, symbol: str, amount, side: str | None = None, positionId: str | None = None,
                                     marginCoin: str = "USDT") -> Any:
        if positionId:
            symbol, side = _parse_pid(positionId)
        if not side:
            raise ValidationError("adjust_position_margin", ["give side (LONG/SHORT) or positionId"])
        return await self._post("/api/v1/futures/positionMargin", {"symbol": to_toobit(symbol), "side": _pos_side(side),
                                                                   "amount": _s(amount)}, key="adjust_position_margin")

    async def get_trading_settings(self, symbols: str | None = None) -> list[dict]:
        out = []
        for s in [x for x in str(symbols or "").split(",") if x.strip()]:
            fee = await self._get("/api/v1/futures/commissionRate", {"symbol": to_toobit(s)}, signed=True, key="get_trading_settings")
            out.append({"symbol": from_toobit(to_toobit(s)), **(fee or {})})
        return out

    # ================================================================== positions
    async def _position_row(self, p: dict) -> dict:
        sym = from_toobit(p["symbol"])
        qty = await self.to_base(p["symbol"], p.get("position") or 0)
        avg = p.get("avgPrice") or "0"
        return {"positionId": f"{sym}:{p.get('side')}", "symbol": sym, "side": p.get("side"), "qty": qty,
                "availableQty": await self.to_base(p["symbol"], p.get("available") or 0),
                "avgOpenPrice": avg, "entryValue": str(D(qty) * D(avg)), "leverage": p.get("leverage"),
                "margin": p.get("margin"), "marginRate": p.get("marginRate"), "unrealizedPNL": p.get("unrealizedPnL"),
                "realizedPNL": p.get("realizedPnL"), "liqPrice": p.get("flp"), "markPrice": p.get("markPrice"),
                "lastPrice": p.get("lastPrice"), "positionValue": p.get("positionValue"), "profitRate": p.get("profitRate"),
                "marginMode": {"ISOLATED": "ISOLATION", "CROSSED": "CROSS"}.get(p.get("marginType", ""), p.get("marginType")),
                "positionMode": "HEDGE", "contracts": p.get("position")}

    async def get_pending_positions(self, symbol: str | None = None, positionId: str | None = None, **_) -> list[dict]:
        side = None
        if positionId:
            symbol, side = _parse_pid(positionId)
        await self.contracts()
        data = await self._get("/api/v1/futures/positions", {"symbol": to_toobit(symbol) if symbol else None, "side": side},
                               signed=True, key="get_pending_positions")
        rows = [await self._position_row(p) for p in data or [] if D(p.get("position") or 0) != 0]
        if positionId:
            rows = [r for r in rows if r["positionId"] == positionId]
        return rows

    async def get_history_positions(self, symbol: str | None = None, startTime=None, endTime=None, skip: int = 0,
                                    limit: int = 20, positionId: str | None = None, **_) -> dict:
        lim, skip = int(limit or 20), int(skip or 0)
        data = await self._get("/api/v1/futures/historyPositions",
                               {"symbol": to_toobit(symbol) if symbol else None, "startTime": startTime, "endTime": endTime,
                                "limit": min(1000, skip + lim)}, signed=True, key="get_history_positions")
        rows = []
        for p in (data or [])[skip:skip + lim]:
            fee = D(p.get("openFee") or 0) + D(p.get("closeFee") or 0)
            rows.append({"positionId": p.get("id"), "symbol": from_toobit(p.get("symbol", "")), "side": p.get("side"),
                         "qty": p.get("position"), "maxQty": p.get("maxPosition"), "leverage": p.get("leverage"),
                         "marginMode": p.get("marginType"), "entryPrice": p.get("openAvgPrice"), "closePrice": p.get("closeAvgPrice"),
                         "realizedPNL": p.get("realizedPnlWithoutFee", p.get("realizedPnL")), "fee": str(fee), "funding": "0",
                         "realizedPNLNet": p.get("realizedPnL"), "ctime": p.get("openTime"), "mtime": p.get("closeTime"),
                         "status": p.get("status")})
        return {"positionList": rows, "total": len(rows),
                "note": "Toobit: realizedPNL = realizedPnlWithoutFee, fee = openFee + closeFee; funding is not reported per position (0)."}

    # ================================================================== orders
    async def _order_row(self, o: dict) -> dict:
        sym = from_toobit(o.get("symbol", ""))
        ts = o.get("symbol", "")
        side = str(o.get("side", ""))
        direction, _, trade_side = side.partition("_")
        conv = (lambda q: self.to_base(ts, q)) if ts else (lambda q: _aw(q))
        return {"orderId": o.get("orderId"), "clientId": o.get("clientOrderId"), "symbol": sym,
                "qty": await conv(o.get("origQty") or 0), "tradeQty": await conv(o.get("executedQty") or o.get("executeQty") or 0),
                "price": o.get("price"), "avgPrice": o.get("avgPrice"), "side": direction, "tradeSide": trade_side or None,
                "positionSide": _position_side_of(side), "orderType": "MARKET" if o.get("priceType") == "MARKET" else o.get("type"),
                "type": o.get("type"), "effect": o.get("timeInForce"), "leverage": o.get("leverage"),
                "status": STATUS_TO_BITUNIX.get(o.get("status", ""), o.get("status")), "toobitStatus": o.get("status"),
                "ctime": o.get("time"), "mtime": o.get("updateTime"), "stopPrice": o.get("stopPrice"),
                "triggerBy": STOP_FROM_TOOBIT.get(o.get("triggerBy", ""), o.get("triggerBy")), "toobitSide": side}

    def _side(self, side: str, trade_side: str | None, position_id: str | None) -> str:
        """Bitunix HEDGE convention -> Toobit side.
        OPEN: BUY -> BUY_OPEN (long), SELL -> SELL_OPEN (short).
        CLOSE: Bitunix closes a long with side BUY + tradeSide CLOSE (side = the position's side), Toobit closes a long with
        SELL_CLOSE and a short with BUY_CLOSE. positionId (BTCUSDT:LONG) wins when given."""
        s, t = str(side or "").upper(), str(trade_side or "OPEN").upper()
        if s in ("BUY_OPEN", "SELL_OPEN", "BUY_CLOSE", "SELL_CLOSE"):
            return s
        if t == "CLOSE":
            pos = _parse_pid(position_id)[1] if position_id else ("LONG" if s in ("BUY", "LONG") else "SHORT")
            return "SELL_CLOSE" if pos == "LONG" else "BUY_CLOSE"
        if s in ("BUY", "LONG"):
            return "BUY_OPEN"
        if s in ("SELL", "SHORT"):
            return "SELL_OPEN"
        raise ValidationError("place_order", [f"side must be BUY or SELL, got {side!r}"])

    def _trigger(self, stop_type: str | None) -> str:
        return STOP_TO_TOOBIT.get(str(stop_type or self.default_stop_type).upper(), STOP_TO_TOOBIT[self.default_stop_type])

    async def order_params(self, *, symbol: str, qty, side: str, tradeSide: str | None = "OPEN", orderType: str = "MARKET",
                           price=None, effect: str | None = None, clientId: str | None = None, positionId: str | None = None,
                           tpPrice=None, tpStopType=None, tpOrderType=None, tpOrderPrice=None,
                           slPrice=None, slStopType=None, slOrderType=None, slOrderPrice=None, reduceOnly=None, **_) -> dict:
        """Bitunix-style place_order arguments -> Toobit POST /api/v1/futures/order parameters (in signing order)."""
        c = await self.contract(symbol)
        ot = str(orderType or "MARKET").upper()
        if ot not in ("MARKET", "LIMIT"):
            raise ValidationError("place_order", [f"orderType must be MARKET or LIMIT, got {orderType!r}"])
        if ot == "LIMIT" and price is None:
            raise ValidationError("place_order", ["LIMIT order needs price"])
        p: dict[str, Any] = {"symbol": c["symbol"], "side": self._side(side, tradeSide, positionId),
                             # docs: a market order is type LIMIT + priceType MARKET
                             "type": "LIMIT", "quantity": await self.to_contracts(symbol, qty),
                             "priceType": "MARKET" if ot == "MARKET" else "INPUT"}
        if ot == "LIMIT":
            p["price"] = _s(price)
            eff = str(effect or "GTC").upper()
            if eff not in EFFECTS:
                raise ValidationError("place_order", [f"effect must be one of {sorted(EFFECTS)}"])
            p["timeInForce"] = eff
        p["newClientOrderId"] = clientId or ("ai" + uuid.uuid4().hex[:24])
        if tpPrice is not None:
            p["takeProfit"] = _s(tpPrice)
            p["tpTriggerBy"] = self._trigger(tpStopType)
            p["tpOrderType"] = str(tpOrderType or "MARKET").upper()
            if p["tpOrderType"] == "LIMIT":
                p["tpLimitPrice"] = _s(tpOrderPrice if tpOrderPrice is not None else tpPrice)
        if slPrice is not None:
            p["stopLoss"] = _s(slPrice)
            p["slTriggerBy"] = self._trigger(slStopType)
            p["slOrderType"] = str(slOrderType or "MARKET").upper()
            if p["slOrderType"] == "LIMIT":
                p["slLimitPrice"] = _s(slOrderPrice if slOrderPrice is not None else slPrice)
        return p

    async def place_order(self, **kw) -> dict:
        p = await self.order_params(**kw)
        res = await self._post("/api/v1/futures/order", p, key="place_order", client_id=p["newClientOrderId"])
        if isinstance(res, dict) and res.get("dry_run"):
            return res
        return {"orderId": res.get("orderId"), "clientId": res.get("clientOrderId", p["newClientOrderId"]),
                "status": res.get("status"), "toobitSide": p["side"], "contracts": p["quantity"]}

    async def batch_order(self, symbol: str, orderList: list[dict]) -> dict:
        """Toobit batchOrders (max 10, same symbol) has no TP/SL fields: orders carrying TP/SL are placed one by one."""
        plain, single = [], []
        for o in orderList:
            (single if (o.get("tpPrice") is not None or o.get("slPrice") is not None) else plain).append(o)
        success, failure = [], []
        for i in range(0, len(plain), 10):
            items = [await self.order_params(symbol=symbol, **o) for o in plain[i:i + 10]]
            res = await self.request("POST", "/api/v1/futures/batchOrders", body=items, signed=True, key="batch_order")
            if isinstance(res, dict) and res.get("dry_run"):
                success += [{"dry_run": True, "order": it} for it in items]
                continue
            for it, r in zip(items, (res or {}).get("result", [])):
                if int(r.get("code", 200)) == 200 and r.get("order"):
                    success.append({"orderId": r["order"].get("orderId"), "clientId": r["order"].get("clientOrderId")})
                else:
                    failure.append({"clientId": it["newClientOrderId"], "errorCode": r.get("code"), "errorMsg": r.get("msg")})
        for o in single:
            try:
                r = await self.place_order(symbol=symbol, **o)
                success.append(r)
            except BitunixAPIError as e:
                failure.append({"clientId": o.get("clientId"), "errorCode": e.code, "errorMsg": e.msg})
        return {"successList": success, "failureList": failure}

    async def modify_order(self, orderId: str | None = None, clientId: str | None = None, qty=None, price=None,
                           symbol: str | None = None, **_) -> Any:
        p: dict[str, Any] = {"orderId": orderId, "origClientOrderId": None if orderId else clientId, "type": "LIMIT"}
        if qty is not None:
            if not symbol:
                raise ValidationError("modify_order", ["give symbol together with qty (qty is converted to contracts)"])
            p["quantity"] = await self.to_contracts(symbol, qty)
        if price is not None:
            p["priceType"], p["price"] = "INPUT", _s(price)
        return await self._post("/api/v1/futures/order/update", p, key="modify_order")

    async def get_order_detail(self, orderId: str | None = None, clientId: str | None = None, type: str | None = None) -> dict:
        o = await self._get("/api/v1/futures/order", {"orderId": orderId, "origClientOrderId": None if orderId else clientId,
                                                      "type": type}, signed=True, key="get_order_detail")
        await self.contracts()
        return await self._order_row(o or {})

    async def get_pending_orders(self, symbol: str | None = None, orderId=None, clientId=None, limit: int | None = None,
                                 **_) -> dict:
        await self.contracts()
        data = await self._get("/api/v1/futures/openOrders", {"symbol": to_toobit(symbol) if symbol else None,
                                                              "type": "LIMIT", "limit": limit}, signed=True, key="get_pending_orders")
        rows = [await self._order_row(o) for o in data or []]
        if orderId:
            rows = [r for r in rows if str(r["orderId"]) == str(orderId)]
        if clientId:
            rows = [r for r in rows if r["clientId"] == clientId]
        return {"orderList": rows, "total": len(rows)}

    async def get_history_orders(self, symbol: str | None = None, startTime=None, endTime=None, limit: int | None = None,
                                 orderId=None, type: str | None = None, **_) -> dict:
        await self.contracts()
        data = await self._get("/api/v1/futures/historyOrders", {"symbol": to_toobit(symbol) if symbol else None,
                                                                 "orderId": orderId, "type": type, "startTime": startTime,
                                                                 "endTime": endTime, "limit": limit}, signed=True,
                               key="get_history_orders")
        rows = [await self._order_row(o) for o in data or []]
        return {"orderList": rows, "total": len(rows)}

    async def get_history_trades(self, symbol: str | None = None, startTime=None, endTime=None, limit: int | None = None,
                                 orderId=None, **_) -> dict:
        if not symbol:
            raise ValidationError("get_history_trades", ["Toobit needs symbol for the trade list"])
        c = await self.contract(symbol)
        data = await self._get("/api/v1/futures/userTrades", {"symbol": c["symbol"], "startTime": startTime, "endTime": endTime,
                                                              "limit": limit}, signed=True, key="get_history_trades")
        rows = []
        for t in data or []:
            if orderId and str(t.get("orderId")) != str(orderId):
                continue
            direction, _, trade_side = str(t.get("side", "")).partition("_")
            rows.append({"tradeId": t.get("id"), "orderId": t.get("orderId"), "symbol": from_toobit(t.get("symbol", "")),
                         "qty": await self.to_base(c["symbol"], t.get("qty") or 0), "price": t.get("price"),
                         "side": direction, "tradeSide": trade_side, "fee": t.get("commission"),
                         "realizedPNL": t.get("realizedPnl"), "roleType": "MAKER" if t.get("isMaker") else "TAKER",
                         "ctime": t.get("time")})
        return {"tradeList": rows, "total": len(rows)}

    async def cancel_orders(self, symbol: str | None = None, orderList: list[dict] | None = None) -> dict:
        ids = [str(o.get("orderId")) for o in orderList or [] if o.get("orderId")]
        cids = [o.get("clientId") for o in orderList or [] if not o.get("orderId") and o.get("clientId")]
        success, failure = [], []
        if ids:
            res = await self._delete("/api/v1/futures/cancelOrderByIds", {"ids": ",".join(ids)}, key="cancel_orders")
            failed = {str(r.get("orderId")): r.get("code") for r in (res or {}).get("result", []) or []} if isinstance(res, dict) else {}
            for i in ids:
                (failure.append({"orderId": i, "errorCode": failed[i]}) if i in failed else success.append({"orderId": i}))
        for cid in cids:
            try:
                await self._delete("/api/v1/futures/order", {"origClientOrderId": cid, "type": "LIMIT"}, key="cancel_orders")
                success.append({"clientId": cid})
            except BitunixAPIError as e:
                failure.append({"clientId": cid, "errorCode": e.code, "errorMsg": e.msg})
        return {"successList": success, "failureList": failure}

    async def cancel_all_orders(self, symbol: str | None = None) -> dict:
        if symbol:
            ts = to_toobit(symbol)
            res = [await self._delete("/api/v1/futures/batchOrders", {"symbol": ts, "side": side}, key="cancel_all_orders")
                   for side in ("BUY", "SELL")]
            return {"symbol": from_toobit(ts), "result": res}
        pending = (await self.get_pending_orders(limit=1000))["orderList"]
        return await self.cancel_orders(orderList=[{"orderId": o["orderId"]} for o in pending])

    async def flash_close_position(self, positionId: str, clientId: str | None = None) -> Any:
        sym, side = _parse_pid(positionId)
        return await self._post("/api/v1/futures/flashClose", {"symbol": to_toobit(sym), "side": side, "clientOrderId": clientId},
                                key="flash_close_position")

    async def close_all_position(self, symbol: str | None = None) -> list:
        out = []
        for p in await self.get_pending_positions(symbol):
            out.append({"positionId": p["positionId"], "result": await self.flash_close_position(p["positionId"])})
        return out

    # ================================================================== TP/SL
    async def _tpsl_row(self, o: dict) -> dict:
        ot = str(o.get("orderType") or o.get("planOrderType") or "")
        sym = from_toobit(o.get("symbol", ""))
        side = "LONG" if "_LONG_" in ot else "SHORT" if "_SHORT_" in ot else None
        qty = D(o.get("origQty") or 0)
        q = None if qty == 0 else await self.to_base(o["symbol"], qty)
        trig = STOP_FROM_TOOBIT.get(o.get("triggerBy", ""), o.get("triggerBy"))
        otype = "LIMIT" if D(o.get("price") or 0) > 0 else "MARKET"
        row = {"id": o.get("orderId"), "orderId": o.get("orderId"), "clientId": o.get("clientOrderId"), "symbol": sym,
               "positionId": f"{sym}:{side}" if side else None, "side": side, "status": o.get("status"),
               "tpPrice": None, "tpStopType": None, "tpOrderType": None, "tpOrderPrice": None, "tpQty": None,
               "slPrice": None, "slStopType": None, "slOrderType": None, "slOrderPrice": None, "slQty": None,
               "ctime": o.get("time"), "toobitOrderType": ot, "trailing": int(o.get("triggerType") or 0) == 1}
        leg = "tp" if ot.endswith("_PROFIT") else "sl" if ot.endswith("_LOSS") else None
        if leg:
            row.update({f"{leg}Price": o.get("stopPrice"), f"{leg}StopType": trig, f"{leg}OrderType": otype,
                        f"{leg}OrderPrice": o.get("price") if otype == "LIMIT" else None, f"{leg}Qty": q})
        return row

    async def get_pending_tpsl_orders(self, symbol: str | None = None, positionId: str | None = None, side: str | None = None,
                                      limit: int | None = None, **_) -> list[dict]:
        if positionId:
            symbol, side = _parse_pid(positionId)
        await self.contracts()
        data = await self._get("/api/v1/futures/openOrders", {"symbol": to_toobit(symbol) if symbol else None,
                                                              "type": "STOP_PROFIT_LOSS", "limit": limit}, signed=True,
                               key="get_pending_tpsl_orders")
        rows = [await self._tpsl_row(o) for o in data or [] if str(o.get("orderType", "")).startswith("STOP_")
                and o.get("orderType") != "STOP_COMMON"]
        if side:
            rows = [r for r in rows if r["side"] == _pos_side(side)]
        return rows

    async def get_history_tpsl_orders(self, symbol: str | None = None, startTime=None, endTime=None, limit=None, **_) -> list[dict]:
        await self.contracts()
        data = await self._get("/api/v1/futures/historyOrders", {"symbol": to_toobit(symbol) if symbol else None, "type": "STOP",
                                                                 "startTime": startTime, "endTime": endTime, "limit": limit},
                               signed=True, key="get_history_tpsl_orders")
        return [await self._tpsl_row(o) for o in data or [] if str(o.get("orderType", "")).endswith(("_PROFIT", "_LOSS"))]

    async def _trading_stop(self, symbol: str, side: str, *, tp=None, tp_type=None, tp_size=None, sl=None, sl_type=None,
                            sl_size=None, key: str) -> Any:
        if tp is None and sl is None:
            raise ValidationError(key, ["give tpPrice and/or slPrice"])
        p: dict[str, Any] = {"symbol": to_toobit(symbol), "side": _pos_side(side)}
        if tp is not None:
            p["takeProfit"] = _s(tp)
            p["tpTriggerBy"] = self._trigger(tp_type)
            if tp_size is not None:
                p["tpSize"] = await self.to_contracts(symbol, tp_size)
        if sl is not None:
            p["stopLoss"] = _s(sl)
            p["slTriggerBy"] = self._trigger(sl_type)
            if sl_size is not None:
                p["slSize"] = await self.to_contracts(symbol, sl_size)
        return await self._post("/api/v1/futures/position/trading-stop", p, key=key)

    async def place_position_tpsl_order(self, symbol: str, positionId: str, tpPrice=None, tpStopType=None, slPrice=None,
                                        slStopType=None) -> Any:
        """Whole-position TP/SL (Toobit trading-stop without tpSize/slSize = full position)."""
        sym, side = _parse_pid(positionId)
        return await self._trading_stop(symbol or sym, side, tp=tpPrice, tp_type=tpStopType, sl=slPrice, sl_type=slStopType,
                                        key="place_position_tpsl_order")

    async def modify_position_tpsl_order(self, symbol: str, positionId: str, tpPrice=None, tpStopType=None, slPrice=None,
                                         slStopType=None) -> dict:
        """Change the whole-position TP and/or SL: an existing full-position leg is amended (order/update), a missing leg is
        placed with trading-stop. One SL and one TP per position, never a duplicate."""
        sym, side = _parse_pid(positionId)
        existing = [o for o in await self.get_pending_tpsl_orders(positionId=positionId) if not o["tpQty"] and not o["slQty"]]
        out: dict[str, Any] = {}
        for leg, price, stype in (("tp", tpPrice, tpStopType), ("sl", slPrice, slStopType)):
            if price is None:
                continue
            cur = next((o for o in existing if o.get(f"{leg}Price") is not None), None)
            if cur:
                out[leg] = await self._post("/api/v1/futures/order/update", {
                    "orderId": cur["orderId"], "type": "STOP_PROFIT_LOSS", "stopPrice": _s(price),
                    "triggerBy": self._trigger(stype)}, key="modify_position_tpsl_order")
            else:
                kw = {"tp": price, "tp_type": stype} if leg == "tp" else {"sl": price, "sl_type": stype}
                out[leg] = await self._trading_stop(symbol or sym, side, key="modify_position_tpsl_order", **kw)
        if not out:
            raise ValidationError("modify_position_tpsl_order", ["give tpPrice and/or slPrice"])
        return out

    async def place_tpsl_order(self, symbol: str, positionId: str, tpPrice=None, tpStopType=None, tpOrderType=None,
                               tpOrderPrice=None, tpQty=None, slPrice=None, slStopType=None, slOrderType=None,
                               slOrderPrice=None, slQty=None) -> Any:
        """Partial TP/SL (Toobit trading-stop with tpSize/slSize in contracts). Toobit's trading-stop has no limit price,
        so LIMIT TP/SL orders are rejected here instead of silently becoming market orders."""
        if str(tpOrderType or "MARKET").upper() == "LIMIT" or str(slOrderType or "MARKET").upper() == "LIMIT":
            raise ValidationError("place_tpsl_order", ["Toobit position TP/SL (trading-stop) triggers market orders only; "
                                                       "use tpOrderType/slOrderType MARKET"])
        sym, side = _parse_pid(positionId)
        return await self._trading_stop(symbol or sym, side, tp=tpPrice, tp_type=tpStopType, tp_size=tpQty, sl=slPrice,
                                        sl_type=slStopType, sl_size=slQty, key="place_tpsl_order")

    async def modify_tpsl_order(self, orderId: str, tpPrice=None, tpStopType=None, slPrice=None, slStopType=None,
                                tpQty=None, slQty=None, symbol: str | None = None, **_) -> Any:
        """Toobit TP and SL are separate orders: amend the one orderId names (give tpPrice for a TP order, slPrice for an SL)."""
        price, stype, qty = (tpPrice, tpStopType, tpQty) if tpPrice is not None else (slPrice, slStopType, slQty)
        if price is None:
            raise ValidationError("modify_tpsl_order", ["give tpPrice (TP order) or slPrice (SL order)"])
        p: dict[str, Any] = {"orderId": orderId, "type": "STOP_PROFIT_LOSS", "stopPrice": _s(price),
                             "triggerBy": self._trigger(stype)}
        if qty is not None:
            if not symbol:
                raise ValidationError("modify_tpsl_order", ["give symbol together with a qty (converted to contracts)"])
            p["quantity"] = await self.to_contracts(symbol, qty)
        return await self._post("/api/v1/futures/order/update", p, key="modify_tpsl_order")

    async def cancel_tpsl_order(self, orderId: str, symbol: str | None = None) -> Any:
        return await self._delete("/api/v1/futures/order", {"orderId": orderId, "type": "STOP"}, key="cancel_tpsl_order")

    # ================================================================== user data stream
    async def create_listen_key(self) -> str:
        res = await self.request("POST", "/api/v1/listenKey", signed=True, key="listenKey", mutating=False)
        return res["listenKey"]

    async def keepalive_listen_key(self, listen_key: str) -> Any:
        return await self.request("PUT", "/api/v1/listenKey", query={"listenKey": listen_key}, signed=True, key="listenKey",
                                  mutating=False)

    async def close_listen_key(self, listen_key: str) -> Any:
        return await self.request("DELETE", "/api/v1/listenKey", query={"listenKey": listen_key}, signed=True, key="listenKey",
                                  mutating=False)

    # ================================================================== generic entry used by the api_* tools
    SUPPORTED = ("get_trading_pairs", "get_tickers", "get_depth", "get_kline", "get_funding_rate", "get_funding_rate_batch",
                 "get_funding_rate_history", "get_position_tiers", "get_single_account", "get_leverage_margin_mode",
                 "change_leverage", "change_margin_mode", "change_position_mode", "adjust_position_margin",
                 "get_trading_settings", "get_pending_positions", "get_history_positions", "place_order", "batch_order",
                 "modify_order", "get_order_detail", "get_pending_orders", "get_history_orders", "get_history_trades",
                 "cancel_orders", "cancel_all_orders", "flash_close_position", "close_all_position", "get_pending_tpsl_orders",
                 "get_history_tpsl_orders", "place_position_tpsl_order", "modify_position_tpsl_order", "place_tpsl_order",
                 "modify_tpsl_order", "cancel_tpsl_order")

    async def call(self, key: str, params: dict | None = None) -> Any:
        if key not in self.SUPPORTED:
            raise ValidationError(key, [f"{key} has no Toobit equivalent; use raw_request with a Toobit path"])
        params = {k: v for k, v in (params or {}).items() if v is not None}
        return await getattr(self, key)(**params)


# ---------------------------------------------------------------------- helpers
async def _aw(v):
    return v


def _pos_side(side: str) -> str:
    s = str(side or "").upper()
    if s in ("LONG", "BUY"):
        return "LONG"
    if s in ("SHORT", "SELL"):
        return "SHORT"
    raise ValidationError("side", [f"side must be LONG or SHORT, got {side!r}"])


def _parse_pid(position_id: str | None) -> tuple[str, str]:
    """'BTCUSDT:LONG' -> ('BTCUSDT', 'LONG'). Toobit has no position ids; J-Rock builds them from symbol + side."""
    if not position_id or ":" not in str(position_id):
        raise ValidationError("positionId", [f"Toobit positionId looks like BTCUSDT:LONG, got {position_id!r}"])
    sym, side = str(position_id).rsplit(":", 1)
    return sym, _pos_side(side)


def _position_side_of(toobit_side: str) -> str | None:
    return {"BUY_OPEN": "LONG", "SELL_CLOSE": "LONG", "SELL_OPEN": "SHORT", "BUY_CLOSE": "SHORT"}.get(toobit_side)


def _funding_fields(f: dict) -> dict:
    """Toobit returns the funding rate as a plain fraction; J-Rock's get_funding_rate convention (from Bitunix) is percent
    units, so fundingRate = fraction x 100 and the raw fraction is kept in fundingRateFraction."""
    rate = f.get("rate")
    period = str(f.get("period") or "")
    return {"fundingRate": str(D(rate) * 100) if rate not in (None, "") else None, "fundingRateFraction": rate,
            "fundingInterval": int(period[:-1]) if period[:-1].isdigit() else period or None,
            "nextFundingTime": f.get("nextFundingTime"), "fundingRateCap": f.get("fundingRateCap"),
            "fundingRateFloor": f.get("fundingRateFloor")}
