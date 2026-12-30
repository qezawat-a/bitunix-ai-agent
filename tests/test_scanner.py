import asyncio
import math
from decimal import Decimal

import pytest

from bitunix_agent.engine import indicators as ind
from bitunix_agent.engine import scanner as sc


def _candles(n=200, slope=0.002, start=1.0):
    out, p = [], start
    for i in range(n):
        o = p
        p = p * (1 + slope + 0.004 * math.sin(i / 3))
        out.append({"open": o, "high": max(o, p) * 1.001, "low": min(o, p) * 0.999, "close": p, "baseVol": 100})
    return out


def test_vote_uptrend_is_long_and_downtrend_is_short():
    up = sc.vote(_candles(slope=0.002))
    dn = sc.vote(_candles(slope=-0.002))
    assert up["direction"] == "LONG" and up["agree"] >= 2
    assert dn["direction"] == "SHORT" and dn["agree"] >= 2


def test_gate_rules():
    tf = lambda d, a, c: {"direction": d, "agree": a, "confidence": c}
    ok = sc.gate({"1m": tf("LONG", 4, 90), "5m": tf("LONG", 4, 80), "15m": tf("LONG", 5, 90)},
                 min_conf=80, tf_min_conf=60, min_strategies=2, tf_agree=3)
    assert ok["ok"] and ok["direction"] == "LONG"
    bad = sc.gate({"1m": tf("LONG", 4, 90), "5m": tf("SHORT", 4, 80), "15m": tf("LONG", 5, 90)},
                  min_conf=80, tf_min_conf=60, min_strategies=2, tf_agree=3)
    assert not bad["ok"] and "2 of 3" in bad["reasons"][0]
    low = sc.gate({"1m": tf("LONG", 3, 60), "5m": tf("LONG", 3, 70), "15m": tf("LONG", 3, 70)},
                  min_conf=70, tf_min_conf=60, min_strategies=2, tf_agree=3)
    assert not low["ok"] and any("average" in r for r in low["reasons"])


def test_levels_inside_liquidation_and_rr_grows():
    tf = {"atr": 0.002, "swing_lows": [0.095], "swing_highs": [0.11]}
    weak = sc.levels("LONG", 0.1, tf, 80, 80, 40)
    strong = sc.levels("LONG", 0.1, tf, 100, 80, 40)
    assert weak["stop_loss"] < 0.1 < weak["take_profit"]
    assert 0.1 - weak["stop_loss"] <= 0.8 * 0.1 / 40 + 1e-12
    assert strong["rr"] > weak["rr"]
    s = sc.levels("SHORT", 0.1, tf, 90, 80, 40)
    assert s["take_profit"] < 0.1 < s["stop_loss"]


class _Rules:
    min_trade_volume = Decimal("1")


class _Syms:
    async def get(self, s):
        return _Rules()


class _Rest:
    async def get_kline(self, **kw):
        return _candles(slope=0.002)


class _Eng:
    def __init__(self, avail):
        self.rest, self.symbols, self.avail, self.orders = _Rest(), _Syms(), avail, []

    async def last_price(self, s):
        return Decimal(str(_candles(slope=0.002)[-1]["close"]))

    async def positions(self, s=None):
        return []

    async def account(self):
        return {"available": self.avail}

    async def open_position(self, **kw):
        self.orders.append(kw)
        return {"ok": True, "qty": "1", "take_profit": kw["take_profit"], "stop_loss": kw["stop_loss"]}

    async def find_position(self, *a, **k):
        return {"liqPrice": "0.5"}


def _legacy_single_tick(monkeypatch):
    """The original single-tick tests use an artificial monotonic staircase (>5 ATR above EMA20);
    pin the new confirmation/quality knobs so they keep testing their original behavior."""
    monkeypatch.setenv("SCANNER_CONFIRM_TICKS", "1")
    monkeypatch.setenv("SCANNER_MAX_EXT_ATR", "20")


def test_tick_enters_when_gate_passes_and_alerts(monkeypatch):
    _legacy_single_tick(monkeypatch)
    monkeypatch.setenv("SCANNER_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_TF_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_SYMBOLS", "TESTUSDT")
    msgs = []

    async def bc(t):
        msgs.append(t)

    eng = _Eng(avail=200)
    s = sc.Scanner(eng, bc)
    out = asyncio.run(s.tick())
    assert out[0]["gate"]["ok"], out[0]["gate"]
    assert eng.orders and eng.orders[0]["margin_usdt"] == 90 and eng.orders[0]["leverage"] == 40
    assert eng.orders[0]["sl_stop_type"] == "LAST_PRICE"
    assert any("ENTRY" in m for m in msgs) and any("Scanner report" in m for m in msgs)


def test_tick_small_balance_alerts_instead_of_ordering(monkeypatch):
    _legacy_single_tick(monkeypatch)
    monkeypatch.setenv("SCANNER_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_TF_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_SYMBOLS", "TESTUSDT")
    msgs = []

    async def bc(t):
        msgs.append(t)

    eng = _Eng(avail=0.00001)
    asyncio.run(sc.Scanner(eng, bc).tick())
    assert not eng.orders and any("balance is too small" in m for m in msgs)


def test_levels_clamp_uses_maintenance_margin_not_just_leverage():
    # the live failure: 25x isolated, price 0.009093, mmr 1.53% -> real liq distance 2.47% (0.008868),
    # but price/leverage alone suggested 4%, so the old 0.8x clamp put the stop at -3.2%, beyond liquidation
    tf = {"atr": 0.001, "swing_lows": [0.005], "swing_highs": [0.013]}
    lv = sc.levels("LONG", 0.009093, tf, 80, 80, 25, mmr=0.0153)
    assert lv["stop_loss"] > 0.008868
    assert lv["sl_pct"] <= 0.8 * (100 / 25 - 1.53) + 1e-9


def test_tick_margin_pct_of_available_balance(monkeypatch):
    _legacy_single_tick(monkeypatch)
    monkeypatch.setenv("SCANNER_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_TF_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_SYMBOLS", "TESTUSDT")
    monkeypatch.setenv("SCANNER_MARGIN_PCT", "25")
    eng = _Eng(avail=200)
    asyncio.run(sc.Scanner(eng, lambda t: asyncio.sleep(0)).tick())
    assert eng.orders and eng.orders[0]["margin_usdt"] == 50  # 25% of the 200 available


class _EngGuard(_Eng):
    def __init__(self, avail):
        super().__init__(avail)
        self.tpsl = []

    async def find_position(self, *a, **k):
        px = float(await self.last_price("TESTUSDT"))
        return {"positionId": "p1", "liqPrice": str(px * 0.995), "avgOpenPrice": str(px)}

    async def set_tpsl(self, **kw):
        self.tpsl.append(kw)
        return {"ok": True}


def test_post_entry_guard_pulls_stop_inside_real_liquidation(monkeypatch):
    _legacy_single_tick(monkeypatch)
    monkeypatch.setenv("SCANNER_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_TF_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_SYMBOLS", "TESTUSDT")
    msgs = []

    async def bc(t):
        msgs.append(t)

    eng = _EngGuard(avail=200)
    px = float(asyncio.run(eng.last_price("TESTUSDT")))
    asyncio.run(sc.Scanner(eng, bc).tick())
    assert eng.tpsl, msgs
    moved = eng.tpsl[0]["stop_loss"]
    assert px * 0.995 < moved < px  # between liquidation and entry
    assert abs(moved - px * 0.996) < 1e-6
    assert any("moved inside" in m for m in msgs)


def test_persistence_requires_consecutive_scans_same_direction(monkeypatch):
    monkeypatch.setenv("SCANNER_CONFIRM_TICKS", "2")
    s = sc.Scanner(_Eng(200), lambda t: asyncio.sleep(0))
    ok, why = s.persistence("TESTUSDT", {"ok": True, "direction": "LONG", "reasons": []})
    assert not ok and "1/2" in why
    ok, why = s.persistence("TESTUSDT", {"ok": True, "direction": "LONG", "reasons": []})
    assert ok and why == ""
    # direction flip resets the streak
    ok, _ = s.persistence("TESTUSDT", {"ok": True, "direction": "SHORT", "reasons": []})
    assert not ok
    ok, _ = s.persistence("TESTUSDT", {"ok": False, "direction": None, "reasons": ["no signal"]})
    assert not ok and "TESTUSDT" not in s._pending


def test_entry_quality_rejects_instant_spike_and_allows_calm_price(monkeypatch):
    monkeypatch.setenv("SCANNER_MAX_TICK_ATR", "0.5")
    monkeypatch.setenv("SCANNER_MAX_EXT_ATR", "20")
    eng = _Eng(200)
    cs = _candles(slope=0.0002)

    class _Same(_Rest):
        async def get_kline(self, **kw):
            return cs
    eng.rest = _Same()
    s = sc.Scanner(eng, lambda t: asyncio.sleep(0))
    last = cs[-1]["close"]
    res = {"timeframes": {"15m": {"direction": "LONG"}}}
    ok, why = asyncio.run(s.entry_quality("TESTUSDT", "LONG", res, last))
    assert ok, why
    # a 1-second jump of 1.5 ATR is rejected (the wick-spike case)
    atr = ind.atr([x["high"] for x in cs], [x["low"] for x in cs], [x["close"] for x in cs])[-1]
    ok, why = asyncio.run(s.entry_quality("TESTUSDT", "LONG", res, last + 1.5 * atr))
    assert not ok and "instant jump" in why, why


def test_entry_quality_rejects_wrong_way_slow_timeframe_and_dry_volume(monkeypatch):
    monkeypatch.setenv("SCANNER_MAX_EXT_ATR", "20")
    eng = _Eng(200)
    cs = _candles(slope=0.0002)

    class _Same(_Rest):
        async def get_kline(self, **kw):
            return cs
    eng.rest = _Same()
    s = sc.Scanner(eng, lambda t: asyncio.sleep(0))
    last = cs[-1]["close"]
    ok, why = asyncio.run(s.entry_quality("TESTUSDT", "LONG", {"timeframes": {"15m": {"direction": "SHORT"}}}, last))
    assert not ok and "slowest timeframe" in why, why

    class _NoVol(_Rest):
        async def get_kline(self, **kw):
            return [{**c, "baseVol": 0} for c in _candles(slope=0.0002)]
    eng.rest = _NoVol()
    ok, why = asyncio.run(s.entry_quality("TESTUSDT", "LONG", {"timeframes": {"15m": {"direction": "LONG"}}}, last))
    assert ok  # no volume data at all -> don't block (avg == 0)
    class _Thin(_Rest):
        async def get_kline(self, **kw):
            cs2 = _candles(slope=0.0002)
            for c in cs2[:-3]:
                c["baseVol"] = 100
            for c in cs2[-3:]:
                c["baseVol"] = 10
            return cs2
    eng.rest = _Thin()
    ok, why = asyncio.run(s.entry_quality("TESTUSDT", "LONG", {"timeframes": {"15m": {"direction": "LONG"}}}, last))
    assert not ok and "volume dry" in why, why


def test_loss_streak_halts_auto_entry_and_win_resets(monkeypatch):
    import time as _t
    monkeypatch.setenv("SCANNER_MAX_LOSS_STREAK", "2")
    monkeypatch.setenv("SCANNER_LOSS_HALT_SEC", "900")
    monkeypatch.setenv("SCANNER_COOLDOWN_SEC", "0")
    s = sc.Scanner(_Eng(200), lambda t: asyncio.sleep(0))
    assert not s._record_close(-0.5) and s._loss_streak == 1
    assert not s._record_close(0) and s._loss_streak == 1       # scratch: unchanged
    assert not s._record_close(None) and s._loss_streak == 1    # unknown: unchanged
    assert s._record_close(-0.5) and s._halt_until > _t.time()  # second loss trips the halt
    res = {"gate": {"ok": True, "direction": "LONG", "confidence": 90}, "timeframes": {}}
    out = asyncio.run(s.enter("TESTUSDT", res))
    assert not out["ok"] and "loss-streak halt" in out["skipped"], out
    assert not s._record_close(1.0) and s._loss_streak == 0     # a win resets the streak


def test_watch_closes_counts_loss_from_last_open_snapshot(monkeypatch):
    monkeypatch.setenv("SCANNER_MAX_LOSS_STREAK", "3")
    monkeypatch.setenv("SCANNER_LOSS_HALT_SEC", "900")

    class _Flap(_Eng):
        def __init__(self):
            super().__init__(200)
            self.open = [{"positionId": "p1", "symbol": "TESTUSDT", "unrealizedPNL": "-2", "realizedPNL": "0"}]

        async def positions(self, s=None):
            return list(self.open)
    # _Rest has no get_history_positions -> the while-open snapshot is the fallback PnL source
    eng = _Flap()
    s = sc.Scanner(eng, lambda t: asyncio.sleep(0))
    asyncio.run(s._watch_closes())          # position seen open
    eng.open = []
    asyncio.run(s._watch_closes())          # position gone -> counted as a losing close
    assert s._loss_streak == 1 and "TESTUSDT" in s._last_close
    asyncio.run(s._watch_closes())          # no double counting on later ticks
    assert s._loss_streak == 1


def test_scanner_clamps_leverage_and_reserves_fee_from_margin(monkeypatch):
    _legacy_single_tick(monkeypatch)
    monkeypatch.setenv("SCANNER_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_TF_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_SYMBOLS", "TESTUSDT")
    monkeypatch.setenv("SCANNER_LEVERAGE", "40")
    monkeypatch.setenv("SCANNER_MARGIN_PCT", "96")

    class _R:
        min_trade_volume = Decimal("1")
        min_leverage = 1
        max_leverage = 25

    class _S:
        async def get(self, s):
            return _R()

    eng = _Eng(avail=10)
    eng.symbols = _S()
    asyncio.run(sc.Scanner(eng, lambda t: asyncio.sleep(0)).tick())
    assert eng.orders, "expected order"
    assert eng.orders[0]["leverage"] == 25          # clamped from 40 before sizing
    assert eng.orders[0]["margin_usdt"] == pytest.approx(9.6, rel=1e-3)  # 96% avail, fee leaves headroom


def test_scanner_places_missing_stop_or_closes_position(monkeypatch):
    _legacy_single_tick(monkeypatch)
    monkeypatch.setenv("SCANNER_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_TF_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_SYMBOLS", "TESTUSDT")

    class _EngNoStop(_Eng):
        def __init__(self):
            super().__init__(200)
            self.stop = None
            self.closed = []
            self.tpsl_calls = []

        async def find_position(self, *a, **k):
            return {"positionId": "p1", "liqPrice": "0.1", "avgOpenPrice": "1.5"}

        async def current_stop(self, symbol, pid, long=None):
            return self.stop

        async def set_tpsl(self, **kw):
            self.tpsl_calls.append(kw)
            return {"ok": True}

        async def close_position(self, **kw):
            self.closed.append(kw)
            return {"ok": True}

    eng = _EngNoStop()
    out = asyncio.run(sc.Scanner(eng, lambda t: asyncio.sleep(0)).tick())
    assert eng.tpsl_calls and eng.tpsl_calls[0]["stop_loss"]         # missing stop was placed
    assert eng.closed and eng.closed[0]["position_id"] == "p1"     # still unverifiable -> closed, never naked
    assert "no stop-loss" in out[0]["entry"]["skipped"]
