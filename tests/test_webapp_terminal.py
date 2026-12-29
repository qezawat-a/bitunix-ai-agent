"""Web app terminal endpoints: symbol list, order-ticket context, history; stop / stop-limit entries kept by the agent."""
import asyncio
import json

import httpx
from starlette.testclient import TestClient

from bitunix_agent.agent.tools import ToolContext
from bitunix_agent.interfaces.http_api import build_app
from bitunix_agent.interfaces.webapp import merge_symbols
from tests.fake_exchange import NULL_PAIR, PAIR, FakeExchange
from tests.test_webapp import agent

H = {"Authorization": "Bearer tok"}


class TermExchange(FakeExchange):
    def __call__(self, req: httpx.Request):
        p = req.url.path
        if p.endswith("/market/trading_pairs"):
            return self.ok([PAIR, {**PAIR, "symbol": "ETHUSDT", "base": "ETH", "quotePrecision": 2, "maxLeverage": 100},
                            {**NULL_PAIR, "symbolStatus": "CLOSE"}])
        if p.endswith("/market/tickers"):
            return self.ok([{"symbol": "BTCUSDT", "lastPrice": self.mark, "open": "50000", "quoteVol": "100", "markPrice": self.mark},
                            {"symbol": "ETHUSDT", "lastPrice": "3000", "open": "3300", "quoteVol": "900", "markPrice": "3000"}])
        if p.endswith("/trade/get_history_trades"):
            return self.ok({"tradeList": [{"tradeId": "f1", "symbol": "BTCUSDT", "qty": "0.1", "price": "60000", "side": "BUY", "fee": "3.6"}], "total": 1})
        if p.endswith("/trade/get_history_orders"):
            return self.ok({"orderList": [{"orderId": "o1", "symbol": "BTCUSDT", "status": "FILLED"}], "total": 1})
        if p.endswith("/position/get_history_positions"):
            return httpx.Response(200, json={"code": 10002, "msg": "Parameter Error"})
        if p.endswith("/trade/cancel_orders"):
            body = json.loads(req.content)
            self.posted.append((p, body))
            return self.ok({"successList": [{"orderId": o.get("orderId")} for o in body["orderList"]], "failureList": []})
        return super().__call__(req)


def make(**kw):
    fx = TermExchange("HEDGE", mark="60000")
    a = agent(api_token="tok", **kw)
    a.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(fx))
    return fx, a


def test_merge_symbols_sorts_by_volume_and_skips_closed():
    rows = merge_symbols([PAIR, {**PAIR, "symbol": "ETHUSDT"}, {**PAIR, "symbol": "OFFUSDT", "symbolStatus": "CLOSE"}],
                         [{"symbol": "BTCUSDT", "lastPrice": "110", "open": "100", "quoteVol": "5"},
                          {"symbol": "ETHUSDT", "last": "50", "open": "100", "quoteVol": "50"}])
    assert [r["s"] for r in rows] == ["ETHUSDT", "BTCUSDT"]
    assert rows[1]["chg"] == 10.0 and rows[0]["chg"] == -50.0 and rows[0]["last"] == 50.0
    assert rows[1]["pp"] == 1 and rows[1]["maxLev"] == 200


def test_symbols_symbol_info_history_endpoints():
    fx, a = make()
    with TestClient(build_app(a)) as c:
        assert c.get("/v1/webapp/symbols").status_code == 401
        r = c.get("/v1/webapp/symbols", headers=H).json()
        assert [x["s"] for x in r["symbols"]] == ["ETHUSDT", "BTCUSDT"] and r["count"] == 2
        assert r["symbols"][1]["last"] == 60000 and r["symbols"][1]["chg"] == 20.0
        info = c.get("/v1/webapp/symbol/btc", headers=H).json()
        assert info["symbol"] == "BTCUSDT" and info["rules"]["pp"] == 1 and info["rules"]["maxLev"] == 200
        assert info["leverage"] == 10 and info["margin_mode"] == "CROSS" and info["available"] == 1000
        assert info["position_mode"] == "HEDGE" and info["fees"]["taker"] > 0 and info["stop_orders"] == []
        h = c.get("/v1/webapp/history?symbol=BTCUSDT&limit=20", headers=H).json()
        assert h["fills"][0]["tradeId"] == "f1" and h["orders"][0]["orderId"] == "o1"
        assert "error" in h["positions"]  # one failing list does not break the others


def test_cancel_order_tool():
    fx, a = make(confirm_trades="never")
    with TestClient(build_app(a)) as c:
        r = c.post("/v1/tools/cancel_order", json={"symbol": "BTCUSDT", "order_id": "o9"}, headers=H).json()
        assert r["ok"] is True
        assert fx.posted[-1] == ("/api/v1/futures/trade/cancel_orders", {"symbol": "BTCUSDT", "orderList": [{"orderId": "o9"}]})
        assert c.post("/v1/tools/cancel_order", json={"symbol": "BTCUSDT"}, headers=H).json()["ok"] is False


def test_stop_order_needs_confirmation_then_triggers_once():
    fx, a = make(confirm_trades="always")
    ctx = ToolContext(chat_id="app:webapp", services=a.services)
    ex = a.executor

    async def run():
        r = await ex.execute("place_stop_order", {"symbol": "BTCUSDT", "side": "LONG", "kind": "STOP", "trigger_price": 61000,
                                                  "qty": 0.01, "leverage": 10, "stop_loss": 59000}, ctx)
        assert r["status"] == "PENDING_CONFIRMATION"
        r = await ex.execute("confirm_action", {"confirmation_id": r["confirmation_id"]}, ctx)
        assert r["ok"] and r["triggers_when"].startswith("price >= 61000")
        sid = r["stop_order_id"]
        assert [o["id"] for o in a.db.stop_orders()] == [sid]
        sent = []

        async def note(chat, text):
            sent.append((chat, text))
        a.monitor.notify = note
        await a.monitor._stop_orders()              # 60000 < 61000: nothing yet
        assert not [p for p, _ in fx.posted if p.endswith("/trade/place_order")]
        fx.mark = "61500"
        await a.monitor._stop_orders()
        orders = [b for p, b in fx.posted if p.endswith("/trade/place_order")]
        assert len(orders) == 1 and orders[0]["side"] == "BUY" and orders[0]["orderType"] == "MARKET" and float(orders[0]["slPrice"]) == 59000
        await a.monitor._stop_orders()              # fired once only
        assert len([p for p, _ in fx.posted if p.endswith("/trade/place_order")]) == 1
        assert a.db.stop_orders() == [] and "triggered" in sent[0][1] and sent[0][0] == "app:webapp"
        assert any(j["action"] == "stop_order_triggered" for j in a.db.journal_rows(10))

    asyncio.run(run())


def test_stop_limit_validation_and_cancel():
    fx, a = make(confirm_trades="never")
    ctx = ToolContext(chat_id="app:webapp", services=a.services)

    async def run():
        ex = a.executor
        bad = await ex.execute("place_stop_order", {"symbol": "BTCUSDT", "side": "SHORT", "kind": "STOP_LIMIT", "trigger_price": 59000, "qty": 0.01}, ctx)
        assert bad["ok"] is False and "limit_price" in bad["problems"][0]
        nosize = await ex.execute("place_stop_order", {"symbol": "BTCUSDT", "side": "SHORT", "kind": "STOP", "trigger_price": 59000}, ctx)
        assert nosize["ok"] is False
        r = await ex.execute("place_stop_order", {"symbol": "BTCUSDT", "side": "SHORT", "kind": "STOP_LIMIT", "trigger_price": 59000,
                                                  "limit_price": 58950, "margin_usdt": 20, "leverage": 5}, ctx)
        assert r["ok"] and "<=" in r["triggers_when"] and r["then"]["order_type"] == "LIMIT" and r["then"]["price"] == "58950.0"
        lst = await ex.execute("list_stop_orders", {"symbol": "BTCUSDT"}, ctx)
        assert lst[0]["kind"] == "STOP_LIMIT" and lst[0]["args"]["margin_usdt"] == 20
        assert (await ex.execute("cancel_stop_order", {"stop_order_id": r["stop_order_id"]}, ctx))["ok"]
        assert a.db.stop_orders() == []
        assert (await ex.execute("cancel_stop_order", {"stop_order_id": r["stop_order_id"]}, ctx))["ok"] is False
        fx.mark = "58000"
        await a.monitor._stop_orders()  # cancelled: never fires
        assert not [p for p, _ in fx.posted if p.endswith("/trade/place_order")]

    asyncio.run(run())


def test_app_page_has_terminal_parts_and_parses():
    import re
    import shutil
    import subprocess
    import tempfile
    from bitunix_agent.interfaces.webapp import PAGE
    html = PAGE.read_text(encoding="utf-8")
    for part in ('id="symBtn"', 'id="symMenu"', 'id="ticket"', 'id="tkSubmit"', 'id="indMenu"', 'id="replayBar"', 'id="liveBtn"',
                 'data-tab="fills"', 'data-tab="hist"', 'data-tab="alerts"', "'1w'", "place_stop_order", "ResizeObserver"):
        assert part in html, part
    assert "<datalist" not in html  # Firefox Android never showed it: the arrow did nothing
    node = shutil.which("node")
    if not node:
        return
    js = re.search(r"<script>\n'use strict';(.*)</script>", html, re.S).group(1)
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(js)
    r = subprocess.run([node, "--check", f.name], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
