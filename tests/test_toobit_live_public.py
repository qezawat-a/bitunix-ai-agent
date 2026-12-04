"""Hits the real public Toobit API (no keys, nothing signed, no orders). Run: pytest -m live
Skips (does not fail) when api.toobit.com is unreachable from this machine."""
import httpx
import pytest

from bitunix_agent.config import Settings
from bitunix_agent.engine.trading import TradingEngine
from bitunix_agent.exchange.toobit import ToobitREST

pytestmark = pytest.mark.live


async def _rest():
    c = ToobitREST(dry_run=True)
    try:
        await c.sync_clock()
    except (httpx.HTTPError, OSError) as e:
        await c.close()
        pytest.skip(f"api.toobit.com unreachable: {e!r}")
    return c


async def test_toobit_public_endpoints_live():
    c = await _rest()
    try:
        pairs = await c.get_trading_pairs(symbols="BTCUSDT")
        assert pairs[0]["symbol"] == "BTCUSDT" and pairs[0]["toobitSymbol"] == "BTC-SWAP-USDT"
        assert (await c.get_tickers(symbols="BTCUSDT"))[0]["lastPrice"]
        k = await c.get_kline(symbol="BTCUSDT", interval="15m", limit=5)
        assert len(k) == 5 and k[0]["time"] < k[-1]["time"]
        km = await c.get_kline(symbol="BTCUSDT", interval="5m", limit=5, type="MARK_PRICE")
        assert km and km[0]["time"] < km[-1]["time"]
        d = await c.get_depth(symbol="BTCUSDT", limit=5)
        assert d["bids"] and d["asks"]
        fr = await c.get_funding_rate(symbol="BTCUSDT")
        assert fr["markPrice"] and fr["fundingRate"] is not None
        assert await c.get_funding_rate_batch()
        assert await c.get_position_tiers(symbol="BTCUSDT")
    finally:
        await c.close()


async def test_toobit_engine_analysis_live():
    c = await _rest()
    try:
        eng = TradingEngine(c, None, Settings(db_path=":memory:"))
        snap = await eng.market_snapshot("btc")
        assert snap["rules"]["basePrecision"] >= 0 and snap["best_bid"]
        ta = await eng.technical_analysis("ETHUSDT", "15m")
        assert ta["rsi14"] is not None
        assert len(await eng.scan_market(top=5)) == 5
    finally:
        await c.close()
