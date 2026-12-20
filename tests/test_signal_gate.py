"""The deterministic signal gate: scoring, aggregation and the task-entry block."""
import asyncio

import pytest

from bitunix_agent.agent.tools import Tool, ToolContext, ToolExecutor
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


async def run_tool(chat_id):
    opened = {}

    async def fake_open(ctx, **a):
        opened.update(a)
        return {"ok": True, "opened": True}

    tools = {"open_position": Tool("open_position", "test", {"type": "object"}, fake_open, mutating=True)}
    ex = ToolExecutor(tools, FakeServices())
    ctx = ToolContext(chat_id=chat_id, services=ex.s)
    res = await ex.execute("open_position", {"symbol": "BTCUSDT", "side": "LONG", "qty": 1}, ctx)
    return res, opened


def test_task_entry_passes_on_strong_signal(monkeypatch):
    monkeypatch.setenv("STRATEGY_GATE", "true")
    monkeypatch.setenv("STRATEGY_GATE_MIN_CONF", "60")
    monkeypatch.setenv("STRATEGY_GATE_TF_MIN_CONF", "60")
    res, opened = asyncio.run(run_tool("task:abc"))
    assert opened, res
    assert res.get("opened") is True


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
