"""Closing positions: the close-all fallback and stale position ids."""
import pytest

from bitunix_agent.config import Settings
from bitunix_agent.engine.trading import TradingEngine


class FakeRest:
    """close_all_position rejects like the live API did; flash close actually removes the position."""

    def __init__(self, positions):
        self._positions = [dict(p) for p in positions]
        self.closed = []

    async def close_all_position(self, **kw):
        raise RuntimeError("Parameter error")

    async def get_pending_positions(self, **kw):
        return [dict(p) for p in self._positions]

    async def flash_close_position(self, positionId):
        self._positions = [p for p in self._positions if p["positionId"] != positionId]
        self.closed.append(positionId)
        return {"positionId": positionId}


POS = {"positionId": "p1", "symbol": "BTCUSDT", "qty": "0.01", "side": "BUY", "entryValue": "600",
       "margin": "60", "leverage": 10, "unrealizedPNL": "1"}


def engine(positions):
    return TradingEngine(FakeRest(positions), None, Settings(db_path=":memory:"))


@pytest.mark.asyncio
async def test_close_all_falls_back_to_flash_close_when_exchange_rejects():
    eng = engine([POS])
    out = await eng.close_all()
    assert out["ok"] is True
    assert eng.rest.closed == ["p1"]
    assert "Parameter error" in str(out["exchange"])


@pytest.mark.asyncio
async def test_close_position_uses_the_side_when_the_id_is_stale():
    eng = engine([POS])
    out = await eng.close_position(symbol="BTCUSDT", side="LONG", position_id="stale", percent=100)
    assert out["ok"] is True and eng.rest.closed == ["p1"]


@pytest.mark.asyncio
async def test_close_position_lists_open_positions_when_nothing_matches():
    eng = engine([POS])
    out = await eng.close_position(symbol="BTCUSDT", side="SHORT", position_id="nope")
    assert out["ok"] is False
    assert out["open_positions"] == [{"positionId": "p1", "side": "LONG", "qty": "0.01"}]
    assert eng.rest.closed == []
