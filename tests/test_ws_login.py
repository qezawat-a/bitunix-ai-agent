"""Offline lifecycle tests: the socket, not the test, delivers the login ack."""

import asyncio
import json
import logging

import pytest

from bitunix_agent.config import Settings
from bitunix_agent.exchange import ws as ws_module
from bitunix_agent.exchange.ws import BitunixWS, _Conn


class FakeSocket:
    def __init__(self, ack=None, delay=0.0):
        self.ack = ack
        self.delay = delay
        self.queue = asyncio.Queue()
        self.sent = []
        self.subscribed = asyncio.Event()
        self.deliveries = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.close()
        for task in self.deliveries:
            task.cancel()
        await asyncio.gather(*self.deliveries, return_exceptions=True)

    async def close(self):
        await self.queue.put(None)

    async def send(self, raw):
        message = json.loads(raw)
        self.sent.append(message)
        if message["op"] == "login" and self.ack is not None:

            async def deliver():
                await asyncio.sleep(self.delay)
                await self.queue.put(json.dumps(self.ack))

            self.deliveries.append(asyncio.create_task(deliver()))
        if message["op"] == "subscribe":
            self.subscribed.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        raw = await self.queue.get()
        if raw is None:
            raise StopAsyncIteration
        return raw


def private_connection(owner):
    conn = _Conn("wss://localhost/private", "private", owner, private=True)
    owner._private = conn
    conn.subs[("", "balance")] = {"ch": "balance"}
    return conn


@pytest.mark.asyncio
async def test_receive_loop_runs_before_login_ack(monkeypatch):
    owner = BitunixWS("test-key", "test-secret")
    owner.login_timeout = 0.4
    conn = private_connection(owner)
    socket = FakeSocket({"op": "login", "code": 0}, delay=0.02)
    monkeypatch.setattr(ws_module.websockets, "connect", lambda *a, **kw: socket)
    conn.start()
    try:
        await asyncio.wait_for(socket.subscribed.wait(), 1.0)
        assert conn.logged_in.is_set()
        assert [m["op"] for m in socket.sent][:2] == ["login", "subscribe"]
    finally:
        await owner.close()
    assert not conn.connected.is_set()
    assert not conn.logged_in.is_set()
    assert conn.ws is None
    assert conn._task is None
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("ws-private")]


@pytest.mark.asyncio
async def test_missing_ack_has_counters_and_never_subscribes(monkeypatch):
    owner = BitunixWS("test-key", "test-secret", login_timeout=0.03)
    conn = private_connection(owner)
    socket = FakeSocket()
    monkeypatch.setattr(ws_module.websockets, "connect", lambda *a, **kw: socket)
    conn.start()
    try:
        for _ in range(100):
            if conn.login_failures:
                break
            await asyncio.sleep(0.005)
        assert conn.login_failures == 1
        assert not socket.subscribed.is_set()
        status = owner.status()["private"]
        assert status["login_failures_total"] == 1
        assert status["consecutive_login_failures"] == 1
        assert status["last_login_error"] == "login acknowledgement timed out"
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_auth_failure_backoff_grows_and_does_not_log_payload(monkeypatch, caplog):
    owner = BitunixWS("test-key", "test-secret", login_timeout=0.1)
    conn = private_connection(owner)
    delays = []
    original_sleep = asyncio.sleep

    async def sleep(delay):
        if delay >= 0.8 and delay < owner.ping_interval:
            delays.append(delay)
            if len(delays) == 5:
                conn._stop = True
            await original_sleep(0)
        else:
            await original_sleep(delay)

    socket = FakeSocket({"op": "login", "code": 401, "msg": "test-secret"})
    monkeypatch.setattr(ws_module.websockets, "connect", lambda *a, **kw: socket)
    monkeypatch.setattr(ws_module.random, "uniform", lambda *a: 1.0)
    monkeypatch.setattr(ws_module.asyncio, "sleep", sleep)
    caplog.set_level(logging.WARNING, logger="bitunix.ws")
    # Use a low ping interval outside the backoff values to distinguish ping sleeps.
    owner.ping_interval = 60.0
    try:
        await asyncio.wait_for(conn._run(), 2.0)
        assert delays == [1.0, 2.0, 4.0, 8.0, 16.0]
        assert conn.login_failures == 5
        assert conn.consecutive_login_failures == 5
        assert "test-secret" not in caplog.text
        assert any(r.levelno == logging.ERROR and "consecutive=5" in r.message for r in caplog.records)
        assert not socket.subscribed.is_set()
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_login_success_resets_streak_but_preserves_total():
    owner = BitunixWS("test-key", "test-secret", login_timeout=0.5)
    conn = private_connection(owner)
    conn.login_failures = 3
    conn.consecutive_login_failures = 3
    socket = FakeSocket({"op": "login", "code": "0"})
    async with socket:
        conn.ws = socket
        receiver = asyncio.create_task(conn._receive(socket))
        try:
            await conn._login()
            assert conn.login_failures == 3
            assert conn.consecutive_login_failures == 0
            assert conn.last_login_error is None
        finally:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)


@pytest.mark.asyncio
async def test_disconnect_before_ack_does_not_wait_for_timeout():
    owner = BitunixWS("test-key", "test-secret", login_timeout=10.0)
    conn = private_connection(owner)
    socket = FakeSocket()
    async with socket:
        conn.ws = socket
        receiver = asyncio.create_task(conn._receive(socket))
        login = asyncio.create_task(conn._login())
        try:
            await asyncio.sleep(0)
            await socket.close()
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(login, 0.5)
            assert conn.last_login_error == "connection closed before login response"
        finally:
            receiver.cancel()
            login.cancel()
            await asyncio.gather(receiver, login, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ack", [[], {"op": "not-login", "code": 0}, {"op": "login"}, {"ch": "balance", "data": {"coin": "USDT"}}]
)
async def test_unrelated_messages_do_not_authenticate(ack):
    owner = BitunixWS()
    conn = private_connection(owner)
    await owner._dispatch(json.dumps(ack), conn)
    assert not conn.logged_in.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [{"code": 0}, {"event": "login", "success": True}, {"op": "login", "code": "0"}])
async def test_supported_login_ack_shapes(ack):
    owner = BitunixWS()
    conn = private_connection(owner)
    await owner._dispatch(json.dumps(ack), conn)
    assert conn.logged_in.is_set()
    assert conn.login_result.is_set()


# Payloads below were captured verbatim from wss://fapi.bitunix.com/private/.
LIVE_CONNECT = {"op": "connect", "data": {"result": True}}
LIVE_LOGIN_OK = {"op": "login", "data": {"result": True}}
LIVE_LOGIN_BAD = {
    "op": "login",
    "data": {
        "msg": "invalid params\uff0cAuthorize: Token invalid",
        "nonce": "M5KfbQoaZFWfZvV9VETSenG7mKOTRbBn",
        "result": False,
    },
}


async def test_live_success_ack_shape_is_accepted():
    # The live endpoint nests the verdict in "data.result" and sends no "code".
    # Reading only a top-level code made a successful login look rejected.
    owner = BitunixWS()
    conn = private_connection(owner)
    await owner._dispatch(json.dumps(LIVE_CONNECT), conn)
    assert not conn.logged_in.is_set()  # connect is not a login verdict
    await owner._dispatch(json.dumps(LIVE_LOGIN_OK), conn)
    assert conn.logged_in.is_set()
    assert conn.login_error is None
    assert conn.login_result.is_set()


async def test_live_failure_ack_shape_is_rejected_with_the_exchange_message():
    owner = BitunixWS()
    conn = private_connection(owner)
    await owner._dispatch(json.dumps(LIVE_LOGIN_BAD), conn)
    assert not conn.logged_in.is_set()
    assert conn.login_result.is_set()
    assert "invalid params" in conn.login_error
    assert "Token invalid" in conn.login_error


async def test_live_failure_message_never_leaks_credentials():
    owner = BitunixWS("public-api-key", "super-secret-key")
    conn = private_connection(owner)
    payload = {"op": "login", "data": {"result": False, "msg": "bad sign super-secret-key"}}
    await owner._dispatch(json.dumps(payload), conn)
    assert "super-secret-key" not in conn.login_error
    assert "***" in conn.login_error


async def test_unknown_login_shape_fails_closed():
    owner = BitunixWS()
    conn = private_connection(owner)
    await owner._dispatch(json.dumps({"op": "login"}), conn)
    assert not conn.logged_in.is_set()
    assert "unrecognized" in conn.login_error


@pytest.mark.parametrize(
    "code,message",
    [
        (10004, "IP whitelist"),
        ("10004", "IP whitelist"),
        (10007, "signature error"),
        ("10007", "signature error"),
        (401, "code=401"),
        (None, "login acknowledgement rejected"),
    ],
)
async def test_rejection_codes_map_to_documented_causes(code, message):
    owner = BitunixWS()
    conn = private_connection(owner)
    await owner._dispatch(json.dumps({"op": "login", "code": code}), conn)
    assert not conn.logged_in.is_set()
    assert conn.login_result.is_set()
    assert message in conn.login_error


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_client_rejects_invalid_timeout(value):
    with pytest.raises(ValueError, match="positive and finite"):
        BitunixWS(login_timeout=value)


@pytest.mark.parametrize("value", ["0", "-3", "never", "off", "inf", "NaN"])
def test_settings_reject_invalid_timeout(monkeypatch, value):
    monkeypatch.setenv("WS_LOGIN_TIMEOUT_S", value)
    with pytest.warns(UserWarning):
        assert Settings().ws_login_timeout_s == 10.0


def test_settings_accept_custom_timeout(monkeypatch):
    monkeypatch.setenv("WS_LOGIN_TIMEOUT_S", "7.5")
    assert Settings().ws_login_timeout_s == 7.5
