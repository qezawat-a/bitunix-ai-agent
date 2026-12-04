import pytest

from tests.fake_exchange import position
from tests.test_engine_and_agent import ORDER, TRADING_STOP, make, posts


@pytest.mark.asyncio
async def test_ladder_places_one_partial_tp_per_rung():
    fx, rest, eng = make()
    fx.positions = [position("LONG", "0.1")]
    r = await eng.set_tp_ladder(symbol="BTCUSDT", prices=[63000, 61000, 62000, 64000])
    assert r["ok"], r
    sent = posts(fx, TRADING_STOP)
    assert [o["takeProfit"] for o in sent] == ["61000", "62000", "63000", "64000"]   # nearest first
    assert [o["tpSize"] for o in sent] == ["250", "250", "250", "250"]                # 0.025 BTC = 250 contracts each
    assert all("stopLoss" not in o for o in sent)                                     # no whole-position order


@pytest.mark.asyncio
async def test_ladder_last_rung_takes_remainder_and_list_via_set_tpsl():
    fx, rest, eng = make()
    fx.positions = [position("LONG", "0.1001")]
    r = await eng.set_tpsl(symbol="BTCUSDT", take_profit=[61000, 62000, 63000])
    assert r["ok"], r
    q = [o["tpSize"] for o in posts(fx, TRADING_STOP)]
    assert sum(int(x) for x in q) == 1001


@pytest.mark.asyncio
async def test_ladder_rejects_tp_on_wrong_side():
    fx, rest, eng = make()
    fx.positions = [position("LONG", "0.1")]
    r = await eng.set_tp_ladder(symbol="BTCUSDT", prices=[50000, 62000])
    assert not r["ok"] and r["stage"] == "preflight"
    assert not posts(fx, TRADING_STOP)


@pytest.mark.asyncio
async def test_open_position_with_take_profits_places_ladder(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from bitunix_agent.agent.tools import ToolContext, build_tools
    fx, rest, eng = make()

    async def fast_sleep(_):
        fx.positions = [position("LONG", "0.04")]
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    tool = build_tools()["open_position"]
    ctx = ToolContext(chat_id="t", services=SimpleNamespace(engine=eng, rest=rest))
    r = await tool.fn(ctx, symbol="BTCUSDT", side="LONG", qty=0.04, stop_loss=59000, take_profits=[61000, 62000])
    assert r["ok"] and r["tp_ladder"]["ok"], r
    assert [o["tpSize"] for o in posts(fx, TRADING_STOP)] == ["200", "200"]
    assert "takeProfit" not in posts(fx, ORDER)[0] and posts(fx, ORDER)[0]["stopLoss"] == "59000"
