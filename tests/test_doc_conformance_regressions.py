"""Regression tests for the doc-conformance fixes (official Bitunix futures docs).

Every rule locked in here comes from the captured official pages in docs_snapshot/official_txt:
  trade__place_order.txt      "effect | ... | Required if the orderType is limit"
  trade__batch_order.txt      ">effect | ... | Required if the orderType is limit"
  tp_sl__place_tp_sl_order.txt   tpOrderPrice / slOrderPrice are optional (no condition)
  tp_sl__modify_tp_sl_order.txt  tpOrderPrice / slOrderPrice are optional (no condition)
  <every endpoint>.txt        "Rate Limit: N req/sec/uid|ip"
"""
import asyncio
import json
import time

import httpx
import pytest
import websockets

from bitunix_agent.exchange.errors import ValidationError
from bitunix_agent.exchange.rate_limit import RateLimiter, TokenBucket
from bitunix_agent.exchange.rest import BitunixREST
from bitunix_agent.exchange.spec_generated import SPEC
from bitunix_agent.exchange.validation import validate
from bitunix_agent.exchange.ws import BitunixWS

# ---------------------------------------------------------------- order rules


def test_limit_order_requires_effect():
    # official place_order table: "effect ... Required if the orderType is limit"
    base = {"symbol": "BTCUSDT", "qty": "1", "side": "BUY", "orderType": "LIMIT", "price": "60000", "tradeSide": "OPEN"}
    with pytest.raises(ValidationError, match="effect is required when orderType=LIMIT"):
        validate("place_order", base, position_mode="HEDGE")
    out = validate("place_order", {**base, "effect": "GTC"}, position_mode="HEDGE")
    assert out["effect"] == "GTC"
    # a MARKET order does not need an effect
    validate("place_order", {**base, "orderType": "MARKET"}, position_mode="HEDGE")


def test_batch_order_limit_item_requires_effect():
    # official batch_order table: ">effect ... Required if the orderType is limit"
    item = {"qty": "1", "side": "BUY", "orderType": "LIMIT", "price": "60000", "tradeSide": "OPEN"}
    with pytest.raises(ValidationError, match=r"orderList\[0\]\.effect is required"):
        validate("batch_order", {"symbol": "BTCUSDT", "orderList": [item]})
    validate("batch_order", {"symbol": "BTCUSDT", "orderList": [{**item, "effect": "GTC"}]})
    validate("batch_order", {"symbol": "BTCUSDT", "orderList": [{**item, "orderType": "MARKET"}]})


def test_tpsl_trigger_order_price_stays_optional():
    # The official TP/SL tables mark tpOrderPrice / slOrderPrice "false" and add no condition
    # (unlike the trade tables) - the client must not reject a documented request.
    validate("place_tpsl_order", {"symbol": "BTCUSDT", "positionId": "1", "tpPrice": "61000", "tpQty": "1",
                                  "tpOrderType": "LIMIT"})
    validate("modify_tpsl_order", {"orderId": "1", "slPrice": "59000", "slQty": "1", "slOrderType": "LIMIT"})
    # the trade tables do state the condition, so it stays enforced there
    with pytest.raises(ValidationError, match="tpOrderPrice is required when tpOrderType=LIMIT"):
        validate("place_order", {"symbol": "BTCUSDT", "qty": "1", "side": "BUY", "orderType": "MARKET",
                                 "tradeSide": "OPEN", "tpOrderType": "LIMIT"}, position_mode="HEDGE")


# -------------------------------------------------------------- rate limiting


@pytest.mark.asyncio
async def test_token_bucket_never_bursts_the_documented_rate():
    """A documented "N req/sec" endpoint may not emit more than N requests in one second."""
    bucket = TokenBucket(10, safety=1.0)
    t0 = time.monotonic()
    times = []
    for _ in range(12):
        await bucket.acquire()
        times.append(time.monotonic() - t0)
    assert sum(1 for t in times if t < 1.0) <= 10, "more than the documented 10 req/sec left the bucket"
    assert times[1] >= 0.09, "requests must be paced, not bursted"
    assert times[-1] >= 1.0


def test_rate_limiter_maps_documented_paths_to_their_own_bucket():
    limiter = RateLimiter(SPEC)
    for key, ep in SPEC.items():
        if ep.get("rate_limit"):
            assert limiter.by_path[ep["path"]] is limiter.buckets[key]


@pytest.mark.asyncio
async def test_raw_request_uses_the_documented_endpoint_rate():
    """A raw_request to a documented path must be paced by that endpoint's documented req/sec."""
    rec = lambda req: httpx.Response(200, json={"code": 0, "data": {}, "msg": "Success"})
    c = BitunixREST("KEY", "SECRET", transport=httpx.MockTransport(rec))
    seen = []

    async def spy(key, path=None):
        seen.append((key, path))

    c.limiter.acquire = spy
    await c.request("POST", "/api/v1/futures/trade/close_all_position", body={})
    await c.request("POST", "/api/v1/futures/trade/place_order", body={})

    def bucket_for(key, path):
        return c.limiter.buckets.get(key) or c.limiter.by_path.get(path or "") or c.limiter.default

    assert bucket_for(*seen[0]) is c.limiter.buckets["close_all_position"]
    assert bucket_for(*seen[1]) is c.limiter.buckets["place_order"]
    await c.close()


# ----------------------------------------------------------- websocket login


class _LoginServer:
    """A tiny local WS server that answers the official login request."""

    def __init__(self, ack_code=0, ack_delay=0.0):
        self.ack_code = ack_code
        self.ack_delay = ack_delay
        self.messages = []          # (op, received_at)
        self.ack_sent_at = None
        self.subscribe_at = None
        self.subscribe_before_ack = False

    async def handler(self, ws):
        while True:
            try:
                raw = await ws.recv()
            except websockets.exceptions.ConnectionClosed:
                return
            msg = json.loads(raw)
            now = time.monotonic()
            self.messages.append((msg.get("op"), now))
            if msg.get("op") == "login":
                if self.ack_delay:
                    await asyncio.sleep(self.ack_delay)
                self.ack_sent_at = time.monotonic()
                await ws.send(json.dumps({"event": "login", "code": self.ack_code, "msg": "success" if not self.ack_code else "bad sign"}))
            elif msg.get("op") == "subscribe":
                self.subscribe_at = now
                if self.ack_sent_at is None or now < self.ack_sent_at:
                    self.subscribe_before_ack = True

    async def __aenter__(self):
        self.server = await websockets.serve(self.handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


@pytest.mark.asyncio
async def test_private_subscribe_waits_for_the_login_ack():
    """The official guide: send login, wait for {"op":"login", ...}, then subscribe."""
    async with _LoginServer(ack_code=0, ack_delay=0.6) as srv:
        ws = BitunixWS("KEY", "SECRET", private_url=f"ws://127.0.0.1:{srv.port}/private/")
        await ws.start_private(channels=("balance",))
        for _ in range(60):
            if any(op == "subscribe" for op, _ in srv.messages):
                break
            await asyncio.sleep(0.1)
        assert srv.messages and srv.messages[0][0] == "login", "the login must be the first message"
        assert any(op == "subscribe" for op, _ in srv.messages), "no subscribe was sent"
        assert not srv.subscribe_before_ack, "subscribe was sent before the login acknowledgement"
        # the client must react to the acknowledgement, not to a blind timeout
        assert srv.subscribe_at - srv.ack_sent_at < 1.0, "the subscribe did not follow the login acknowledgement"
        assert ws.status()["private"]["logged_in"] is True
        await ws.close()


@pytest.mark.asyncio
async def test_rejected_login_does_not_subscribe():
    async with _LoginServer(ack_code=10007) as srv:
        ws = BitunixWS("KEY", "SECRET", private_url=f"ws://127.0.0.1:{srv.port}/private/")
        await ws.start_private(channels=("balance",))
        await asyncio.sleep(2.6)
        assert srv.messages, "no login was sent"
        assert all(op == "login" for op, _ in srv.messages), "a subscribe was sent after a rejected login"
        assert ws.status()["private"]["login_ok"] is False
        await ws.close()
