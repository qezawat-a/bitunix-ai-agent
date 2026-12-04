import json

import httpx
import pytest

from bitunix_agent.agent.core import Agent
from bitunix_agent.config import Settings
from bitunix_agent.engine import indicators
from bitunix_agent.engine.trading import TradingEngine
from bitunix_agent.exchange.toobit import ToobitREST
from tests.fake_exchange import FakeExchange, position

ORDER = "/api/v2/futures/order"
BATCH = "/api/v2/futures/batch-orders"
LEVERAGE = "/api/v2/futures/leverage"
TRADING_STOP = "/api/v1/futures/position/trading-stop"
FLASH = "/api/v1/futures/flashClose"


def make(**s):
    fx = FakeExchange()
    rest = ToobitREST("K", "S", transport=httpx.MockTransport(fx))
    st = Settings(dry_run=False, db_path=":memory:", **s)
    return fx, rest, TradingEngine(rest, None, st)


def posts(fx, path):
    return [b for p, b in fx.posted if p == path]


@pytest.mark.asyncio
async def test_open_long_by_margin_sets_leverage_and_rounds():
    fx, rest, eng = make()
    r = await eng.open_position(symbol="btc", side="long", margin_usdt=100, leverage=20, stop_loss=59000, take_profit=62000)
    assert r["ok"], r
    assert posts(fx, LEVERAGE)[0]["leverage"] == "20"
    o = posts(fx, ORDER)[0]
    # 100 * 20 / 60000 = 0.03333 BTC -> basePrecision 4, round down -> 0.0333 BTC = 333 contracts of 0.0001
    assert o["quantity"] == "333" and o["side"] == "BUY" and o["positionSide"] == "LONG" and o["type"] == "MARKET"
    assert o["slTriggerBy"] == "CONTRACT_PRICE" and o["tpTriggerBy"] == "CONTRACT_PRICE"   # LAST price by default
    assert o["stopLoss"] == "59000" and o["takeProfit"] == "62000" and o["newClientOrderId"]


@pytest.mark.asyncio
async def test_bad_tpsl_direction_is_caught_before_sending():
    fx, rest, eng = make()
    r = await eng.open_position(symbol="BTCUSDT", side="SHORT", qty=0.01, take_profit=61000)
    assert not r["ok"] and "SHORT take-profit" in r["problems"][0]
    assert not posts(fx, ORDER)


@pytest.mark.asyncio
async def test_oversize_market_order_is_split_into_batches():
    fx, rest, eng = make()
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=1.2)  # max qty 0.5 BTC
    assert r["ok"] and r["chunks"] == ["0.5", "0.5", "0.2"]
    items = posts(fx, BATCH)[0]["items"]
    assert [i["quantity"] for i in items] == ["5000", "5000", "2000"] and {i["positionSide"] for i in items} == {"LONG"}


@pytest.mark.asyncio
async def test_hedge_partial_close_uses_v2_side_and_position_side():
    fx, rest, eng = make()
    fx.positions = [position("LONG", "0.1")]
    r = await eng.close_position(symbol="BTCUSDT", percent=50)
    assert r["ok"], r
    o = posts(fx, ORDER)[0]
    assert o["side"] == "SELL" and o["positionSide"] == "LONG" and o["quantity"] == "500" and o["type"] == "MARKET"
    assert "stopLoss" not in o and "takeProfit" not in o


@pytest.mark.asyncio
async def test_full_close_uses_flash_close():
    fx, rest, eng = make()
    fx.positions = [position("SHORT", "0.1")]
    r = await eng.close_position(symbol="BTCUSDT")
    assert r["method"] == "flash_close_position" and posts(fx, FLASH)[0] == {"symbol": "BTC-SWAP-USDT", "side": "SHORT"}


@pytest.mark.asyncio
async def test_position_tpsl_vs_partial_tpsl():
    fx, rest, eng = make()
    fx.positions = [position("LONG", "0.1", flp="40000")]
    r = await eng.set_tpsl(symbol="BTCUSDT", take_profit=65000, stop_loss=58000)
    assert r["method"] == "place_position_tpsl_order"
    full = posts(fx, TRADING_STOP)[0]
    assert full["takeProfit"] == "65000" and full["stopLoss"] == "58000" and "tpSize" not in full
    r = await eng.set_tpsl(symbol="BTCUSDT", take_profit=65000, percent=50)
    assert r["method"] == "place_tpsl_order"
    b = posts(fx, TRADING_STOP)[1]
    assert b["tpSize"] == "500" and b["side"] == "LONG"
    bad = await eng.set_tpsl(symbol="BTCUSDT", stop_loss=39000)
    assert not bad["ok"] and "liquidation" in bad["problems"][0]


@pytest.mark.asyncio
async def test_existing_full_position_sl_is_amended_on_v2():
    fx, rest, eng = make()
    fx.positions = [position("LONG", "0.1", flp="40000")]
    fx.tpsl = [{"orderId": "11", "symbol": "BTC-SWAP-USDT", "price": "0", "origQty": "0", "type": "STOP_PROFIT_LOSS_MARKET",
                "side": "SELL", "positionSide": "LONG", "status": "ORDER_NEW", "stopPrice": "55000", "triggerBy": "CONTRACT_PRICE",
                "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP"}]
    r = await eng.set_tpsl(symbol="BTCUSDT", stop_loss=58000)
    assert r["ok"] and r["method"] == "modify_position_tpsl_order"
    upd = posts(fx, "/api/v2/futures/algo-order/update")[0]
    assert upd["orderId"] == "11" and upd["type"] == "STOP_PROFIT_LOSS" and upd["stopPrice"] == "58000"
    assert "quantity" not in upd and not posts(fx, TRADING_STOP)


@pytest.mark.asyncio
async def test_risk_guard_returns_adjusted_plan():
    fx, rest, eng = make(max_leverage=20)
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, leverage=50)
    assert not r["ok"] and r["stage"] == "risk" and r["adjusted_plan"]["leverage"] == 20


def test_indicators_basic():
    candles = [{"open": 100 + i, "high": 101 + i, "low": 99 + i, "close": 100.5 + i, "baseVol": 10} for i in range(120)]
    s = indicators.summarize(candles)
    assert s["trend"] == "up" and s["rsi14"] > 70 and s["atr14"] > 0


# ---------------------------------------------------------------------- agent loop with a scripted LLM
class ScriptedLLM:
    def __init__(self, script):
        self.script = list(script)
        self.model = "scripted"

    async def chat(self, system, messages, tools):
        assert "NEVER SAY" in system and len(tools) > 70
        step = self.script.pop(0)
        if isinstance(step, str):
            return {"content": step, "tool_calls": [], "raw_assistant": {"role": "assistant", "content": step}}
        name, args = step
        if callable(args):
            args = args(messages)
        call = {"id": f"c{len(self.script)}", "name": name, "arguments": args}
        return {"content": "", "tool_calls": [call], "raw_assistant": {"role": "assistant", "content": "", "tool_calls": [
            {"id": call["id"], "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}}


@pytest.mark.asyncio
async def test_agent_confirmation_flow_end_to_end():
    fx = FakeExchange()
    st = Settings(dry_run=False, db_path=":memory:", confirm_trades="always", llm_api_key="", toobit_api_key="K", toobit_api_secret="S")
    agent = Agent(st)
    agent.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(fx))
    def last_cid(messages):
        return {"confirmation_id": json.loads(messages[-1]["content"])["confirmation_id"]}
    agent.llm = ScriptedLLM([("open_position", {"symbol": "BTCUSDT", "side": "LONG", "qty": 0.01}), "Confirm long 0.01 BTC?"])
    r1 = await agent.chat("t", "long 0.01 btc")
    assert "Confirm" in r1 and not posts(fx, ORDER)
    pend = agent.db.pending_confirmations("t")
    assert len(pend) == 1
    agent.llm = ScriptedLLM([("confirm_action", {"confirmation_id": pend[0]["id"]}), "Done, order accepted."])
    r2 = await agent.chat("t", "yes")
    assert posts(fx, ORDER)[0]["quantity"] == "100" and "accepted" in r2
    assert agent.db.journal_rows()[0]["ok"] == 1
    await agent.stop()


@pytest.mark.asyncio
async def test_agent_tool_error_is_fed_back_not_raised():
    st = Settings(dry_run=False, db_path=":memory:", llm_api_key="")
    agent = Agent(st)
    agent.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})))
    seen = {}
    def grab(messages):
        seen["err"] = json.loads(messages[-1]["content"])
        return {"name": "-1121"}
    agent.llm = ScriptedLLM([("api_get_funding_rate", {"symbol": "NOPEUSDT"}), ("api_docs", grab), "Symbol not listed; try get_trading_pairs."])
    await agent.chat("t2", "funding for NOPE")
    assert seen["err"]["code"] == -1121 and seen["err"]["hint"]
    await agent.stop()
