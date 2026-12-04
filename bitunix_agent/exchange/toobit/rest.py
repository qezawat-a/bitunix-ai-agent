"""Async REST client for Toobit USDT-M perpetual futures (API v2 for orders, plan orders and TP/SL; v1 where v2 has no
equivalent).

J-Rock's engine, tools and monitor use one internal call surface (method names, parameter names, response fields,
quantities in base coin). This client keeps that surface and translates to Toobit underneath:
- symbols BTCUSDT <-> BTC-SWAP-USDT
- quantities base coin <-> contracts (contracts = base / contractMultiplier, floored to minTradePrecision)
- hedge positions: v2 side BUY/SELL + positionSide LONG/SHORT (open long = BUY+LONG, close long = SELL+LONG,
  open short = SELL+SHORT, close short = BUY+SHORT)
- TP/SL trigger LAST_PRICE <-> CONTRACT_PRICE (Toobit's name for the last traded price), MARK_PRICE <-> MARK_PRICE
- Toobit has no positionId; a position is (symbol, side) in hedge mode, so positionId = "BTCUSDT:LONG"

API versions (docs: https://api-docs.toobit.com/api/usdt-m-api-v2.html, changelog 2026-04-24 and 2026-11-17):
- v2 /api/v2/futures/*: new/batch/update/cancel/query regular orders, open/history orders, user trades, plan orders
  (algo-order STOP / STOP_MARKET), TP/SL query/update/cancel (algo-order with stopCategory=STOP_PROFIT_LOSS), leverage.
  v2 answers are wrapped as {"code": 200, "msg": "success", "data": ...}; the client returns `data`.
- v1 (no v2 equivalent): market data (/quote/v1/*, exchangeInfo, funding, risk limits, time), balance, positions,
  history positions, leverage/margin-type query, margin type, position margin, commission rate, flash close,
  position TP/SL creation (/api/v1/futures/position/trading-stop: the v2 docs say there is no v2 creation endpoint),
  user-data-stream listenKey.

Transport: HMAC-SHA256 signing (totalParams = queryString + body; v2 JSON bodies are compact and signed byte-for-byte
after the query string with no '&'), timestamp + recvWindow, server-clock sync (GET /api/v1/time) and re-sync on -1021,
weight-based rate limiting (REQUEST_WEIGHT 3000/min, ORDERS 60/2s per the docs) with back-off on HTTP 429,
GET retries on network errors, never a blind resend of a mutating request, DRY_RUN for every mutating call.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal
from typing import Any

import httpx

from ... import tunables as T
from ..errors import ExchangeAPIError, ExchangeNetworkError, ValidationError
from ..symbols import D
from .signing import build_query, compact_json, sign
from .symbols import from_toobit, to_toobit

log = logging.getLogger("toobit.rest")

REST_BASE_URL = "https://api.toobit.com"

# ---------------------------------------------------------------------- v2 paths (docs: Account & Trades (v2))
V2 = "/api/v2/futures"
P_ORDER = f"{V2}/order"                       # POST new, GET one, DELETE one
P_BATCH = f"{V2}/batch-orders"                # POST batch new (JSON array body), DELETE cancel by symbol(s)
P_ORDER_UPDATE = f"{V2}/order/update"
P_OPEN_ORDERS = f"{V2}/open-orders"
P_HISTORY_ORDERS = f"{V2}/history-orders"
P_USER_TRADES = f"{V2}/user-trades"
P_ALGO = f"{V2}/algo-order"                   # POST new plan order, GET one, DELETE one (plan or TP/SL)
P_ALGO_UPDATE = f"{V2}/algo-order/update"
P_OPEN_ALGO = f"{V2}/open-algo-orders"
P_HISTORY_ALGO = f"{V2}/history-algo-orders"
P_BATCH_CANCEL_ALGO = f"{V2}/batch-cancel-algo-orders"
P_LEVERAGE = f"{V2}/leverage"
# v2 POSTs whose business parameters go in a compact JSON body (the docs' "JSON Request Body Signing Examples (API v2)"
# use a JSON body for new order and batch orders); every other call sends its parameters in the query string.
V2_JSON_BODY = {P_ORDER, P_BATCH}

# ---------------------------------------------------------------------- v1 paths still used (no v2 equivalent)
P_TRADING_STOP = "/api/v1/futures/position/trading-stop"

# ---------------------------------------------------------------------- endpoint weights (docs)
W_ORDER = {("POST", P_ORDER), ("POST", P_BATCH), ("POST", P_ORDER_UPDATE), ("POST", P_ALGO), ("POST", P_ALGO_UPDATE),
           ("POST", "/api/v1/futures/flashClose"), ("POST", P_TRADING_STOP)}
WEIGHTS = {("POST", P_BATCH): 2, ("DELETE", P_BATCH): 3, ("POST", P_ORDER_UPDATE): 2, ("GET", P_HISTORY_ORDERS): 5,
           ("GET", P_USER_TRADES): 5, ("POST", P_ALGO_UPDATE): 2, ("GET", P_HISTORY_ALGO): 5,
           ("DELETE", P_BATCH_CANCEL_ALGO): 3,
           ("GET", "/api/v1/futures/positions"): 5, ("GET", "/api/v1/futures/balance"): 5,
           ("GET", "/api/v1/futures/historyPositions"): 5, ("GET", "/api/v1/futures/accountLeverage"): 5,
           ("GET", "/api/v1/futures/commissionRate"): 5, ("GET", "/api/v1/futures/todayPnl"): 5,
           ("POST", P_TRADING_STOP): 3, ("GET", "/quote/v1/contract/ticker/24hr"): 40}
KLINE_INTERVALS = T.KLINE_INTERVALS   # protocol constant (docs); which ones J-Rock analyses is a setting
_IV_MS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000, "M": 2_592_000_000}
PAGE_MAX = 1000   # largest page the v2 list endpoints accept (docs: limit max 1000); TOOBIT_LIST_LIMIT sets the default


def page_max() -> int:
    """Default page size J-Rock requests for open-order lists (TOOBIT_LIST_LIMIT, default 1000, capped at PAGE_MAX)."""
    return min(T.pos_int("TOOBIT_LIST_LIMIT"), PAGE_MAX)


def _client_id(setting: str) -> str:
    return T.text(setting) + uuid.uuid4().hex[:24]

STOP_TO_TOOBIT = {"LAST_PRICE": "CONTRACT_PRICE", "LAST": "CONTRACT_PRICE", "CONTRACT_PRICE": "CONTRACT_PRICE",
                  "MARK_PRICE": "MARK_PRICE", "MARK": "MARK_PRICE"}
STOP_FROM_TOOBIT = {"CONTRACT_PRICE": "LAST_PRICE", "MARK_PRICE": "MARK_PRICE"}
EFFECTS = {"GTC", "IOC", "FOK", "POST_ONLY"}
STATUS_MAP = {"PENDING_NEW": "INIT", "NEW": "NEW", "PARTIALLY_FILLED": "PART_FILLED", "FILLED": "FILLED",
              "CANCELED": "CANCELED", "PENDING_CANCEL": "NEW", "REJECTED": "CANCELED"}
# v1 combined hedge side -> v2 (side, positionSide) (docs: Basic information > Order side, the v1/v2 table)
V1_TO_V2_SIDE = {"BUY_OPEN": ("BUY", "LONG"), "SELL_OPEN": ("SELL", "SHORT"), "BUY_CLOSE": ("BUY", "SHORT"),
                 "SELL_CLOSE": ("SELL", "LONG")}
NOT_FOUND = {-2013, -1143}
_ROUNDING = {"down": ROUND_DOWN, "up": ROUND_UP, "nearest": ROUND_HALF_UP}

ToobitAPIError = ExchangeAPIError   # Toobit's error answer (code table in exchange/errors.py)


class _Bucket:
    """Token bucket: `capacity` units refilled over `period` seconds."""

    def __init__(self, capacity: float, period: float, safety: float = 0.9):
        capacity, period, safety = max(capacity, 1e-9), max(period, 1e-9), min(max(safety, 0.01), 1.0)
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

    def __init__(self, api_key: str = "", secret_key: str = "", *, base_url: str = REST_BASE_URL, timeout: float | None = None,
                 max_retries: int | None = None, dry_run: bool = False, recv_window: int = 5000, default_stop_type: str = "LAST_PRICE",
                 spec_ttl_sec: float | None = None, transport: httpx.AsyncBaseTransport | None = None, proxy: str | None = None):
        """timeout / max_retries / spec_ttl_sec: None = the settings TOOBIT_HTTP_TIMEOUT_SEC / TOOBIT_MAX_RETRIES /
        TOOBIT_SPEC_TTL_SEC (the last two read live). Rate limits: TOOBIT_WEIGHT_* / TOOBIT_ORDER_* / TOOBIT_RATE_HEADROOM."""
        self.api_key, self.secret_key = api_key, secret_key
        self.base_url = base_url.rstrip("/")
        self._max_retries = max_retries
        self.dry_run = dry_run
        self.recv_window = int(recv_window)
        self.default_stop_type = (default_stop_type or "LAST_PRICE").upper()
        if self.default_stop_type not in STOP_TO_TOOBIT:
            self.default_stop_type = "LAST_PRICE"
        self.clock_offset_ms = 0
        self._clock_synced = False
        self._spec_ttl = spec_ttl_sec
        self._contracts: dict[str, dict] = {}
        self._contracts_at = 0.0
        headroom = T.positive("TOOBIT_RATE_HEADROOM")
        self.weight = _Bucket(T.positive("TOOBIT_WEIGHT_LIMIT"), T.positive("TOOBIT_WEIGHT_PERIOD_SEC"), headroom)
        self.orders = _Bucket(T.positive("TOOBIT_ORDER_LIMIT"), T.positive("TOOBIT_ORDER_PERIOD_SEC"), headroom)
        kw: dict[str, Any] = {"timeout": timeout if timeout is not None else T.positive("TOOBIT_HTTP_TIMEOUT_SEC"),
                              "transport": transport}
        if proxy == "direct":
            kw["trust_env"] = False          # TOOBIT_PROXY=direct: ignore HTTPS_PROXY / HTTP_PROXY
        elif proxy:
            kw["proxy"] = proxy
        self._http = httpx.AsyncClient(**kw)
        self.on_request = None

    @property
    def max_retries(self) -> int:
        return self._max_retries if self._max_retries is not None else max(0, T.integer("TOOBIT_MAX_RETRIES"))

    @max_retries.setter
    def max_retries(self, v: int | None) -> None:
        self._max_retries = v

    @property
    def spec_ttl(self) -> float:
        return self._spec_ttl if self._spec_ttl is not None else T.num("TOOBIT_SPEC_TTL_SEC")

    @spec_ttl.setter
    def spec_ttl(self, v: float | None) -> None:
        self._spec_ttl = v

    @staticmethod
    def _backoff(attempt: int) -> float:
        return max(0.0, min(2 ** attempt * T.num("TOOBIT_RETRY_BASE_SEC"), T.num("TOOBIT_RETRY_MAX_SEC")))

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
        """Raw Toobit request. query = params (sent in the query string, in this order); body = JSON body (v2 new order /
        batch orders), sent compact and signed after the query string. A v2 answer {"code": 200, "data": ...} returns its
        `data`. Usable for any Toobit path, including ones added after this build."""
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
            await self.weight.take(WEIGHTS.get((method, path), 1))
            if mutating and (method, path) in W_ORDER:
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
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                raise ExchangeNetworkError(key, repr(e), state_unknown=mutating, client_id=client_id) from e
            if self.on_request:
                try:
                    self.on_request({"endpoint": key, "method": method, "path": path, "params": params, "status": resp.status_code,
                                     "ms": int((time.time() - t0) * 1000)})
                except Exception:  # pragma: no cover
                    pass
            if resp.status_code == 429:
                reset = resp.headers.get("X-Api-Limit-Reset-Timestamp")
                dflt = T.num("TOOBIT_429_DEFAULT_WAIT_SEC")
                wait = dflt
                try:
                    wait = max(T.num("TOOBIT_429_MIN_WAIT_SEC"),
                               min((int(reset) - self._ts()) / 1000, T.num("TOOBIT_429_MAX_WAIT_SEC"))) if reset else dflt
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
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                if resp.status_code >= 500 and mutating:
                    raise ExchangeNetworkError(key, f"HTTP {resp.status_code}: execution status unknown", state_unknown=True,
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
                if path.startswith("/api/v2/") and isinstance(payload, dict) and "code" in payload:
                    return payload.get("data")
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
                await asyncio.sleep(max(0.0, T.num("TOOBIT_RATE_ERROR_WAIT_SEC")) * attempt)
                continue
            if resp.status_code >= 500 and mutating:
                raise ExchangeNetworkError(key, f"HTTP {resp.status_code} {err}: execution status unknown", state_unknown=True,
                                          client_id=client_id)
            raise err

    async def _get(self, path, params=None, signed=False, key="raw"):
        return await self.request("GET", path, query=params, signed=signed, key=key)

    async def _post(self, path, params=None, key="raw", client_id=None):
        if path in V2_JSON_BODY:
            body = {k: v for k, v in (params or {}).items() if v is not None}
            return await self.request("POST", path, body=body, signed=True, key=key, client_id=client_id)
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
        """Base-coin qty -> contract count on the minTradePrecision step, rounded by QTY_ROUNDING (default down: never rounds
        up the user's size)."""
        c = await self.contract(symbol)
        n = (D(qty_base) / D(c["contractMultiplier"])).quantize(D(c.get("minTradePrecision") or "1"),
                                                                    rounding=_ROUNDING[T.text("QTY_ROUNDING")])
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
        """Toobit contract spec -> J-Rock get_trading_pairs row (quantities in base coin)."""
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
        lim = int(limit or T.pos_int("TOOBIT_KLINE_DEFAULT_LIMIT"))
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
        """v2 POST /api/v2/futures/leverage (leverage is a string in the request; data = {symbolId, leverage})."""
        return await self._post(P_LEVERAGE, {"symbol": to_toobit(symbol), "leverage": str(int(leverage))}, key="change_leverage")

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
                                "limit": min(PAGE_MAX, skip + lim)}, signed=True, key="get_history_positions")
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

    # ================================================================== orders (v2)
    async def _conv(self, toobit_symbol: str, q) -> Any:
        if toobit_symbol and toobit_symbol in self._contracts:
            return await self.to_base(toobit_symbol, q or 0)
        return q

    async def _order_row(self, o: dict) -> dict:
        """v2 regular order -> J-Rock order row (quantities in base coin)."""
        ts = o.get("symbol", "")
        side, pos_side = _row_sides(o)
        return {"orderId": o.get("orderId"), "clientId": o.get("clientOrderId"), "symbol": from_toobit(ts),
                "qty": await self._conv(ts, o.get("origQty")), "tradeQty": await self._conv(ts, o.get("executedQty")),
                "price": o.get("price"), "avgPrice": o.get("avgPrice"), "side": side, "tradeSide": _trade_side(side, pos_side),
                "positionSide": pos_side, "orderType": o.get("type"), "type": o.get("type"), "effect": o.get("timeInForce"),
                "leverage": o.get("leverage"), "status": STATUS_MAP.get(o.get("status", ""), o.get("status")),
                "toobitStatus": o.get("status"), "ctime": o.get("time"), "mtime": o.get("updateTime"),
                "marginLocked": o.get("marginLocked"), "contracts": o.get("origQty")}

    def _side(self, side: str, trade_side: str | None, position_id: str | None) -> str:
        """J-Rock HEDGE convention -> Toobit hedge side (v1 names, converted to v2 by _v2_sides).
        OPEN: BUY -> BUY_OPEN (long), SELL -> SELL_OPEN (short).
        CLOSE: J-Rock closes a long with side BUY + tradeSide CLOSE (side = the position's direction); Toobit closes a long
        with SELL_CLOSE (v2 SELL + LONG) and a short with BUY_CLOSE (v2 BUY + SHORT). positionId (BTCUSDT:LONG) wins."""
        s, t = str(side or "").upper(), str(trade_side or "OPEN").upper()
        if s in V1_TO_V2_SIDE:
            return s
        if t == "CLOSE":
            pos = _parse_pid(position_id)[1] if position_id else ("LONG" if s in ("BUY", "LONG") else "SHORT")
            return "SELL_CLOSE" if pos == "LONG" else "BUY_CLOSE"
        if s in ("BUY", "LONG"):
            return "BUY_OPEN"
        if s in ("SELL", "SHORT"):
            return "SELL_OPEN"
        raise ValidationError("place_order", [f"side must be BUY or SELL, got {side!r}"])

    def _v2_sides(self, side: str, trade_side: str | None, position_id: str | None) -> tuple[str, str]:
        return V1_TO_V2_SIDE[self._side(side, trade_side, position_id)]

    def _trigger(self, stop_type: str | None) -> str:
        return STOP_TO_TOOBIT.get(str(stop_type or self.default_stop_type).upper(), STOP_TO_TOOBIT[self.default_stop_type])

    def _attach_tpsl(self, p: dict, tpPrice=None, tpStopType=None, tpOrderType=None, tpOrderPrice=None,
                     slPrice=None, slStopType=None, slOrderType=None, slOrderPrice=None) -> None:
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

    async def order_params(self, *, symbol: str, qty, side: str, tradeSide: str | None = "OPEN", orderType: str | None = None,
                           price=None, effect: str | None = None, clientId: str | None = None, positionId: str | None = None,
                           tpPrice=None, tpStopType=None, tpOrderType=None, tpOrderPrice=None,
                           slPrice=None, slStopType=None, slOrderType=None, slOrderPrice=None, reduceOnly=None, **_) -> dict:
        """J-Rock place_order arguments -> Toobit v2 POST /api/v2/futures/order parameters."""
        c = await self.contract(symbol)
        ot = str(orderType or T.text("DEFAULT_ORDER_TYPE")).upper()
        if ot not in ("MARKET", "LIMIT"):
            raise ValidationError("place_order", [f"orderType must be MARKET or LIMIT, got {orderType!r}"])
        if ot == "LIMIT" and price is None:
            raise ValidationError("place_order", ["LIMIT order needs price"])
        v2_side, pos_side = self._v2_sides(side, tradeSide, positionId)
        p: dict[str, Any] = {"symbol": c["symbol"], "side": v2_side, "positionSide": pos_side, "type": ot,
                             "quantity": await self.to_contracts(symbol, qty)}
        if ot == "LIMIT":
            p["price"] = _s(price)
            eff = str(effect or T.text("DEFAULT_TIME_IN_FORCE")).upper()
            if eff not in EFFECTS:
                raise ValidationError("place_order", [f"effect must be one of {sorted(EFFECTS)}"])
            p["timeInForce"] = eff
        p["newClientOrderId"] = clientId or _client_id("TOOBIT_ORDER_CLIENT_ID_PREFIX")
        opening = (v2_side, pos_side) in (("BUY", "LONG"), ("SELL", "SHORT"))
        if opening:   # docs: closing orders do not create attached TP/SL orders
            self._attach_tpsl(p, tpPrice, tpStopType, tpOrderType, tpOrderPrice, slPrice, slStopType, slOrderType, slOrderPrice)
        elif tpPrice is not None or slPrice is not None:
            raise ValidationError("place_order", ["Toobit attaches TP/SL to opening orders only; use set_tpsl on the position"])
        return p

    async def place_order(self, **kw) -> dict:
        p = await self.order_params(**kw)
        res = await self._post(P_ORDER, p, key="place_order", client_id=p["newClientOrderId"])
        if isinstance(res, dict) and res.get("dry_run"):
            return res
        res = res or {}
        return {"orderId": res.get("orderId"), "clientId": res.get("clientOrderId", p["newClientOrderId"]),
                "status": res.get("status"), "side": p["side"], "positionSide": p["positionSide"], "contracts": p["quantity"]}

    async def batch_order(self, symbol: str, orderList: list[dict]) -> dict:
        """v2 batch-orders (JSON array body; elements carry no TP/SL fields): orders with TP/SL are placed one by one."""
        plain, single = [], []
        for o in orderList:
            (single if (o.get("tpPrice") is not None or o.get("slPrice") is not None) else plain).append(o)
        success, failure = [], []
        size = T.pos_int("TOOBIT_BATCH_SIZE")
        for i in range(0, len(plain), size):
            items = [await self.order_params(symbol=symbol, **o) for o in plain[i:i + size]]
            res = await self.request("POST", P_BATCH, body=items, signed=True, key="batch_order")
            if isinstance(res, dict) and res.get("dry_run"):
                success += [{"dry_run": True, "order": it} for it in items]
                continue
            for it, r in zip(items, res or []):
                r = r or {}
                if int(r.get("code", 200)) == 200 and r.get("order"):
                    success.append({"orderId": r["order"].get("orderId"), "clientId": r["order"].get("clientOrderId")})
                else:
                    failure.append({"clientId": it["newClientOrderId"], "errorCode": r.get("code"),
                                    "errorMsg": r.get("msg") or ERROR_NAME(r.get("code"))})
        for o in single:
            try:
                r = await self.place_order(symbol=symbol, **o)
                success.append(r)
            except ExchangeAPIError as e:
                failure.append({"clientId": o.get("clientId"), "errorCode": e.code, "errorMsg": e.msg})
        return {"successList": success, "failureList": failure}

    async def modify_order(self, orderId: str | None = None, clientId: str | None = None, qty=None, price=None,
                           symbol: str | None = None, **_) -> Any:
        """v2 order/update: LIMIT orders only, new price and/or size."""
        if not orderId and not clientId:
            raise ValidationError("modify_order", ["give orderId or clientId"])
        p: dict[str, Any] = {"orderId": orderId, "origClientOrderId": None if orderId else clientId}
        if qty is not None:
            if not symbol:
                raise ValidationError("modify_order", ["give symbol together with qty (qty is converted to contracts)"])
            p["quantity"] = await self.to_contracts(symbol, qty)
        if price is not None:
            p["price"] = _s(price)
        if qty is None and price is None:
            raise ValidationError("modify_order", ["give qty and/or price"])
        res = await self._post(P_ORDER_UPDATE, p, key="modify_order")
        if isinstance(res, dict) and not res.get("dry_run") and res.get("orderId"):
            await self.contracts()
            return await self._order_row(res)
        return res

    async def get_order_detail(self, orderId: str | None = None, clientId: str | None = None, type: str | None = None) -> dict:
        """One order by id. type STOP / STOP_PROFIT_LOSS (or an unknown regular id) reads the plan/TP-SL order instead."""
        if not orderId and not clientId:
            raise ValidationError("get_order_detail", ["give orderId or clientId"])
        q = {"orderId": orderId, "origClientOrderId": None if orderId else clientId}
        await self.contracts()
        if str(type or "").upper() in ("STOP", "STOP_MARKET", "STOP_PROFIT_LOSS", "PLAN", "TPSL", "ALGO"):
            return await self._algo_row(await self._get(P_ALGO, q, signed=True, key="get_order_detail") or {})
        try:
            o = await self._get(P_ORDER, q, signed=True, key="get_order_detail")
        except ExchangeAPIError as e:
            if type or e.code not in NOT_FOUND:
                raise
            try:
                return await self._algo_row(await self._get(P_ALGO, q, signed=True, key="get_order_detail") or {})
            except ExchangeAPIError:
                raise e from None
        return await self._order_row(o or {})

    async def get_pending_orders(self, symbol: str | None = None, orderId=None, clientId=None, limit: int | None = None,
                                 **_) -> dict:
        await self.contracts()
        data = await self._get(P_OPEN_ORDERS, {"symbol": to_toobit(symbol) if symbol else None,
                                               "limit": min(int(limit or page_max()), PAGE_MAX)}, signed=True, key="get_pending_orders")
        rows = [await self._order_row(o) for o in data or []]
        if orderId:
            rows = [r for r in rows if str(r["orderId"]) == str(orderId)]
        if clientId:
            rows = [r for r in rows if r["clientId"] == clientId]
        return {"orderList": rows, "total": len(rows)}

    async def get_history_orders(self, symbol: str | None = None, startTime=None, endTime=None, limit: int | None = None,
                                 orderId=None, type: str | None = None, clientId=None, **_) -> dict:
        """Regular history orders (v2 history-orders). type STOP = plan orders, STOP_PROFIT_LOSS = TP/SL (history-algo-orders)."""
        await self.contracts()
        q = {"symbol": to_toobit(symbol) if symbol else None, "startTime": startTime, "endTime": endTime,
             "limit": min(int(limit), PAGE_MAX) if limit else None}
        t = str(type or "").upper()
        if t in ("STOP", "STOP_MARKET", "PLAN", "STOP_PROFIT_LOSS", "TPSL"):
            q["stopCategory"] = "STOP_PROFIT_LOSS" if t in ("STOP_PROFIT_LOSS", "TPSL") else "STOP"
            rows = [await self._algo_row(o) for o in await self._get(P_HISTORY_ALGO, q, signed=True, key="get_history_orders") or []]
        else:
            rows = [await self._order_row(o) for o in await self._get(P_HISTORY_ORDERS, q, signed=True, key="get_history_orders") or []]
        if orderId:
            rows = [r for r in rows if str(r["orderId"]) == str(orderId)]
        if clientId:
            rows = [r for r in rows if r.get("clientId") == clientId]
        return {"orderList": rows, "total": len(rows)}

    async def get_history_trades(self, symbol: str | None = None, startTime=None, endTime=None, limit: int | None = None,
                                 orderId=None, **_) -> dict:
        if not symbol:
            raise ValidationError("get_history_trades", ["Toobit needs symbol for the trade list"])
        c = await self.contract(symbol)
        data = await self._get(P_USER_TRADES, {"symbol": c["symbol"], "startTime": startTime, "endTime": endTime,
                                               "limit": min(int(limit), PAGE_MAX) if limit else None}, signed=True,
                               key="get_history_trades")
        rows = []
        for t in data or []:
            if orderId and str(t.get("orderId")) != str(orderId):
                continue
            side, pos_side = _row_sides(t)
            rows.append({"tradeId": t.get("id"), "orderId": t.get("orderId"), "symbol": from_toobit(t.get("symbol", "")),
                         "qty": await self.to_base(c["symbol"], t.get("qty") or 0), "price": t.get("price"),
                         "side": side, "positionSide": pos_side, "tradeSide": _trade_side(side, pos_side),
                         "fee": t.get("commission"), "feeCoin": t.get("commissionAsset"), "realizedPNL": t.get("realizedPnl"),
                         "roleType": "MAKER" if t.get("isMaker") else "TAKER", "ctime": t.get("time")})
        return {"tradeList": rows, "total": len(rows)}

    async def cancel_orders(self, symbol: str | None = None, orderList: list[dict] | None = None) -> dict:
        """v2 DELETE /api/v2/futures/order, one call per order (v2 has no cancel-by-ids batch)."""
        success, failure = [], []
        for o in orderList or []:
            oid, cid = o.get("orderId"), o.get("clientId")
            if not oid and not cid:
                continue
            try:
                await self._delete(P_ORDER, {"orderId": oid, "origClientOrderId": None if oid else cid}, key="cancel_orders")
                success.append({"orderId": oid} if oid else {"clientId": cid})
            except ExchangeAPIError as e:
                failure.append({"orderId": oid, "clientId": cid, "errorCode": e.code, "errorMsg": e.msg})
        return {"successList": success, "failureList": failure}

    async def cancel_all_orders(self, symbol: str | None = None) -> dict:
        """v2 DELETE /api/v2/futures/batch-orders (symbol list, no side filter = both sides). Without a symbol: every
        symbol that has open regular orders."""
        if symbol:
            syms = [to_toobit(x) for x in str(symbol).split(",") if x.strip()]
        else:
            pending = (await self.get_pending_orders(limit=page_max()))["orderList"]
            syms = sorted({to_toobit(o["symbol"]) for o in pending if o.get("symbol")})
            if not syms:
                return {"result": "no open orders"}
        res = await self._delete(P_BATCH, {"symbol": ",".join(syms)}, key="cancel_all_orders")
        return {"symbols": [from_toobit(x) for x in syms], "result": res}

    async def flash_close_position(self, positionId: str, clientId: str | None = None) -> Any:
        """v1 flashClose (no v2 equivalent): cancels the position's pending orders, then closes it at market."""
        sym, side = _parse_pid(positionId)
        return await self._post("/api/v1/futures/flashClose", {"symbol": to_toobit(sym), "side": side, "clientOrderId": clientId},
                                key="flash_close_position")

    async def close_all_position(self, symbol: str | None = None) -> list:
        out = []
        for p in await self.get_pending_positions(symbol):
            out.append({"positionId": p["positionId"], "result": await self.flash_close_position(p["positionId"])})
        return out

    # ================================================================== plan orders (v2 algo-order STOP / STOP_MARKET)
    async def place_plan_order(self, symbol: str, side: str, qty, triggerPrice, tradeSide: str | None = "OPEN",
                               positionId: str | None = None, orderType: str | None = None, price=None, effect: str | None = None,
                               stopType: str | None = None, clientId: str | None = None, tpPrice=None, tpStopType=None,
                               tpOrderType=None, tpOrderPrice=None, slPrice=None, slStopType=None, slOrderType=None,
                               slOrderPrice=None) -> Any:
        """Conditional order: when the trigger price is hit, a MARKET (STOP_MARKET) or LIMIT (STOP) order is sent.
        tradeSide CLOSE + side = the position's direction (like place_order) makes a conditional close of a fixed qty."""
        c = await self.contract(symbol)
        ot = str(orderType or T.text("DEFAULT_ORDER_TYPE")).upper()
        if ot not in ("MARKET", "LIMIT"):
            raise ValidationError("place_plan_order", [f"orderType must be MARKET or LIMIT, got {orderType!r}"])
        if ot == "LIMIT" and price is None:
            raise ValidationError("place_plan_order", ["LIMIT plan order needs price (limit price after the trigger)"])
        if triggerPrice is None or D(triggerPrice) <= 0:
            raise ValidationError("place_plan_order", ["triggerPrice must be > 0"])
        v2_side, pos_side = self._v2_sides(side, tradeSide, positionId)
        p: dict[str, Any] = {"symbol": c["symbol"], "side": v2_side, "positionSide": pos_side,
                             "type": "STOP" if ot == "LIMIT" else "STOP_MARKET", "quantity": await self.to_contracts(symbol, qty),
                             "stopPrice": _s(triggerPrice), "triggerBy": self._trigger(stopType)}
        if ot == "LIMIT":
            p["price"] = _s(price)
            eff = str(effect or T.text("DEFAULT_TIME_IN_FORCE")).upper()
            if eff not in EFFECTS:
                raise ValidationError("place_plan_order", [f"effect must be one of {sorted(EFFECTS)}"])
            p["timeInForce"] = eff
        p["newClientOrderId"] = clientId or _client_id("TOOBIT_PLAN_CLIENT_ID_PREFIX")
        if (v2_side, pos_side) in (("BUY", "LONG"), ("SELL", "SHORT")):
            self._attach_tpsl(p, tpPrice, tpStopType, tpOrderType, tpOrderPrice, slPrice, slStopType, slOrderType, slOrderPrice)
        res = await self._post(P_ALGO, p, key="place_plan_order", client_id=p["newClientOrderId"])
        if isinstance(res, dict) and not res.get("dry_run") and res.get("orderId"):
            return await self._algo_row(res)
        return res

    async def get_pending_plan_orders(self, symbol: str | None = None, limit: int | None = None, **_) -> list[dict]:
        await self.contracts()
        data = await self._get(P_OPEN_ALGO, {"symbol": to_toobit(symbol) if symbol else None, "stopCategory": "STOP",
                                             "limit": min(int(limit or page_max()), PAGE_MAX)}, signed=True,
                               key="get_pending_plan_orders")
        return [await self._algo_row(o) for o in data or []]

    async def modify_plan_order(self, orderId: str, triggerPrice=None, price=None, qty=None, orderType: str | None = None,
                                stopType: str | None = None, symbol: str | None = None, clientId: str | None = None) -> Any:
        """v2 algo-order/update type=STOP. The update cancels the old plan order and creates a replacement with a NEW orderId."""
        p: dict[str, Any] = {"type": "STOP", "orderId": orderId, "newClientOrderId": clientId or _client_id("TOOBIT_PLAN_CLIENT_ID_PREFIX")}
        if qty is not None:
            if not symbol:
                raise ValidationError("modify_plan_order", ["give symbol together with qty (qty is converted to contracts)"])
            p["quantity"] = await self.to_contracts(symbol, qty)
        if orderType:
            p["executionType"] = str(orderType).upper()
        if price is not None:
            p["price"] = _s(price)
        if triggerPrice is not None:
            p["stopPrice"] = _s(triggerPrice)
        if stopType:
            p["triggerBy"] = self._trigger(stopType)
        if len(p) <= 3:
            raise ValidationError("modify_plan_order", ["give triggerPrice, price, qty, orderType and/or stopType"])
        res = await self._post(P_ALGO_UPDATE, p, key="modify_plan_order")
        if isinstance(res, dict) and not res.get("dry_run") and res.get("orderId"):
            await self.contracts()
            return await self._algo_row(res)
        return res

    async def cancel_plan_order(self, orderId: str, symbol: str | None = None) -> Any:
        return await self._delete(P_ALGO, {"orderId": orderId}, key="cancel_plan_order")

    # ================================================================== TP/SL (v2 algo orders, created with v1 trading-stop)
    async def _algo_row(self, o: dict) -> dict:
        """v2 algo order (plan STOP/STOP_MARKET or TP/SL STOP_PROFIT_LOSS[_MARKET]) -> J-Rock row.
        TP/SL rows carry tpPrice/slPrice etc. like a position TP/SL; tpQty/slQty = None means the whole position."""
        ts = o.get("symbol", "")
        sym = from_toobit(ts)
        side, pos_side = _row_sides(o)
        otype = str(o.get("type") or "")
        stop_kind = str(o.get("stopOrderType") or "")
        legacy = str(o.get("orderType") or o.get("planOrderType") or "")   # v1 shape (STOP_LONG_LOSS ...), just in case
        if not stop_kind and legacy:
            stop_kind = "TAKE_PROFIT" if legacy.endswith("_PROFIT") else "STOP_LOSS" if legacy.endswith("_LOSS") else ""
            pos_side = pos_side or ("LONG" if "_LONG_" in legacy else "SHORT" if "_SHORT_" in legacy else None)
        qty = D(o.get("origQty") or 0)
        q = None if qty == 0 else await self._conv(ts, qty)
        trig = STOP_FROM_TOOBIT.get(o.get("triggerBy", ""), o.get("triggerBy"))
        exec_type = "MARKET" if otype.endswith("_MARKET") or D(o.get("price") or 0) == 0 else "LIMIT"
        trailing = str(o.get("stopType") or "") == "TRAILING_STOP" or int(o.get("triggerType") or 0) == 1
        row = {"id": o.get("orderId"), "orderId": o.get("orderId"), "clientId": o.get("clientOrderId"), "symbol": sym,
               "positionId": f"{sym}:{pos_side}" if pos_side else None, "side": pos_side, "orderSide": side,
               "status": o.get("status"), "kind": "TPSL" if stop_kind else "PLAN", "toobitType": otype,
               "stopOrderType": stop_kind or None, "trailing": trailing, "ctime": o.get("time"),
               "tpPrice": None, "tpStopType": None, "tpOrderType": None, "tpOrderPrice": None, "tpQty": None,
               "slPrice": None, "slStopType": None, "slOrderType": None, "slOrderPrice": None, "slQty": None}
        if stop_kind:
            leg = "tp" if stop_kind == "TAKE_PROFIT" else "sl"
            row.update({f"{leg}Price": o.get("stopPrice"), f"{leg}StopType": trig, f"{leg}OrderType": exec_type,
                        f"{leg}OrderPrice": o.get("price") if exec_type == "LIMIT" else None, f"{leg}Qty": q})
            if trailing:
                row.update({"activePrice": o.get("activePrice"), "fallbackType": o.get("fallbackType"),
                            "fallbackQuantity": o.get("fallbackQuantity"), "activeStatus": o.get("activeStatus")})
        else:
            row.update({"triggerPrice": o.get("stopPrice"), "stopType": trig, "orderType": exec_type,
                        "price": o.get("price") if exec_type == "LIMIT" else None, "qty": q,
                        "tradeSide": _trade_side(side, pos_side), "leverage": o.get("leverage")})
        return row

    _tpsl_row = _algo_row

    async def get_pending_tpsl_orders(self, symbol: str | None = None, positionId: str | None = None, side: str | None = None,
                                      limit: int | None = None, **_) -> list[dict]:
        if positionId:
            symbol, side = _parse_pid(positionId)
        await self.contracts()
        data = await self._get(P_OPEN_ALGO, {"symbol": to_toobit(symbol) if symbol else None, "stopCategory": "STOP_PROFIT_LOSS",
                                             "limit": min(int(limit or page_max()), PAGE_MAX)}, signed=True,
                               key="get_pending_tpsl_orders")
        rows = [await self._algo_row(o) for o in data or []]
        rows = [r for r in rows if r["kind"] == "TPSL"]
        if side:
            rows = [r for r in rows if r["side"] == _pos_side(side)]
        return rows

    async def get_history_tpsl_orders(self, symbol: str | None = None, startTime=None, endTime=None, limit=None, **_) -> list[dict]:
        await self.contracts()
        data = await self._get(P_HISTORY_ALGO, {"symbol": to_toobit(symbol) if symbol else None, "stopCategory": "STOP_PROFIT_LOSS",
                                                "startTime": startTime, "endTime": endTime,
                                                "limit": min(int(limit), PAGE_MAX) if limit else None},
                               signed=True, key="get_history_tpsl_orders")
        return [await self._algo_row(o) for o in data or []]

    async def _trading_stop(self, symbol: str, side: str, *, tp=None, tp_type=None, tp_size=None, sl=None, sl_type=None,
                            sl_size=None, key: str) -> Any:
        """v1 POST /api/v1/futures/position/trading-stop: the only way to CREATE a position TP/SL (no v2 endpoint)."""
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
        return await self._post(P_TRADING_STOP, p, key=key)

    async def place_position_tpsl_order(self, symbol: str, positionId: str, tpPrice=None, tpStopType=None, slPrice=None,
                                        slStopType=None) -> Any:
        """Whole-position TP/SL (trading-stop without tpSize/slSize = full position)."""
        sym, side = _parse_pid(positionId)
        return await self._trading_stop(symbol or sym, side, tp=tpPrice, tp_type=tpStopType, sl=slPrice, sl_type=slStopType,
                                        key="place_position_tpsl_order")

    async def _update_tpsl(self, orderId: str, *, price=None, stop_type=None, qty_contracts=None, order_type=None,
                           order_price=None, key: str) -> Any:
        """v2 algo-order/update type=STOP_PROFIT_LOSS. Quantity omitted = unchanged (an explicit 0 would mean the whole
        position, so it is never sent implicitly). The update replaces the order: the answer carries the NEW orderId."""
        p: dict[str, Any] = {"type": "STOP_PROFIT_LOSS", "orderId": orderId}
        if qty_contracts is not None:
            p["quantity"] = qty_contracts
        if order_type:
            ot = str(order_type).upper()
            if ot not in ("MARKET", "LIMIT"):
                raise ValidationError(key, [f"order type must be MARKET or LIMIT, got {order_type!r}"])
            p["executionType"] = ot
            if ot == "LIMIT":
                if order_price is None:
                    raise ValidationError(key, ["a LIMIT TP/SL needs its order price (tpOrderPrice / slOrderPrice)"])
                p["price"] = _s(order_price)
        if price is not None:
            p["stopPrice"] = _s(price)
            p["triggerBy"] = self._trigger(stop_type)
        elif stop_type:
            p["triggerBy"] = self._trigger(stop_type)
        if len(p) <= 2:
            raise ValidationError(key, ["nothing to change"])
        return await self._post(P_ALGO_UPDATE, p, key=key)

    async def modify_position_tpsl_order(self, symbol: str, positionId: str, tpPrice=None, tpStopType=None, slPrice=None,
                                         slStopType=None) -> dict:
        """Change the whole-position TP and/or SL: an existing full-position leg is amended (v2 algo-order/update), a missing
        leg is placed with trading-stop. One SL and one TP per position, never a duplicate."""
        sym, side = _parse_pid(positionId)
        pending = [o for o in await self.get_pending_tpsl_orders(positionId=positionId) if not o["trailing"]]
        full_qty = None
        if any(o["tpQty"] or o["slQty"] for o in pending):
            pos = await self.get_pending_positions(positionId=positionId)
            full_qty = D(pos[0]["qty"]) if pos else None
        # whole-position legs: origQty 0, or a fixed qty that covers the whole position (e.g. the SL attached to the
        # opening order), so amending it never leaves a second SL line next to a new one
        existing = [o for o in pending if covers_position(o, full_qty)]
        out: dict[str, Any] = {}
        for leg, price, stype in (("tp", tpPrice, tpStopType), ("sl", slPrice, slStopType)):
            if price is None:
                continue
            cur = next((o for o in existing if o.get(f"{leg}Price") is not None), None)
            if cur:
                out[leg] = await self._update_tpsl(cur["orderId"], price=price, stop_type=stype, key="modify_position_tpsl_order")
            else:
                kw = {"tp": price, "tp_type": stype} if leg == "tp" else {"sl": price, "sl_type": stype}
                out[leg] = await self._trading_stop(symbol or sym, side, key="modify_position_tpsl_order", **kw)
        if not out:
            raise ValidationError("modify_position_tpsl_order", ["give tpPrice and/or slPrice"])
        return out

    async def place_tpsl_order(self, symbol: str, positionId: str, tpPrice=None, tpStopType=None, tpOrderType=None,
                               tpOrderPrice=None, tpQty=None, slPrice=None, slStopType=None, slOrderType=None,
                               slOrderPrice=None, slQty=None) -> Any:
        """Partial TP/SL (trading-stop with tpSize/slSize in contracts). trading-stop creates market-trigger orders and
        returns no orderId, so LIMIT TP/SL is rejected here instead of silently becoming market; to switch an existing TP/SL
        to LIMIT, call modify_tpsl_order with tpOrderType/slOrderType LIMIT and the order price."""
        if str(tpOrderType or "MARKET").upper() == "LIMIT" or str(slOrderType or "MARKET").upper() == "LIMIT":
            raise ValidationError("place_tpsl_order", ["Toobit creates position TP/SL (trading-stop) as market-trigger orders; "
                                                       "place with tpOrderType/slOrderType MARKET, then modify_tpsl_order "
                                                       "with LIMIT + order price if a limit is needed"])
        sym, side = _parse_pid(positionId)
        return await self._trading_stop(symbol or sym, side, tp=tpPrice, tp_type=tpStopType, tp_size=tpQty, sl=slPrice,
                                        sl_type=slStopType, sl_size=slQty, key="place_tpsl_order")

    async def modify_tpsl_order(self, orderId: str, tpPrice=None, tpStopType=None, slPrice=None, slStopType=None,
                                tpQty=None, slQty=None, tpOrderType=None, tpOrderPrice=None, slOrderType=None,
                                slOrderPrice=None, symbol: str | None = None, **_) -> Any:
        """Toobit TP and SL are separate orders: amend the one orderId names (tp* fields for a TP order, sl* for an SL).
        The update replaces the order; the answer carries the NEW orderId."""
        tp_given = any(v is not None for v in (tpPrice, tpQty, tpOrderType, tpOrderPrice))
        price, stype, qty, otype, oprice = ((tpPrice, tpStopType, tpQty, tpOrderType, tpOrderPrice) if tp_given else
                                            (slPrice, slStopType, slQty, slOrderType, slOrderPrice))
        qc = None
        if qty is not None:
            if not symbol:
                raise ValidationError("modify_tpsl_order", ["give symbol together with a qty (converted to contracts)"])
            qc = await self.to_contracts(symbol, qty)
        res = await self._update_tpsl(orderId, price=price, stop_type=stype, qty_contracts=qc, order_type=otype,
                                      order_price=oprice, key="modify_tpsl_order")
        if isinstance(res, dict) and not res.get("dry_run") and res.get("orderId"):
            await self.contracts()
            return await self._algo_row(res)
        return res

    async def cancel_tpsl_order(self, orderId: str, symbol: str | None = None) -> Any:
        return await self._delete(P_ALGO, {"orderId": orderId}, key="cancel_tpsl_order")

    async def cancel_all_tpsl_orders(self, symbol: str) -> Any:
        """v2 batch-cancel-algo-orders stopCategory=STOP_PROFIT_LOSS for the symbol(s)."""
        syms = ",".join(to_toobit(x) for x in str(symbol).split(",") if x.strip())
        if not syms:
            raise ValidationError("cancel_all_tpsl_orders", ["give symbol"])
        return await self._delete(P_BATCH_CANCEL_ALGO, {"symbol": syms, "stopCategory": "STOP_PROFIT_LOSS"},
                                  key="cancel_all_tpsl_orders")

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
                 "modify_tpsl_order", "cancel_tpsl_order", "cancel_all_tpsl_orders", "place_plan_order",
                 "get_pending_plan_orders", "modify_plan_order", "cancel_plan_order")

    async def call(self, key: str, params: dict | None = None) -> Any:
        if key not in self.SUPPORTED:
            raise ValidationError(key, [f"{key} is not a J-Rock Toobit call; use raw_request with a Toobit path"])
        params = {k: v for k, v in (params or {}).items() if v is not None}
        return await getattr(self, key)(**params)


# ---------------------------------------------------------------------- helpers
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


def covers_position(o: dict, position_qty) -> bool:
    """A TP/SL row acts on the whole position: no qty (Toobit origQty 0) or a qty >= the position size."""
    q = o.get("tpQty") or o.get("slQty")
    if not q:
        return True
    return position_qty is not None and D(q) >= D(position_qty)


def _row_sides(o: dict) -> tuple[str | None, str | None]:
    """(side BUY/SELL, positionSide LONG/SHORT) of a v2 row; a v1 combined side (SELL_CLOSE) is split too."""
    side = str(o.get("side") or "").upper()
    if side in V1_TO_V2_SIDE:
        return V1_TO_V2_SIDE[side]
    pos = str(o.get("positionSide") or "").upper() or None
    return (side or None), pos


def _trade_side(side: str | None, pos_side: str | None) -> str | None:
    if not side or not pos_side:
        return None
    return "OPEN" if (side, pos_side) in (("BUY", "LONG"), ("SELL", "SHORT")) else "CLOSE"


def ERROR_NAME(code) -> str:
    from ..errors import ERROR_CODES
    try:
        return ERROR_CODES.get(int(code), "")
    except (TypeError, ValueError):
        return ""


def _funding_fields(f: dict) -> dict:
    """Toobit returns the funding rate as a plain fraction; J-Rock's get_funding_rate convention is percent
    units, so fundingRate = fraction x 100 and the raw fraction is kept in fundingRateFraction."""
    rate = f.get("rate")
    period = str(f.get("period") or "")
    pct = T.text("FUNDING_RATE_UNIT") == "percent"
    return {"fundingRate": (str(D(rate) * 100) if pct else str(rate)) if rate not in (None, "") else None,
            "fundingRateUnit": "percent" if pct else "fraction", "fundingRateFraction": rate,
            "fundingInterval": int(period[:-1]) if period[:-1].isdigit() else period or None,
            "nextFundingTime": f.get("nextFundingTime"), "fundingRateCap": f.get("fundingRateCap"),
            "fundingRateFloor": f.get("fundingRateFloor")}
