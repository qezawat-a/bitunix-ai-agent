"""Nothing hardcoded: every behavioural value is a setting, and changing the setting changes the behaviour."""
import math
import os

import httpx
import pytest

from bitunix_agent import tunables as T
from bitunix_agent.agent.core import Agent
from bitunix_agent.agent.tools import ToolContext, build_tools
from bitunix_agent.config import Settings
from bitunix_agent.engine import indicators
from bitunix_agent.engine.risk import RiskManager
from bitunix_agent.engine.trading import TradingEngine
from bitunix_agent.exchange.toobit import ToobitREST
from bitunix_agent.extensions.store import KNOWN, NEEDS_RESTART
from tests.fake_exchange import FakeExchange

SLOW = {"30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "1w", "1M"}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in T.TUNABLES:
        monkeypatch.delenv(k, raising=False)


def candles(n=250):
    out = []
    for i in range(n):
        c = 100 + 10 * math.sin(i / 7) + i * 0.05
        out.append({"time": i * 60_000, "open": c - 0.3, "high": c + 1, "low": c - 1, "close": c, "baseVol": 5})
    return out


class KlineRest:
    """Stub REST: records every get_kline call."""
    dry_run = True

    def __init__(self):
        self.calls = []

    async def get_kline(self, symbol, interval, limit=None, type=None, **_):
        self.calls.append({"interval": interval, "limit": limit, "type": type})
        return candles(limit or 100)


def engine(rest=None):
    return TradingEngine(rest or KlineRest(), None, Settings(db_path=":memory:"))


# ------------------------------------------------------------------ timeframes
def test_timeframe_defaults_are_short_and_never_30m_or_slower():
    assert T.intervals("ANALYSIS_INTERVALS") == ["1m", "5m", "15m"]
    assert T.interval("DEFAULT_INTERVAL") == "5m"
    for name, (default, kind, _) in T.TUNABLES.items():
        if kind in ("interval", "intervals"):
            assert not set(default.split(",")) & SLOW, name


@pytest.mark.asyncio
async def test_multi_timeframe_uses_analysis_intervals_default():
    rest = KlineRest()
    res = await engine(rest).multi_timeframe("BTCUSDT")
    assert list(res) == ["1m", "5m", "15m"]
    assert [c["interval"] for c in rest.calls] == ["1m", "5m", "15m"]


@pytest.mark.asyncio
async def test_multi_timeframe_follows_the_setting_live(monkeypatch):
    rest = KlineRest()
    eng = engine(rest)
    monkeypatch.setenv("ANALYSIS_INTERVALS", "3m, 1m")
    assert list(await eng.multi_timeframe("BTCUSDT")) == ["3m", "1m"]
    monkeypatch.setenv("ANALYSIS_INTERVALS", "5m,bogus,5m")      # unknown dropped, duplicates removed
    assert list(await eng.multi_timeframe("BTCUSDT")) == ["5m"]
    monkeypatch.setenv("ANALYSIS_INTERVALS", "nonsense")         # nothing valid -> default
    assert list(await eng.multi_timeframe("BTCUSDT")) == ["1m", "5m", "15m"]
    assert list(await eng.multi_timeframe("BTCUSDT", ["15m"])) == ["15m"]   # explicit intervals still win


@pytest.mark.asyncio
async def test_technical_analysis_default_interval_setting(monkeypatch):
    rest = KlineRest()
    eng = engine(rest)
    ta = await eng.technical_analysis("BTCUSDT")
    assert ta["interval"] == "5m" and rest.calls[-1]["interval"] == "5m"
    monkeypatch.setenv("DEFAULT_INTERVAL", "3m")
    assert (await eng.technical_analysis("BTCUSDT"))["interval"] == "3m"
    monkeypatch.setenv("DEFAULT_INTERVAL", "7m")                 # not a Toobit interval -> default
    assert (await eng.technical_analysis("BTCUSDT"))["interval"] == "5m"


@pytest.mark.asyncio
async def test_tools_have_no_hardcoded_interval(monkeypatch):
    tools = build_tools()
    rest = KlineRest()
    eng = engine(rest)

    class Svc:
        engine = eng
    ctx = ToolContext(chat_id="t", services=Svc())
    monkeypatch.setenv("DEFAULT_INTERVAL", "1m")
    await tools["technical_analysis"].fn(ctx, symbol="BTCUSDT")
    assert rest.calls[-1]["interval"] == "1m"
    monkeypatch.setenv("ANALYSIS_INTERVALS", "5m,15m")
    res = await tools["multi_timeframe_analysis"].fn(ctx, symbol="BTCUSDT")
    assert list(res) == ["5m", "15m"]
    desc = tools["multi_timeframe_analysis"].description + tools["technical_analysis"].description
    assert "ANALYSIS_INTERVALS" in desc and not any(f" {x}" in desc for x in ("1h", "4h", "1d", "30m"))


@pytest.mark.asyncio
async def test_ta_candles_and_indicator_periods(monkeypatch):
    rest = KlineRest()
    eng = engine(rest)
    ta = await eng.technical_analysis("BTCUSDT")
    assert rest.calls[-1]["limit"] == 200 and "rsi14" in ta and "ema20" in ta and "atr14" in ta
    monkeypatch.setenv("TA_CANDLES", "120")
    monkeypatch.setenv("TA_RSI_PERIOD", "7")
    monkeypatch.setenv("TA_EMA_FAST", "9")
    monkeypatch.setenv("TA_EMA_MID", "21")
    monkeypatch.setenv("TA_ATR_PERIOD", "10")
    ta = await eng.technical_analysis("BTCUSDT")
    assert rest.calls[-1]["limit"] == 120
    assert "rsi7" in ta and "rsi14" not in ta and "ema9" in ta and "ema21" in ta and "atr10" in ta
    assert ta["rsi7"] == round(indicators.rsi([c["close"] for c in candles(120)], 7)[-1], 2)
    monkeypatch.setenv("TA_MAX_CANDLES", "50")
    await eng.technical_analysis("BTCUSDT", limit=500)
    assert rest.calls[-1]["limit"] == 50
    monkeypatch.setenv("TA_MIN_CANDLES", "60")
    assert "error" in await eng.technical_analysis("BTCUSDT")


def test_prompt_shows_configured_timeframes(tmp_path, monkeypatch):
    saved = dict(os.environ)
    try:
        a = Agent(Settings(db_path=str(tmp_path / "a.db"), llm_api_key="", dry_run=True))
        assert "default interval 5m" in a._system() and "1m, 5m, 15m" in a._system()
        monkeypatch.setenv("ANALYSIS_INTERVALS", "3m,5m")
        assert "3m, 5m" in a._system()
    finally:
        os.environ.clear()
        os.environ.update(saved)


# ------------------------------------------------------------------ settings system
def test_every_tunable_is_a_listed_setting():
    for k in T.TUNABLES:
        assert k in KNOWN and "default" in KNOWN[k]
    assert T.RESTART <= NEEDS_RESTART
    cur = T.current()
    assert cur["ANALYSIS_INTERVALS"]["value"] == ["1m", "5m", "15m"] and cur["TOOBIT_LIST_LIMIT"]["value"] == 1000


@pytest.mark.asyncio
async def test_set_from_chat_applies_live(tmp_path):
    saved = dict(os.environ)
    try:
        a = Agent(Settings(db_path=str(tmp_path / "a.db"), llm_api_key="", dry_run=True))
        r = await a.chat("t", "set ANALYSIS_INTERVALS=1m,3m")
        assert "Saved ANALYSIS_INTERVALS" in r and "Restart" not in r
        assert T.intervals("ANALYSIS_INTERVALS") == ["1m", "3m"]
        listing = await a.chat("t", "settings all")
        assert "ANALYSIS_INTERVALS = 1m, 3m" in listing and "DEFAULT_INTERVAL = 5m (default)" in listing
        got = await a.tools["get_settings"].fn(None)
        row = got["settings"]["ANALYSIS_INTERVALS"]
        assert row["default"] == "1m,5m,15m" and row["effective"] == ["1m", "3m"] and row["set_in_chat"]
        await a.chat("t", "set ANALYSIS_INTERVALS=")
        assert T.intervals("ANALYSIS_INTERVALS") == ["1m", "5m", "15m"]
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_bad_values_fall_back(monkeypatch):
    monkeypatch.setenv("SCAN_TOP", "lots")
    assert T.integer("SCAN_TOP") == 15
    monkeypatch.setenv("TOOBIT_BATCH_SIZE", "0")
    assert T.pos_int("TOOBIT_BATCH_SIZE") == 10
    monkeypatch.setenv("QTY_ROUNDING", "sideways")
    assert T.text("QTY_ROUNDING") == "down"


# ------------------------------------------------------------------ transport / order settings
def toobit(**kw):
    fx = FakeExchange()
    return fx, ToobitREST("K", "S", transport=httpx.MockTransport(fx), **kw)


@pytest.mark.asyncio
async def test_batch_size_setting_splits_requests(monkeypatch):
    fx, rest = toobit()
    orders = [{"qty": "0.001", "side": "BUY", "tradeSide": "OPEN", "orderType": "LIMIT", "price": "59000"} for _ in range(5)]
    await rest.batch_order("BTCUSDT", orders)
    assert [len(p["items"]) for path, p in fx.posted if path.endswith("batch-orders")] == [5]
    fx.posted.clear()
    monkeypatch.setenv("TOOBIT_BATCH_SIZE", "2")
    await rest.batch_order("BTCUSDT", orders)
    assert [len(p["items"]) for path, p in fx.posted if path.endswith("batch-orders")] == [2, 2, 1]


@pytest.mark.asyncio
async def test_list_limit_client_id_prefix_tif_and_funding_unit(monkeypatch):
    fx, rest = toobit()
    await rest.get_pending_orders()
    assert [c for c in fx.calls if c[1].endswith("open-orders")][-1][2]["limit"] == "1000"
    monkeypatch.setenv("TOOBIT_LIST_LIMIT", "250")
    await rest.get_pending_orders()
    assert [c for c in fx.calls if c[1].endswith("open-orders")][-1][2]["limit"] == "250"

    p = await rest.order_params(symbol="BTCUSDT", qty="0.001", side="BUY", orderType="LIMIT", price="59000")
    assert p["newClientOrderId"].startswith("ai") and p["timeInForce"] == "GTC"
    monkeypatch.setenv("TOOBIT_ORDER_CLIENT_ID_PREFIX", "jr")
    monkeypatch.setenv("DEFAULT_TIME_IN_FORCE", "POST_ONLY")
    p = await rest.order_params(symbol="BTCUSDT", qty="0.001", side="BUY", orderType="LIMIT", price="59000")
    assert p["newClientOrderId"].startswith("jr") and p["timeInForce"] == "POST_ONLY"
    monkeypatch.setenv("DEFAULT_ORDER_TYPE", "LIMIT")
    p = await rest.order_params(symbol="BTCUSDT", qty="0.001", side="BUY", price="59000")
    assert p["type"] == "LIMIT"

    fr = await rest.get_funding_rate("BTCUSDT")
    assert fr["fundingRate"] == "0.0100" and fr["fundingRateUnit"] == "percent"
    monkeypatch.setenv("FUNDING_RATE_UNIT", "fraction")
    fr = await rest.get_funding_rate("BTCUSDT")
    assert fr["fundingRate"] == "0.0001" and fr["fundingRateUnit"] == "fraction"


@pytest.mark.asyncio
async def test_qty_rounding_setting(monkeypatch):
    fx, rest = toobit()
    eng = TradingEngine(rest, None, Settings(db_path=":memory:"))
    q, _ = await eng.compute_qty("BTCUSDT", price=60000, notional_usdt=100)    # 0.001666.. BTC, step 0.0001
    assert str(q) == "0.0016"
    monkeypatch.setenv("QTY_ROUNDING", "up")
    q, _ = await eng.compute_qty("BTCUSDT", price=60000, notional_usdt=100)
    assert str(q) == "0.0017"
    monkeypatch.setenv("QTY_ROUNDING", "nearest")
    assert await rest.to_contracts("BTCUSDT", "0.00168") == "17"


@pytest.mark.asyncio
async def test_retries_ttl_and_rate_limits_are_settings(monkeypatch):
    fx, rest = toobit()
    assert rest.max_retries == 3 and rest.spec_ttl == 600
    assert rest.weight.capacity == pytest.approx(3000 * 0.9) and rest.orders.capacity == pytest.approx(60 * 0.9)
    monkeypatch.setenv("TOOBIT_MAX_RETRIES", "0")
    monkeypatch.setenv("TOOBIT_SPEC_TTL_SEC", "5")
    assert rest.max_retries == 0 and rest.spec_ttl == 5
    monkeypatch.setenv("TOOBIT_WEIGHT_LIMIT", "1200")
    monkeypatch.setenv("TOOBIT_RATE_HEADROOM", "0.5")
    _, rest2 = toobit()
    assert rest2.weight.capacity == pytest.approx(600)
    _, rest3 = toobit(max_retries=7)          # an explicit value still wins
    assert rest3.max_retries == 7

    calls = {"n": 0}

    def flaky(req):
        calls["n"] += 1
        raise httpx.ConnectError("down")
    monkeypatch.setenv("TOOBIT_MAX_RETRIES", "2")
    monkeypatch.setenv("TOOBIT_RETRY_BASE_SEC", "0")
    r = ToobitREST(transport=httpx.MockTransport(flaky))
    with pytest.raises(Exception):
        await r.request("GET", "/api/v1/time", signed=False)
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_scanner_and_snapshot_settings(monkeypatch):
    fx, rest = toobit()
    eng = TradingEngine(rest, None, Settings(db_path=":memory:"))
    snap = await eng.market_snapshot("BTCUSDT")
    assert "book_imbalance_top20" in snap
    monkeypatch.setenv("SNAPSHOT_IMBALANCE_LEVELS", "5")
    snap = await eng.market_snapshot("BTCUSDT")
    assert "book_imbalance_top5" in snap
    assert [c for c in fx.calls if c[1] == "/quote/v1/depth"][-1][2]["limit"] == "50"
    monkeypatch.setenv("SCAN_MIN_QUOTE_VOL", "0")
    assert len(await eng.scan_market()) == 1
    monkeypatch.setenv("SCAN_MIN_QUOTE_VOL", "1e12")
    assert await eng.scan_market() == []


def test_risk_warning_and_breakeven_settings(monkeypatch):
    rm = RiskManager(Settings(db_path=":memory:"))
    from decimal import Decimal as D
    v = rm.check_open(symbol="BTCUSDT", qty=D("0.01"), price=D(60000), leverage=20, stop_loss=D(59000), equity=None, side="LONG")
    assert not any("High leverage" in w for w in v.warnings)
    monkeypatch.setenv("RISK_HIGH_LEVERAGE_WARN", "10")
    v = rm.check_open(symbol="BTCUSDT", qty=D("0.01"), price=D(60000), leverage=20, stop_loss=D(59000), equity=None, side="LONG")
    assert any("High leverage" in w for w in v.warnings)
