"""The websocket client must drop a socket that went silent and reconnect."""
import asyncio
import os

import pytest
import websockets

from bitunix_agent.exchange.ws import BitunixWS

for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(k, None)


@pytest.mark.asyncio
async def test_silent_socket_is_dropped_and_reconnected():
    connects = 0

    async def silent(ws):          # accepts, never answers pings, never closes
        nonlocal connects
        connects += 1
        try:
            async for _ in ws:
                pass
        except Exception:
            pass

    async with websockets.serve(silent, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        url = f"ws://127.0.0.1:{port}/"
        client = BitunixWS(public_url=url, ping_interval=0.2, stale_after=0.5)
        await client.subscribe("BTCUSDT", "ticker")
        for _ in range(60):
            if connects >= 2:
                break
            await asyncio.sleep(0.1)
        await client.close()
    assert connects >= 2


@pytest.mark.asyncio
async def test_live_socket_is_kept():
    connects = 0

    async def chatty(ws):          # answers every ping like the gateway
        nonlocal connects
        connects += 1
        async for raw in ws:
            await ws.send('{"op":"pong"}')

    async with websockets.serve(chatty, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = BitunixWS(public_url=f"ws://127.0.0.1:{port}/", ping_interval=0.2, stale_after=0.5)
        await client.subscribe("BTCUSDT", "ticker")
        await asyncio.sleep(2.0)
        await client.close()
    assert connects == 1
