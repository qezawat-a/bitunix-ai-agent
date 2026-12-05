"""Entry discipline: don't chase extended moves, cool down after a loss, and feed closed PnL into the risk layer."""
from decimal import Decimal

import httpx
import pytest

from bitunix_agent.config import Settings
from bitunix_agent.engine import indicators
from bitunix_agent.engine.monitor import Monitor
from bitunix_agent.engine.risk import RiskManager
from bitunix_agent.engine.trading import TradingEngine
from bitunix_agent.exchange.rest import BitunixREST
from tests.fake_exchange import FakeExchange


def series(step_last_10: float):
    """90 flat bars around 60000, then 10 bars each moving `step_last_10` (e.g. +0.015 = +1.5% per bar)."""
    closes = [60000 + (0.5 if i % 2 else -0.5) for i in range(90)]
    p = closes[-1]
    for _ in range(10):
        p *= 1 + step_last_10
        closes.append(p)
    return closes


def make(fx_closes=None, **s):
    fx = FakeExchange("HEDGE")
    fx.kline_closes = fx_closes
    rest = BitunixREST("K", "S", transport=httpx.MockTransport(fx))
    s.setdefault("risk_guard_manual", True)   # most tests below check the guard as it applies to the agent's own actions
    st = Settings(dry_run=False, db_path=":memory:", **s)
    return fx, rest, TradingEngine(rest, None, st)


def placed(fx):
    return [b for p, b in fx.posted if p.endswith("/place_order")]


# ---------------------------------------------------------------- indicator helper
def test_entry_context_sees_a_pump_as_overbought_and_extended():
    candles = [{"open": str(c), "high": str(c * 1.001), "low": str(c * 0.999), "close": str(c)} for c in series(0.015)]
    ctx = indicators.entry_context(candles, lookback=8)
    assert ctx["rsi14"] > 70
    assert ctx["ext_atr"] > 2
    assert ctx["move_pct_lookback"] > 10


def test_entry_context_needs_enough_candles():
    assert "error" in indicators.entry_context([{"open": "1", "high": "1", "low": "1", "close": "1"}] * 5)


# ---------------------------------------------------------------- engine guard: don't chase
@pytest.mark.asyncio
async def test_long_into_a_pump_is_blocked_with_a_wait_plan():
    fx, rest, eng = make(series(0.015))
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, stop_loss=59000)
    assert not r["ok"] and r["stage"] == "risk"
    assert r["adjusted_plan"]["action"] == "WAIT"
    assert any("overbought" in v for v in r["violations"])
    assert not placed(fx), "nothing may be sent to the exchange"


@pytest.mark.asyncio
async def test_short_into_a_dump_is_blocked_but_long_is_not():
    fx, rest, eng = make(series(-0.015))
    r = await eng.open_position(symbol="BTCUSDT", side="SHORT", qty=0.01, stop_loss=61000)
    assert not r["ok"] and any("oversold" in v for v in r["violations"])
    r2 = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, stop_loss=59000)
    assert r2["ok"], r2   # a long into a dump is a pullback buy, not a chase


@pytest.mark.asyncio
async def test_entry_guard_can_be_switched_off():
    fx, rest, eng = make(series(0.015), entry_guard=False)
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, stop_loss=59000)
    assert r["ok"], r


@pytest.mark.asyncio
async def test_skip_risk_is_the_explicit_override():
    fx, rest, eng = make(series(0.015))
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, stop_loss=59000, skip_risk=True)
    assert r["ok"], r


@pytest.mark.asyncio
async def test_guard_fails_closed_when_candles_cannot_be_read():
    fx, rest, eng = make()
    async def boom(**kw):
        raise RuntimeError("kline endpoint down")
    rest.get_kline = boom
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, stop_loss=59000)
    assert not r["ok"] and any("Could not read" in v for v in r["violations"])
    assert not placed(fx)


@pytest.mark.asyncio
async def test_ladder_into_a_pump_is_blocked():
    fx, rest, eng = make(series(0.015))
    r = await eng.ladder_orders(symbol="BTCUSDT", side="LONG", total_qty=0.05, price_from=59000, price_to=58000, count=5)
    assert not r["ok"] and r["stage"] == "risk"


# ---------------------------------------------------------------- risk layer: cool-down and pause
def rm(**s):
    now = [1_000_000.0]
    r = RiskManager(Settings(db_path=":memory:", **s))
    r._clock = lambda: now[0]
    return r, now


def open_kw(**kw):
    base = dict(symbol="BTCUSDT", qty=Decimal("0.01"), price=Decimal("60000"), leverage=5,
                stop_loss=Decimal("59000"), equity=Decimal("1000"), side="LONG")
    return {**base, **kw}


def test_loss_starts_a_cooldown_on_both_sides_then_expires():
    r, now = rm(loss_cooldown_min=30)
    r.record_close("BTCUSDT", Decimal("-5"))
    assert not r.check_open(**open_kw()).ok
    assert not r.check_open(**open_kw(side="SHORT", stop_loss=Decimal("61000"))).ok   # no flip right after a loss
    now[0] += 31 * 60
    assert r.check_open(**open_kw()).ok


def test_a_win_starts_the_reentry_cooldown_only():
    """A win is not a loss, so no loss cool-down or pause. But ANY close now starts the re-entry wait."""
    r, now = rm(reentry_cooldown_min=15)
    r.record_close("BTCUSDT", Decimal("12"))
    v = r.check_open(**open_kw())
    assert not v.ok and any("Re-entry" in x for x in v.violations)
    now[0] += 16 * 60
    assert r.check_open(**open_kw()).ok


def test_two_losses_in_a_row_pause_the_symbol_then_it_resumes():
    r, now = rm(loss_cooldown_min=0, max_consec_losses=2, loss_pause_min=120, reentry_cooldown_min=0)
    r.record_close("BTCUSDT", Decimal("-5"))
    assert r.check_open(**open_kw()).ok            # one loss: no pause yet
    r.record_close("BTCUSDT", Decimal("-5"))
    v = r.check_open(**open_kw())
    assert not v.ok and any("paused" in x for x in v.violations)
    now[0] += 121 * 60
    assert r.check_open(**open_kw()).ok


def test_a_win_resets_the_loss_streak():
    r, now = rm(loss_cooldown_min=0, max_consec_losses=2, reentry_cooldown_min=0)
    r.record_close("BTCUSDT", Decimal("-5"))
    r.record_close("BTCUSDT", Decimal("3"))        # reset
    r.record_close("BTCUSDT", Decimal("-5"))
    assert r.check_open(**open_kw()).ok


def test_cooldown_is_per_symbol():
    r, now = rm(loss_cooldown_min=30)
    r.record_close("BTCUSDT", Decimal("-5"))
    assert r.check_open(**open_kw(symbol="ETHUSDT")).ok


def test_daily_loss_limit_now_triggers_from_closed_positions():
    """Before this change record_realized() was never called, so RISK_DAILY_LOSS_LIMIT could not trigger."""
    r, now = rm(daily_loss_limit=50, loss_cooldown_min=0, max_consec_losses=0, reentry_cooldown_min=0)
    r.record_close("BTCUSDT", Decimal("-30"))
    assert r.check_open(**open_kw()).ok
    r.record_close("ETHUSDT", Decimal("-25"))
    v = r.check_open(**open_kw())
    assert not v.ok and any("Daily loss limit" in x for x in v.violations)


def test_status_exposes_the_new_settings():
    r, _ = rm()
    s = r.status()
    assert s["entry_guard"] is True and s["max_rsi_long"] == 70 and s["loss_cooldown_min"] == 30 and s["reentry_cooldown_min"] == 15


def test_default_leverage_is_10():
    assert Settings(db_path=":memory:").max_leverage == 10


# ---------------------------------------------------------------- monitor: closed positions feed the risk layer
@pytest.mark.asyncio
async def test_position_close_event_feeds_daily_pnl_and_cooldown():
    fx, rest, eng = make()
    mon = Monitor(eng, db=None, notify=None)
    evt = {"kind": "position", "ch": "position",
           "data": {"event": "CLOSE", "symbol": "BTCUSDT", "positionId": "p1", "realizedPNL": "-12.5"}}
    mon._on_position_close(evt)
    assert eng.risk.realized_today == Decimal("-12.5")
    assert not eng.risk.check_open(**open_kw(stop_loss=Decimal("59000"))).ok   # cooldown started


@pytest.mark.asyncio
async def test_open_events_and_bad_pnl_are_ignored():
    fx, rest, eng = make()
    mon = Monitor(eng, db=None, notify=None)
    mon._on_position_close({"kind": "position", "data": {"event": "OPEN", "symbol": "BTCUSDT", "realizedPNL": "-9"}})
    mon._on_position_close({"kind": "position", "data": {"event": "CLOSE", "symbol": "BTCUSDT", "realizedPNL": "oops"}})
    assert eng.risk.realized_today == Decimal(0)


# ---------------------------------------------------------------- the bypasses: re-open right after a close
def test_reopen_right_after_a_close_is_refused():
    r, now = rm(reentry_cooldown_min=15)
    r.mark_exit("BTCUSDT")                       # what close_position does on success
    assert not r.check_open(**open_kw()).ok
    assert not r.check_open(**open_kw(side="SHORT", stop_loss=Decimal("61000"))).ok   # no flip either
    now[0] += 16 * 60
    assert r.check_open(**open_kw()).ok


def test_flip_skips_the_cooldown_it_just_made_but_keeps_size_rules():
    """reverse_position vets cool-down + entry before it closes; the re-open must not be refused by its own close."""
    r, now = rm(reentry_cooldown_min=15, max_leverage=10)
    r.mark_exit("BTCUSDT")
    assert r.check_open(**open_kw(), flip=True).ok
    assert not r.check_open(**open_kw(leverage=50), flip=True).ok   # size/leverage still enforced


def test_reentry_cooldown_zero_turns_it_off():
    r, now = rm(reentry_cooldown_min=0)
    r.mark_exit("BTCUSDT")
    assert r.check_open(**open_kw()).ok


@pytest.mark.asyncio
async def test_close_position_marks_exit_so_an_immediate_open_is_refused(monkeypatch):
    fx, rest, eng = make(reentry_cooldown_min=15)
    pos = {"positionId": "p1", "symbol": "BTCUSDT", "qty": "0.01", "side": "LONG", "leverage": 5}
    async def positions(symbol=None, **kw):
        return [pos]
    monkeypatch.setattr(eng, "positions", positions)
    async def place_order(**kw):
        return {"orderId": "x"}
    monkeypatch.setattr(rest, "place_order", place_order)
    r = await eng.close_position(symbol="BTCUSDT", position_id="p1")
    assert r["ok"], r
    again = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, stop_loss=59000)
    assert not again["ok"] and any("Re-entry" in v for v in again["violations"])


@pytest.mark.asyncio
async def test_reverse_is_refused_before_anything_is_closed(monkeypatch):
    fx, rest, eng = make(series(0.015))          # pumped market: a flip to SHORT is not chasing, but RSI/cooldown still checked
    pos = {"positionId": "p1", "symbol": "BTCUSDT", "qty": "0.01", "side": "LONG", "leverage": 5}
    async def positions(symbol=None, **kw):
        return [pos]
    monkeypatch.setattr(eng, "positions", positions)
    eng.risk.mark_exit("BTCUSDT")                # just closed: cool-down active
    closed = []
    async def place_order(**kw):
        closed.append(kw)
        return {}
    monkeypatch.setattr(rest, "place_order", place_order)
    r = await eng.reverse_position("BTCUSDT")
    assert not r["ok"] and r["position_untouched"] is True
    assert closed == [], "nothing may be closed when the flip is refused"


def test_raw_request_cannot_open_positions():
    from bitunix_agent.agent.tools import opens_position
    assert opens_position("POST", "/api/v1/futures/trade/place_order", {"side": "BUY", "tradeSide": "OPEN"})
    assert opens_position("POST", "/api/v1/futures/trade/place_order", {"side": "BUY"})          # no tradeSide: treat as open
    assert opens_position("POST", "/api/v1/futures/trade/batch_order",
                          {"orderList": [{"tradeSide": "CLOSE"}, {"tradeSide": "OPEN"}]})
    assert not opens_position("POST", "/api/v1/futures/trade/place_order", {"side": "SELL", "tradeSide": "CLOSE"})
    assert not opens_position("POST", "/api/v1/futures/tpsl/place_order", {"tradeSide": "OPEN"})   # TP/SL allowed
    assert not opens_position("GET", "/api/v1/futures/trade/place_order", {"tradeSide": "OPEN"})
    assert not opens_position("POST", "/api/v1/futures/trade/cancel_orders", {})


# ---------------------------------------------------------------- your own actions vs the agent's own
from bitunix_agent.engine.risk import AUTONOMOUS


def test_manual_guard_is_off_by_default():
    assert Settings(db_path=":memory:").risk_guard_manual is False


@pytest.mark.asyncio
async def test_your_own_long_into_a_pump_goes_through_with_a_warning():
    fx, rest, eng = make(series(0.015), risk_guard_manual=False)
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, stop_loss=59000)
    assert r["ok"], r
    assert any("Not blocked (your manual action)" in w for w in r["risk_notes"])


@pytest.mark.asyncio
async def test_agent_long_into_a_pump_is_blocked_even_without_the_manual_guard():
    fx, rest, eng = make(series(0.015), risk_guard_manual=False)
    token = AUTONOMOUS.set(True)               # what chat() sets for a scheduled task
    try:
        r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, stop_loss=59000)
    finally:
        AUTONOMOUS.reset(token)
    assert not r["ok"] and r["stage"] == "risk"


@pytest.mark.asyncio
async def test_your_own_reverse_right_after_a_close_is_not_refused(monkeypatch):
    fx, rest, eng = make(risk_guard_manual=False)
    pos = {"positionId": "p1", "symbol": "BTCUSDT", "qty": "0.01", "side": "LONG", "leverage": 5}
    async def positions(symbol=None, **kw):
        return [pos]
    monkeypatch.setattr(eng, "positions", positions)
    calls = []
    async def place_order(**kw):
        calls.append(kw)
        return {"orderId": "x"}
    monkeypatch.setattr(rest, "place_order", place_order)
    eng.risk.mark_exit("BTCUSDT")               # you just closed it: the agent's re-entry cool-down would apply here
    r = await eng.reverse_position("BTCUSDT")
    assert r["ok"], r
    assert r["closed"]["ok"] and r["closed"]["method"] == "flash_close_position"   # full market close
    assert r["opened"]["ok"] and r["opened"]["direction"] == "SHORT"                # the flip went out
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_agent_reverse_right_after_a_close_is_refused_untouched(monkeypatch):
    fx, rest, eng = make(risk_guard_manual=False)
    pos = {"positionId": "p1", "symbol": "BTCUSDT", "qty": "0.01", "side": "LONG", "leverage": 5}
    async def positions(symbol=None, **kw):
        return [pos]
    monkeypatch.setattr(eng, "positions", positions)
    calls = []
    async def place_order(**kw):
        calls.append(kw)
        return {}
    monkeypatch.setattr(rest, "place_order", place_order)
    eng.risk.mark_exit("BTCUSDT")
    token = AUTONOMOUS.set(True)
    try:
        r = await eng.reverse_position("BTCUSDT")
    finally:
        AUTONOMOUS.reset(token)
    assert not r["ok"] and r["position_untouched"] is True and calls == []


@pytest.mark.asyncio
async def test_skip_risk_also_skips_the_cooldown_now():
    fx, rest, eng = make()
    eng.risk.mark_exit("BTCUSDT")
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, stop_loss=59000, skip_risk=True)
    assert r["ok"], r
