"""The deterministic signal gate: scoring, aggregation and the task-entry block."""
import asyncio

import pytest

from bitunix_agent.agent.tools import Tool, ToolContext, ToolExecutor, build_tools
from bitunix_agent.engine.signal import aggregate, score_timeframe


def summary(**kw):
    base = {"last_close": 100.0, "ema20": 95.0, "ema50": 90.0, "macd": 1.0, "macd_signal": 0.5, "macd_hist": 0.5,
            "bb_upper": 110.0, "bb_mid": 95.0, "bb_lower": 85.0, "stoch_rsi_k": 55.0, "stoch_rsi_d": 45.0,
            "adx14": 30.0, "trend": "up", "rsi14": 60.0}
    base.update(kw)
    return base


def test_full_bull_is_100():
    s = score_timeframe(summary())
    assert s["direction"] == "LONG"
    assert s["confidence"] == 100.0
    assert s["agree"] == 5


def test_three_of_five_is_60():
    # EMA yes, MACD yes, ADX yes; StochRSI no (k<d), Bollinger no (price above upper band)
    s = score_timeframe(summary(stoch_rsi_k=40, stoch_rsi_d=60, last_close=115.0))
    assert s["confidence"] == 60.0
    assert s["agree"] == 3
    assert s["direction"] == "LONG"


def test_mixed_votes_are_neutral():
    s = score_timeframe(summary(ema20=95.0, ema50=95.0, macd=1.0, macd_signal=1.0, macd_hist=0.0, adx14=10,
                                stoch_rsi_k=50.0, stoch_rsi_d=50.0, last_close=100.0, bb_mid=100.0))
    assert s["direction"] is None
    assert s["confidence"] == 0.0


def test_no_data_fails_closed():
    s = score_timeframe({"error": "need >= 30 candles, got 5"})
    assert s["direction"] is None
    assert s["confidence"] == 0


def tf(conf, direction="LONG"):
    agree = int(conf // 20)
    return {"direction": direction, "confidence": float(conf), "agree": agree, "strategies": {}}


def test_aggregate_pass():
    out = aggregate({"1m": tf(80), "5m": tf(100), "15m": tf(100)}, min_conf=80, tf_min_conf=60, tf_agree=3, min_strategies=3)
    assert out["pass"] is True
    assert out["direction"] == "LONG"


def test_aggregate_blocks_weak_1m():
    out = aggregate({"1m": tf(20), "5m": tf(60), "15m": tf(100)}, min_conf=80, tf_min_conf=60, tf_agree=3, min_strategies=3)
    assert out["pass"] is False
    assert any("per-TF" in r for r in out["reasons"])


def test_aggregate_blocks_low_average():
    out = aggregate({"1m": tf(60), "5m": tf(60), "15m": tf(100)}, min_conf=80, tf_min_conf=60, tf_agree=3, min_strategies=3)
    assert out["pass"] is False
    assert any("average" in r for r in out["reasons"])


def test_aggregate_blocks_disagreement():
    out = aggregate({"1m": tf(100, "LONG"), "5m": tf(100, "SHORT"), "15m": tf(100, "LONG")},
                    min_conf=80, tf_min_conf=60, tf_agree=3, min_strategies=3)
    assert out["pass"] is False


def test_extension_atr_is_reported():
    s = score_timeframe(summary(atr14=2.5))
    assert s["extension_atr"] == 2.0  # (100 - 95) / 2.5


def test_aggregate_blocks_chasing_a_vertical_move():
    extended = {**tf(100), "extension_atr": 3.5}
    out = aggregate({"1m": extended, "5m": tf(100), "15m": tf(100)},
                    min_conf=80, tf_min_conf=60, tf_agree=3, min_strategies=3, max_extension_atr=2.0)
    assert out["pass"] is False
    assert any("overextended" in r for r in out["reasons"])


# ---------------------------------------------------------------- executor enforcement
class FakeDB:
    def __init__(self):
        self.journaled = []

    def journal(self, *a):
        self.journaled.append(a)

    def add_confirmation(self, *a):
        raise AssertionError("a blocked entry must not ask for confirmation")

    def pending_confirmations(self, *a):
        return []


class FakeRest:
    dry_run = False

    async def get_kline(self, symbol, interval, limit=200):
        # strong uptrend candles for every timeframe
        return [{"time": i * 60000, "open": 100 + i, "high": 101 + i, "low": 99 + i,
                 "close": 100.5 + i, "baseVol": 1} for i in range(200)]


class FakeEngine:
    def __init__(self):
        self.rest = FakeRest()


class FakeSettings:
    confirm_trades = "never"
    confirm_above_notional = 0


class FakeServices:
    def __init__(self):
        self.rest = FakeRest()
        self.engine = FakeEngine()
        self.db = FakeDB()
        self.settings = FakeSettings()


async def run_named(chat_id, name, args):
    opened = {}

    async def fake(ctx, **a):
        opened.update(a)
        return {"ok": True, "opened": True}

    tools = {name: Tool(name, "test", {"type": "object"}, fake, mutating=True)}
    ex = ToolExecutor(tools, FakeServices())
    ctx = ToolContext(chat_id=chat_id, services=ex.s)
    res = await ex.execute(name, args, ctx)
    return res, opened


async def run_tool(chat_id):
    return await run_named(chat_id, "open_position", {"symbol": "BTCUSDT", "side": "LONG", "qty": 1})


def test_task_entry_passes_on_strong_signal(monkeypatch):
    monkeypatch.setenv("STRATEGY_GATE", "true")
    monkeypatch.setenv("STRATEGY_GATE_MIN_CONF", "60")
    monkeypatch.setenv("STRATEGY_GATE_TF_MIN_CONF", "60")
    monkeypatch.setenv("STRATEGY_GATE_MAX_ATR", "100")  # the synthetic trend is very extended
    res, opened = asyncio.run(run_tool("task:abc"))
    assert opened, res
    assert res.get("opened") is True


def test_task_entry_blocked_when_price_is_extended(monkeypatch):
    monkeypatch.setenv("STRATEGY_GATE", "true")
    monkeypatch.setenv("STRATEGY_GATE_MIN_CONF", "60")
    monkeypatch.setenv("STRATEGY_GATE_TF_MIN_CONF", "60")
    monkeypatch.setenv("STRATEGY_GATE_MAX_ATR", "1")  # chasing: the synthetic trend is far from EMA20
    res, opened = asyncio.run(run_tool("task:abc"))
    assert not opened
    assert res["error"] == "signal_gate_blocked"
    assert any("overextended" in r for r in res["verdict"]["reasons"])


def test_task_entry_blocked_when_signal_weak(monkeypatch):
    monkeypatch.setenv("STRATEGY_GATE", "true")
    monkeypatch.setenv("STRATEGY_GATE_MIN_CONF", "101")  # impossible -> must block
    res, opened = asyncio.run(run_tool("task:abc"))
    assert not opened
    assert res["error"] == "signal_gate_blocked"


def test_manual_chat_entry_is_not_gated(monkeypatch):
    monkeypatch.setenv("STRATEGY_GATE", "true")
    monkeypatch.setenv("STRATEGY_GATE_MIN_CONF", "101")
    res, opened = asyncio.run(run_tool("tg:1"))
    assert opened
    assert res.get("opened") is True


def _pass_long(monkeypatch):
    monkeypatch.setenv("STRATEGY_GATE", "true")
    monkeypatch.setenv("STRATEGY_GATE_MIN_CONF", "60")
    monkeypatch.setenv("STRATEGY_GATE_TF_MIN_CONF", "60")
    monkeypatch.setenv("STRATEGY_GATE_MAX_ATR", "100")  # the synthetic trend is very extended


BATCH_CLOSE = {"symbol": "BTCUSDT", "orderList": [{"side": "SELL", "tradeSide": "CLOSE", "qty": "1", "orderType": "MARKET", "positionId": "p"}]}
BATCH_OPEN_BUY = {"symbol": "BTCUSDT", "orderList": [{"side": "BUY", "tradeSide": "OPEN", "qty": "1", "orderType": "MARKET"}]}
BATCH_OPEN_SELL = {"symbol": "BTCUSDT", "orderList": [{"side": "SELL", "tradeSide": "OPEN", "qty": "1", "orderType": "MARKET"}]}


def test_batch_all_closes_is_never_gated(monkeypatch):
    monkeypatch.setenv("STRATEGY_GATE", "true")
    monkeypatch.setenv("STRATEGY_GATE_MIN_CONF", "101")  # the gate would fail if it ran
    res, opened = asyncio.run(run_named("task:abc", "api_batch_order", BATCH_CLOSE))
    assert opened, res
    assert res.get("opened") is True


def test_batch_entry_matching_direction_passes(monkeypatch):
    _pass_long(monkeypatch)
    res, opened = asyncio.run(run_named("task:abc", "api_batch_order", BATCH_OPEN_BUY))
    assert opened, res
    assert res.get("opened") is True


def test_batch_entry_wrong_direction_is_blocked(monkeypatch):
    _pass_long(monkeypatch)
    res, opened = asyncio.run(run_named("task:abc", "api_batch_order", BATCH_OPEN_SELL))
    assert not opened
    assert res["error"] == "signal_gate_blocked"
    assert any("signal direction is LONG" in r for r in res["verdict"]["reasons"])


def test_batch_close_does_not_exempt_an_entry(monkeypatch):
    _pass_long(monkeypatch)
    mixed = {"symbol": "BTCUSDT", "orderList": BATCH_CLOSE["orderList"] + BATCH_OPEN_SELL["orderList"]}
    res, opened = asyncio.run(run_named("task:abc", "api_batch_order", mixed))
    assert not opened
    assert res["error"] == "signal_gate_blocked"


def test_manual_chat_batch_is_not_gated(monkeypatch):
    monkeypatch.setenv("STRATEGY_GATE", "true")
    monkeypatch.setenv("STRATEGY_GATE_MIN_CONF", "101")
    res, opened = asyncio.run(run_named("tg:1", "api_batch_order", BATCH_OPEN_SELL))
    assert opened
    assert res.get("opened") is True


# ---------------------------------------------------------------- schedule tools
class ToolDB:
    def __init__(self):
        self.rows = [{"id": "t1", "chat_id": "tg:1", "every_sec": 60, "prompt": "watch"}]
        self.deleted = []
        self.added = []

    def tasks(self, chat_id=None):
        if chat_id:
            return [t for t in self.rows if t["chat_id"] == chat_id]
        return list(self.rows)

    def add_task(self, chat_id, every_sec, prompt, first_run=None):
        self.added.append({"chat_id": chat_id, "every_sec": every_sec, "prompt": prompt})
        return "t2"

    def delete_task(self, tid):
        self.deleted.append(tid)
        self.rows = [t for t in self.rows if t["id"] != tid]

    def delete_all_tasks(self):
        n = len(self.rows)
        self.rows = []
        self.deleted.append("all")
        return n

    def _x(self, sql, args=()):
        pass


def _schedule_executor(chat_id):
    names = ("schedule_task", "update_task", "delete_task", "delete_all_tasks")
    tools = {k: t for k, t in build_tools().items() if k in names}
    svc = FakeServices()
    svc.db = ToolDB()
    ex = ToolExecutor(tools, svc)
    return ex, ToolContext(chat_id=chat_id, services=svc), svc


def test_task_context_can_manage_schedules():
    ex, ctx, svc = _schedule_executor("task:abc")
    calls = (("schedule_task", {"every_minutes": 5, "instruction": "x"}),
             ("update_task", {"task_id": "t1", "every_minutes": 5}),
             ("delete_task", {"task_id": "t1"}),
             ("delete_all_tasks", {}))
    for name, args in calls:
        res = asyncio.run(ex.execute(name, args, ctx))
        assert res["ok"] is True, (name, res)
    assert svc.db.deleted == ["t1", "all"]
    assert svc.db.added and svc.db.added[0]["chat_id"] == "task:abc"


def test_owner_chat_can_manage_schedules():
    ex, ctx, svc = _schedule_executor("tg:1")
    res = asyncio.run(ex.execute("delete_all_tasks", {}, ctx))
    assert res["ok"] is True and res["deleted"] == 1 and res["remaining"] == 0
    assert svc.db.deleted == ["all"]
