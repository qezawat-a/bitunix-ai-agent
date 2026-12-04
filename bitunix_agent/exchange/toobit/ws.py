"""WebSocket client for Toobit USDT-M futures, with the live-state surface J-Rock's engine and monitor use.

Public: wss://stream.toobit.com/quote/ws/v1, {"symbol": "BTC-SWAP-USDT", "topic": ..., "event": "sub"}, ping {"ping": ms}.
J-Rock channel names map to Toobit topics:
  ticker -> realtimes, tickers -> wholeRealTime, price -> markPrice, trade -> trade,
  depth_book1/5/15/depth_books -> depth (partial book snapshot), kline (market) -> kline_<interval>.
Private: listenKey from POST /api/v1/listenKey, stream wss://stream.toobit.com/api/v1/ws/<listenKey>, kept alive with
PUT /api/v1/listenKey (and on every listenKeyWillExpire push). Events are normalized to the J-Rock shapes Monitor
formats (order / position / tpsl / balance), with quantities converted from contracts to base coin.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import time
from decimal import Decimal
from typing import Any, Awaitable, Callable

import websockets

from ... import tunables as T
from ..symbols import normalize_symbol
from .symbols import from_toobit, to_toobit

log = logging.getLogger("toobit.ws")
Handler = Callable[[dict], Awaitable[None] | None]

WS_URL = "wss://stream.toobit.com"
PUBLIC_TOPICS = {"ticker": "realtimes", "tickers": "wholeRealTime", "price": "markPrice", "trade": "trade",
                 "depth_book1": "depth", "depth_book5": "depth", "depth_book15": "depth", "depth_books": "depth"}
WS_KLINE_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d", "1w", "1M")
ORDER_STATUS = {"NEW": "NEW", "PARTIALLY_FILLED": "PART_FILLED", "FILLED": "FILLED", "CANCELED": "CANCELED",
                "PENDING_CANCEL": "NEW", "REJECTED": "CANCELED", "PENDING_NEW": "INIT"}
PLAN_MEANING = {"ORDER_NEW": "waiting to trigger", "ORDER_FILLED": "triggered", "ORDER_REJECTED": "trigger failed",
                "ORDER_CANCELED": "canceled", "ORDER_FAILED": "failed", "ORDER_NOT_EFFECTIVE": "TP/SL did not take effect"}


def kline_channel(interval: str) -> str:
    if interval not in WS_KLINE_INTERVALS:
        raise ValueError(f"interval {interval!r} not offered by the Toobit kline stream; use one of {WS_KLINE_INTERVALS}")
    return f"market_kline_{interval}"


class _Conn:
    def __init__(self, url_fn, name: str, owner: "ToobitWS", private: bool = False):
        self.url_fn, self.name, self.owner, self.private = url_fn, name, owner, private
        self.ws = None
        self.subs: dict[tuple[str, str], dict] = {}
        self.connected = asyncio.Event()
        self.logged_in = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._stop = False
        self.last_msg = 0.0

    async def send(self, msg: dict):
        await self.connected.wait()
        await self.ws.send(json.dumps(msg, separators=(",", ":")))

    def start(self):
        if not self._task:
            self._task = asyncio.create_task(self._run(), name=f"toobit-ws-{self.name}")

    async def stop(self):
        self._stop = True
        if self.ws:
            await self.ws.close()
        if self._task:
            self._task.cancel()

    async def _run(self):
        backoff = T.positive("TOOBIT_WS_RECONNECT_MIN_SEC")
        while not self._stop:
            try:
                url = await self.url_fn()
                kw = {"ping_interval": None, "close_timeout": T.positive("TOOBIT_WS_CLOSE_TIMEOUT_SEC"),
                      "open_timeout": T.positive("TOOBIT_WS_OPEN_TIMEOUT_SEC"), "max_size": 2**24}
                if self.owner.proxy is False or self.owner.proxy == "direct":
                    kw["proxy"] = None            # websockets: None = direct connection (ignore HTTPS_PROXY)
                elif self.owner.proxy is not None:
                    kw["proxy"] = self.owner.proxy  # else websockets' default: proxy from the environment
                async with websockets.connect(url, **kw) as ws:
                    self.ws = ws
                    self.connected.set()
                    if self.private:
                        self.logged_in.set()
                    backoff = T.positive("TOOBIT_WS_RECONNECT_MIN_SEC")
                    pinger = asyncio.create_task(self._pinger())
                    try:
                        for arg in list(self.subs.values()):
                            await self.send(arg)
                        async for raw in ws:
                            self.last_msg = time.time()
                            await self.owner._dispatch(raw, self)
                    finally:
                        pinger.cancel()
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning("toobit ws %s error: %r", self.name, e)
            self.connected.clear()
            self.logged_in.clear()
            if self._stop:
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, max(T.positive("TOOBIT_WS_RECONNECT_MAX_SEC"), T.positive("TOOBIT_WS_RECONNECT_MIN_SEC")))

    async def _pinger(self):
        while True:
            await asyncio.sleep(self.owner.ping_interval or T.positive("TOOBIT_WS_PING_SEC"))
            try:
                await self.send({"ping": int(time.time() * 1000)})
            except Exception:
                return


class ToobitWS:
    exchange = "toobit"

    def __init__(self, api_key: str = "", secret_key: str = "", *, rest=None, url: str = WS_URL, ping_interval: float | None = None,
                 listen_key_keepalive_sec: float = 1800.0, proxy: Any = None, trade_history: int | None = None):
        """ping_interval None = TOOBIT_WS_PING_SEC (live); trade_history None = TOOBIT_WS_TRADE_BUFFER."""
        trade_history = trade_history or T.pos_int("TOOBIT_WS_TRADE_BUFFER")
        self.api_key, self.secret_key = api_key, secret_key
        self.rest = rest
        self.url = url.rstrip("/")
        self.ping_interval = ping_interval
        self.keepalive_sec = listen_key_keepalive_sec
        self.proxy = proxy
        self.listen_key: str | None = None
        self._public: list[_Conn] = []
        self._private: _Conn | None = None
        self._keepalive: asyncio.Task | None = None
        self._handlers: dict[str, list[Handler]] = collections.defaultdict(list)
        self.tickers: dict[str, dict] = {}
        self.prices: dict[str, dict] = {}
        self.klines: dict[tuple[str, str], dict] = {}
        self.books: dict[tuple[str, str], dict] = {}
        self.trades: dict[str, collections.deque] = collections.defaultdict(lambda: collections.deque(maxlen=trade_history))
        self.balance: dict[str, dict] = {}
        self.positions: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.tpsl: dict[str, dict] = {}
        self.events: asyncio.Queue = asyncio.Queue(maxsize=T.pos_int("TOOBIT_WS_EVENT_QUEUE"))

    def on(self, channel: str, handler: Handler):
        self._handlers[channel].append(handler)

    # ------------------------------------------------------------------ quantities
    def _mult(self, toobit_symbol: str) -> Decimal | None:
        return self.rest.multiplier_cached(toobit_symbol) if self.rest is not None else None

    def _base(self, toobit_symbol: str, contracts) -> str | None:
        if contracts in (None, ""):
            return None
        m = self._mult(toobit_symbol)
        return str(Decimal(str(contracts)) * m) if m is not None else str(contracts)

    # ------------------------------------------------------------------ public
    def _conn(self) -> _Conn:
        if not self._public:
            async def url():
                return f"{self.url}/quote/ws/v1"
            c = _Conn(url, "public-0", self)
            self._public.append(c)
            c.start()
        return self._public[0]

    @staticmethod
    def _sub_msg(symbol: str, topic: str, event: str = "sub") -> dict:
        m: dict[str, Any] = {"topic": topic, "event": event, "params": {"binary": False}}
        if symbol:
            m["symbol"] = symbol
        return m

    async def subscribe(self, symbol: str, ch: str):
        if ch.startswith("market_kline_"):
            return await self.subscribe_kline(symbol, ch.split("market_kline_", 1)[1])
        if ch not in PUBLIC_TOPICS:
            raise ValueError(f"unknown public channel {ch!r}; use one of {list(PUBLIC_TOPICS)} or kline")
        sym = normalize_symbol(symbol) if ch != "tickers" else ""
        key = (sym, ch)
        c = self._conn()
        if key in c.subs:
            return
        msg = self._sub_msg(to_toobit(sym) if sym else "", PUBLIC_TOPICS[ch])
        c.subs[key] = msg
        if c.connected.is_set():
            await c.send(msg)
        if self.rest is not None:
            try:
                await self.rest.contracts()   # contract multipliers for qty conversion
            except Exception:
                pass

    async def subscribe_kline(self, symbol: str, interval: str, price_type: str = "market"):
        if str(price_type).lower() in ("mark", "mark_price"):
            raise ValueError("Toobit has no mark-price kline stream; use price_type=market or REST get_kline(type=MARK_PRICE)")
        sym = normalize_symbol(symbol)
        ch = kline_channel(interval)
        c = self._conn()
        for (s, other) in list(c.subs):   # one kline interval per symbol, one live candle stream per symbol
            if s == sym and other.startswith("market_kline_") and other != ch:
                await self.unsubscribe(s, other)
        key = (sym, ch)
        if key in c.subs:
            return
        msg = self._sub_msg(to_toobit(sym), f"kline_{interval}")
        c.subs[key] = msg
        if c.connected.is_set():
            await c.send(msg)

    async def unsubscribe(self, symbol: str, ch: str):
        sym = normalize_symbol(symbol) if symbol else ""
        for c in self._public:
            arg = c.subs.pop((sym, ch), None)
            if arg and c.connected.is_set():
                await c.send({**arg, "event": "cancel"})

    def public_subscriptions(self) -> list[dict]:
        return [{"symbol": s, "ch": ch} for c in self._public for (s, ch) in c.subs]

    # ------------------------------------------------------------------ private
    async def _private_url(self) -> str:
        self.listen_key = await self.rest.create_listen_key()
        return f"{self.url}/api/v1/ws/{self.listen_key}"

    async def start_private(self, channels: tuple[str, ...] = ("balance", "position", "order")):
        if not (self.api_key and self.secret_key):
            raise RuntimeError("private websocket needs TOOBIT_API_KEY + TOOBIT_API_SECRET")
        if self.rest is None:
            raise RuntimeError("Toobit private websocket needs the REST client (listenKey)")
        if self._private:
            return
        self._private = _Conn(self._private_url, "private", self, private=True)
        self._private.start()
        self._keepalive = asyncio.create_task(self._keepalive_loop())

    async def _keepalive_loop(self):
        while True:
            await asyncio.sleep(self.keepalive_sec)
            await self._renew()

    async def _renew(self):
        if self.listen_key:
            try:
                await self.rest.keepalive_listen_key(self.listen_key)
            except Exception as e:
                log.warning("toobit listenKey keepalive failed: %s", e)

    async def close(self):
        if self._keepalive:
            self._keepalive.cancel()
        for c in self._public + ([self._private] if self._private else []):
            await c.stop()

    def status(self) -> dict:
        return {
            "exchange": "toobit",
            "public_connections": [{"name": c.name, "connected": c.connected.is_set(), "channels": len(c.subs),
                                    "last_msg_age_s": round(time.time() - c.last_msg, 1) if c.last_msg else None} for c in self._public],
            "private": None if not self._private else {"connected": self._private.connected.is_set(),
                                                       "logged_in": self._private.logged_in.is_set(),
                                                       "last_msg_age_s": round(time.time() - self._private.last_msg, 1) if self._private.last_msg else None},
        }

    # ------------------------------------------------------------------ dispatch
    async def _dispatch(self, raw: str | bytes, conn: _Conn):
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if isinstance(msg, dict) and ("pong" in msg or "ping" in msg):
            if "ping" in msg and conn.ws is not None:
                try:
                    await conn.ws.send(json.dumps({"pong": msg["ping"]}))
                except Exception:
                    pass
            return
        items = msg if isinstance(msg, list) else [msg]
        for m in items:
            if not isinstance(m, dict):
                continue
            kind, data = self._apply(m)
            if not kind:
                continue
            evt = {"kind": kind, "ch": kind, "symbol": (data or {}).get("symbol") if isinstance(data, dict) else None, "data": data}
            if kind in ("order", "position", "tpsl", "balance"):
                try:
                    self.events.put_nowait(evt)
                except asyncio.QueueFull:
                    pass
            for h in self._handlers.get(kind, []) + self._handlers.get("*", []):
                try:
                    r = h(evt)
                    if asyncio.iscoroutine(r):
                        await r
                except Exception:
                    log.exception("toobit ws handler error")

    def _apply(self, m: dict) -> tuple[str | None, Any]:
        topic = m.get("topic")
        if topic:
            return self._apply_public(m, topic)
        e = m.get("e") or m.get("eventType")
        if e == "listenKeyWillExpire":
            asyncio.get_event_loop().create_task(self._renew())
            return None, None
        if e == "outboundContractAccountInfo":
            for b in m.get("B") or []:
                self.balance[b.get("a")] = {"coin": b.get("a"), "available": b.get("f"), "frozen": b.get("l"), "ts": m.get("E")}
            return "balance", {"balances": m.get("B")}
        if e == "outboundContractPositionInfo":
            return "position", self._apply_position(m)
        if e == "contractExecutionReport":
            return "order", self._apply_order(m)
        if e == "planExecutionReport":
            return "tpsl", self._apply_plan(m)
        if e == "ticketInfo":
            return "fill", {"symbol": from_toobit(m.get("s", "")), "qty": self._base(m.get("s", ""), m.get("q")), "price": m.get("p"),
                            "orderId": m.get("o"), "side": m.get("S"), "maker": m.get("m")}
        return None, None

    def _apply_public(self, m: dict, topic: str):
        tsym = m.get("symbol") or ""
        sym = from_toobit(tsym) if tsym else ""
        data = m.get("data")
        rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
        ts = m.get("sendTime")
        if topic == "realtimes":
            for d in rows:
                s = from_toobit(d.get("s") or tsym)
                self.tickers[s] = {**self.tickers.get(s, {}), "s": s, "la": d.get("c"), "o": d.get("o"), "h": d.get("h"),
                                   "l": d.get("l"), "b": self._base(d.get("s") or tsym, d.get("v")), "q": d.get("qv"), "ts": ts}
            return "ticker", rows
        if topic == "wholeRealTime":
            for d in rows:
                if not str(d.get("s", "")).endswith("-SWAP-USDT"):
                    continue
                s = from_toobit(d["s"])
                self.tickers[s] = {**self.tickers.get(s, {}), "s": s, "la": d.get("c"), "o": d.get("o"), "h": d.get("h"),
                                   "l": d.get("l"), "q": d.get("qv"), "r": d.get("P"), "ts": ts}
            return "tickers", rows
        if topic == "markPrice":
            for d in rows:   # docs: list of {symbol, markPrice}; live (2026-12): one {symbolId, price} object
                s = from_toobit(d.get("symbol") or d.get("symbolId") or tsym)
                mp = d.get("markPrice") or d.get("price")
                if mp:
                    self.prices[s] = {**self.prices.get(s, {}), "mp": mp, "ts": d.get("time") or ts}
            return "price", rows
        if topic == "trade":
            for d in rows:
                self.trades[sym].append({"t": d.get("t"), "p": d.get("p"), "v": self._base(tsym, d.get("q")),
                                         "s": "buy" if d.get("m") else "sell"})
            return "trade", rows
        if topic.startswith("kline"):
            iv = (m.get("params") or {}).get("klineType") or topic.split("_", 1)[-1]
            for d in rows:
                self.klines[(sym, f"market_kline_{iv}")] = {"o": d.get("o"), "h": d.get("h"), "l": d.get("l"), "c": d.get("c"),
                                                            "b": self._base(tsym, d.get("v")), "t": d.get("t"), "ts": ts}
            return "kline", rows
        if topic == "depth":
            for d in rows:
                book = {"asks": {str(p): self._base(tsym, q) for p, q in d.get("a") or []},
                        "bids": {str(p): self._base(tsym, q) for p, q in d.get("b") or []}, "ts": d.get("t") or ts}
                subs = {k for c in self._public for k in c.subs}
                chans = [ch for ch in ("depth_book1", "depth_book5", "depth_book15", "depth_books") if (sym, ch) in subs]
                for ch in chans or ["depth_book15"]:   # Toobit has one partial-book topic; every subscribed name gets it
                    self.books[(sym, ch)] = book
            return "depth", rows
        return topic, rows

    def _apply_position(self, m: dict) -> dict:
        tsym, side = m.get("s", ""), m.get("S")
        sym = from_toobit(tsym)
        pid = f"{sym}:{side}"
        qty = self._base(tsym, m.get("P")) or "0"
        is_new = pid not in self.positions
        closed = Decimal(str(qty or 0)) == 0
        d = {"positionId": pid, "symbol": sym, "side": side, "qty": qty, "availableQty": self._base(tsym, m.get("a")),
             "avgOpenPrice": m.get("p"), "liqPrice": m.get("f"), "margin": m.get("m"), "realizedPNL": m.get("r"),
             "unrealizedPNL": m.get("up"), "leverage": m.get("v"), "marginMode": m.get("mt"), "riskRate": m.get("rr"),
             "event": "CLOSE" if closed else ("OPEN" if is_new else "UPDATE"), "ts": m.get("E")}
        if closed:
            self.positions.pop(pid, None)
        else:
            self.positions[pid] = {**self.positions.get(pid, {}), **d}
        return d

    def _apply_order(self, m: dict) -> dict:
        tsym = m.get("s", "")
        z = Decimal(str(m.get("z") or 0))
        status = ORDER_STATUS.get(m.get("X", ""), m.get("X"))
        if status == "CANCELED" and z > 0:
            status = "PART_FILLED_CANCELED"
        avg = str(Decimal(str(m.get("Z") or 0)) / z) if z > 0 else None
        oid = str(m.get("i"))
        d = {"orderId": oid, "clientId": m.get("c"), "symbol": from_toobit(tsym), "side": m.get("S"),
             "tradeSide": "CLOSE" if m.get("C") else "OPEN", "type": m.get("o"), "priceType": m.get("pt"),
             "qty": self._base(tsym, m.get("q")), "price": m.get("p"), "averagePrice": avg, "dealAmount": self._base(tsym, m.get("z")),
             "fee": m.get("n"), "leverage": m.get("v"), "realizedPNL": m.get("rp"), "orderStatus": status, "ts": m.get("E")}
        if status in ("FILLED", "CANCELED", "PART_FILLED_CANCELED"):
            self.orders.pop(oid, None)
        else:
            self.orders[oid] = {**self.orders.get(oid, {}), **d}
        return d

    def _apply_plan(self, m: dict) -> dict:
        tsym = m.get("symbolId", "")
        sym = from_toobit(tsym)
        pot = str(m.get("planOrderType") or "")
        side = "LONG" if "_LONG_" in pot else "SHORT" if "_SHORT_" in pot else None
        status = m.get("status")
        leg = "TP" if pot.endswith("_PROFIT") else "SL" if pot.endswith("_LOSS") else "PLAN"
        oid = str(m.get("orderId"))
        d = {"orderId": oid, "symbol": sym, "positionId": f"{sym}:{side}" if side else None, "planOrderType": pot,
             "leg": leg, "triggerPrice": m.get("triggerPrice"), "qty": self._base(tsym, m.get("origQty")), "status": status,
             "event": "CREATE" if status == "ORDER_NEW" else "CLOSE",
             "meaning": f"{leg} {PLAN_MEANING.get(status, status)}", "ts": m.get("updateTime")}
        if status == "ORDER_NEW":
            self.tpsl[oid] = d
        else:
            self.tpsl.pop(oid, None)
        return d

    # ------------------------------------------------------------------ views
    def best_bid_ask(self, symbol: str) -> tuple[str | None, str | None]:
        for ch in ("depth_book1", "depth_book5", "depth_book15", "depth_books"):
            b = self.books.get((symbol, ch))
            if b and b["bids"] and b["asks"]:
                return max(b["bids"], key=Decimal), min(b["asks"], key=Decimal)
        return None, None

    def book_snapshot(self, symbol: str, depth: int = 10) -> dict | None:
        for ch in ("depth_books", "depth_book15", "depth_book5", "depth_book1"):
            b = self.books.get((symbol, ch))
            if b:
                bids = sorted(b["bids"].items(), key=lambda x: Decimal(x[0]), reverse=True)[:depth]
                asks = sorted(b["asks"].items(), key=lambda x: Decimal(x[0]))[:depth]
                return {"channel": ch, "bids": bids, "asks": asks, "ts": b.get("ts")}
        return None
