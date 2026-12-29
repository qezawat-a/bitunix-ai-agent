"""Run the web app (/app) against an in-memory fake Bitunix, for UI work and headless screenshots.

    PYTHONPATH=. python tools/webapp_preview.py [port]      -> http://127.0.0.1:8765/app?token=preview

Nothing reaches the real exchange: REST goes to tests.fake_exchange (with generated candles, a position, an open
order and a TP/SL), and the /v1/market socket is replaced by a local feed that sends a ticker, depth and kline ticks.
"""
from __future__ import annotations

import asyncio
import json
import math
import random
import sys
import time

import httpx

sys.path.insert(0, ".")
from tests.fake_exchange import PAIR, FakeExchange  # noqa: E402

SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "ADAUSDT", "LINKUSDT", "AVAXUSDT", "SUIUSDT"]


class PreviewExchange(FakeExchange):
    def __init__(self):
        super().__init__("HEDGE", mark="60000")
        random.seed(7)
        t = (int(time.time() * 1000) // 900_000) * 900_000 - 600 * 900_000
        p = 58000.0
        self.klines = []
        for i in range(600):
            o = p
            p = max(1000, p * (1 + random.gauss(0, 0.004) + 0.0004 * math.sin(i / 40)))
            h, lo = max(o, p) * (1 + random.random() * 0.002), min(o, p) * (1 - random.random() * 0.002)
            self.klines.append({"open": f"{o:.1f}", "high": f"{h:.1f}", "low": f"{lo:.1f}", "close": f"{p:.1f}",
                                "baseVol": f"{random.random() * 50 + 5:.3f}", "time": t + i * 900_000})
        self.mark = f"{p:.1f}"
        self.last = p
        self.positions = [{"positionId": "p1", "symbol": "BTCUSDT", "side": "LONG", "qty": "0.05", "avgOpenPrice": f"{p * 0.99:.1f}",
                           "leverage": 10, "marginMode": "CROSS", "positionMode": "HEDGE", "margin": f"{p * 0.05 / 10:.2f}",
                           "unrealizedPNL": f"{p * 0.05 * 0.01:.2f}", "liqPrice": f"{p * 0.9:.1f}", "realizedPNL": "0", "fee": "0.5"}]
        self.tpsl = [{"id": "t1", "positionId": "p1", "symbol": "BTCUSDT", "tpPrice": f"{p * 1.03:.1f}", "slPrice": f"{p * 0.975:.1f}",
                      "tpStopType": "MARK_PRICE", "slStopType": "MARK_PRICE", "tpQty": None, "slQty": None}]
        self.orders = [{"orderId": "o9", "symbol": "BTCUSDT", "side": "BUY", "orderType": "LIMIT", "qty": "0.02",
                        "price": f"{p * 0.985:.1f}", "tradeSide": "OPEN", "reduceOnly": False, "status": "NEW", "leverage": 10}]

    def __call__(self, req: httpx.Request):
        path = req.url.path
        if path.endswith("/market/kline"):
            end = req.url.params.get("endTime")
            rows = [k for k in self.klines if end is None or k["time"] < int(end)]
            return self.ok([{**k, "time": k["time"]} for k in rows[-200:]])
        if path.endswith("/market/trading_pairs"):
            return self.ok([{**PAIR, "symbol": s, "base": s[:-4]} for s in SYMS])
        if path.endswith("/market/tickers"):
            out = []
            for i, s in enumerate(SYMS):
                last = self.last if s == "BTCUSDT" else 100.0 / (i + 1)
                out.append({"symbol": s, "lastPrice": f"{last}", "last": f"{last}", "markPrice": f"{last}",
                            "open": f"{last / (1 + (i - 4) / 100):.6f}", "quoteVol": f"{(10 - i) * 1e7}", "baseVol": "1",
                            "high": f"{last * 1.02}", "low": f"{last * 0.98}"})
            return self.ok(out)
        if path.endswith("/trade/get_pending_orders"):
            return self.ok({"orderList": self.orders, "total": len(self.orders)})
        if path.endswith("/trade/get_history_trades"):
            return self.ok({"tradeList": [{"tradeId": "f1", "orderId": "o1", "symbol": "BTCUSDT", "qty": "0.05", "price": self.positions[0]["avgOpenPrice"],
                                           "side": "BUY", "tradeSide": "OPEN", "fee": "0.5", "realizedPNL": "0", "ctime": int(time.time() * 1000) - 3600_000,
                                           "roleType": "TAKER", "orderType": "MARKET"}], "total": 1})
        if path.endswith("/trade/get_history_orders"):
            return self.ok({"orderList": [{"orderId": "o1", "symbol": "BTCUSDT", "qty": "0.05", "tradeQty": "0.05", "price": "0",
                                           "avgPrice": self.positions[0]["avgOpenPrice"], "side": "BUY", "orderType": "MARKET",
                                           "status": "FILLED", "ctime": int(time.time() * 1000) - 3600_000}], "total": 1})
        if path.endswith("/position/get_history_positions"):
            return self.ok({"positionList": [], "total": 0})
        return super().__call__(req)


def build():
    from bitunix_agent.agent.core import Agent
    from bitunix_agent.config import Settings
    from bitunix_agent.interfaces.http_api import build_app
    from starlette.routing import WebSocketRoute

    fx = PreviewExchange()
    a = Agent(Settings(db_path=":memory:", api_token="preview", llm_api_key="", bitunix_api_key="K",
                       bitunix_secret_key="S", dry_run=True))
    a.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(fx))
    app = build_app(a)

    async def fake_market(ws):  # local feed instead of the Bitunix public socket
        await ws.accept()
        await ws.send_text(json.dumps({"type": "status", "feed": "live"}))
        ms = 900_000
        try:
            while True:
                p = fx.last * (1 + random.gauss(0, 0.0005))
                fx.last = p
                now = int(time.time() * 1000)
                await ws.send_text(json.dumps({"type": "market", "ch": "ticker", "data": {"la": f"{p:.1f}", "o": f"{p * 0.99:.1f}",
                                                                                         "b": f"{p - 0.1:.1f}", "a": f"{p + 0.1:.1f}"}}))
                await ws.send_text(json.dumps({"type": "market", "ch": "depth_book15", "data": {
                    "a": [[f"{p + 0.1 + i * 2:.1f}", f"{random.random() * 3:.3f}"] for i in range(15)],
                    "b": [[f"{p - 0.1 - i * 2:.1f}", f"{random.random() * 3:.3f}"] for i in range(15)]}}))
                last = fx.klines[-1]
                await ws.send_text(json.dumps({"type": "market", "ch": "market_kline_15min", "ts": now, "data": {
                    "o": last["close"], "h": f"{max(p, float(last['close'])):.1f}", "l": f"{min(p, float(last['close'])):.1f}",
                    "c": f"{p:.1f}", "b": "3"}}))
                await asyncio.sleep(1)
        except Exception:
            return
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/v1/market"] + [WebSocketRoute("/v1/market", fake_market)]
    return app


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(build(), host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8765, log_level="warning")
