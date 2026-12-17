"""Offline regression tests for the private WebSocket login acknowledgement.

The exchange answers a login with the verdict nested in "data":

    {"op": "login", "data": {"result": true}}
    {"op": "login", "data": {"result": false, "msg": "invalid params"}}

The client used to treat *any* frame whose op contained "login" as a
successful authentication, so a rejected login authenticated the socket.
These tests pin the verdict handling.
"""

import json
import logging

import pytest

from bitunix_agent.exchange.ws import BitunixWS, _Conn, login_verdict

API_KEY = "test-api-key-0123456789"
SECRET_KEY = "test-secret-key-9876543210"


def private_connection(owner):
    """A private socket bound to the owner, without opening a network connection."""
    return _Conn("wss://localhost/private", "private", owner, private=True)


async def dispatch(owner, payload, conn=None):
    conn = conn or private_connection(owner)
    await owner._dispatch(json.dumps(payload), conn)
    return conn


# --------------------------------------------------------------- accepted shapes


async def test_live_success_ack_shape_is_accepted():
    """The shape the live endpoint actually returns must authenticate."""
    owner = BitunixWS(API_KEY, SECRET_KEY)
    conn = await dispatch(owner, {"op": "login", "data": {"result": True}})
    assert conn.logged_in.is_set()
    assert conn.login_error is None


async def test_legacy_top_level_code_zero_is_accepted():
    owner = BitunixWS(API_KEY, SECRET_KEY)
    conn = await dispatch(owner, {"op": "login", "code": 0})
    assert conn.logged_in.is_set()


async def test_legacy_top_level_success_is_accepted():
    owner = BitunixWS(API_KEY, SECRET_KEY)
    conn = await dispatch(owner, {"event": "login", "success": True})
    assert conn.logged_in.is_set()


# --------------------------------------------------------------- rejected shapes


async def test_live_failure_ack_shape_is_rejected_with_the_exchange_message():
    owner = BitunixWS(API_KEY, SECRET_KEY)
    conn = await dispatch(owner, {"op": "login", "data": {"result": False, "msg": "invalid params"}})
    assert not conn.logged_in.is_set()
    assert "invalid params" in conn.login_error


async def test_live_failure_message_never_leaks_credentials():
    owner = BitunixWS(API_KEY, SECRET_KEY)
    conn = await dispatch(owner, {"op": "login", "data": {"result": False,
                                                         "msg": f"token {API_KEY} rejected for {SECRET_KEY}"}})
    assert not conn.logged_in.is_set()
    assert API_KEY not in conn.login_error
    assert SECRET_KEY not in conn.login_error
    assert "***" in conn.login_error


async def test_unknown_login_shape_fails_closed():
    """A login frame without a verdict must not authenticate the socket."""
    owner = BitunixWS(API_KEY, SECRET_KEY)
    conn = await dispatch(owner, {"op": "login"})
    assert not conn.logged_in.is_set()
    assert "unrecognized" in conn.login_error


async def test_result_false_wins_over_code_zero():
    """A rejected verdict must not be overridden by a zero code."""
    owner = BitunixWS(API_KEY, SECRET_KEY)
    conn = await dispatch(owner, {"op": "login", "code": 0, "data": {"result": False}})
    assert not conn.logged_in.is_set()


@pytest.mark.parametrize("payload", [
    {"op": "subscribe", "code": 0},
    {"op": "ping", "code": 0},
    {"op": "unsubscribe", "code": 0},
])
async def test_unrelated_messages_do_not_authenticate(payload):
    """An operation acknowledgement with code=0 is not a login verdict."""
    owner = BitunixWS(API_KEY, SECRET_KEY)
    conn = await dispatch(owner, payload)
    assert not conn.logged_in.is_set()


async def test_bare_code_zero_acknowledgement_is_accepted():
    """Older servers acknowledge the login with a payload that has no op at all."""
    owner = BitunixWS(API_KEY, SECRET_KEY)
    conn = await dispatch(owner, {"code": 0})
    assert conn.logged_in.is_set()


# --------------------------------------------------------------- error mapping


@pytest.mark.parametrize("code,expected", [
    (10003, "api-key is empty"),
    (10004, "IP whitelist"),
    (10005, "rate limit"),
    (10006, "too frequent"),
    (10007, "signature error"),
    (10008, "parameter"),
    (10010, "nonce"),
    (10011, "timestamp"),
])
async def test_rejection_codes_map_to_documented_causes(code, expected):
    owner = BitunixWS(API_KEY, SECRET_KEY)
    conn = await dispatch(owner, {"op": "login", "data": {"result": False, "code": code}})
    assert not conn.logged_in.is_set()
    assert str(code) in conn.login_error
    assert expected.lower() in conn.login_error.lower()


# --------------------------------------------------------------- helper contract


def test_login_verdict_reports_whether_a_verdict_was_present():
    accepted, reason, answered = login_verdict({"op": "login"}, API_KEY, SECRET_KEY)
    assert not accepted and not answered
    accepted, reason, answered = login_verdict({"op": "login", "data": {"result": False}}, API_KEY, SECRET_KEY)
    assert not accepted and answered and reason


def test_login_verdict_never_returns_the_secret():
    accepted, reason, _ = login_verdict({"op": "login", "data": {"result": False, "msg": SECRET_KEY}}, API_KEY, SECRET_KEY)
    assert not accepted
    assert SECRET_KEY not in reason


async def test_login_rejection_is_logged_without_the_secret(caplog):
    """The rejection path must not write the API key or secret into the log."""
    owner = BitunixWS(API_KEY, SECRET_KEY)
    with caplog.at_level(logging.WARNING, logger="bitunix.ws"):
        await dispatch(owner, {"op": "login", "data": {"result": False, "msg": f"token {API_KEY} bad"}})
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "rejected" in logged
    assert API_KEY not in logged
    assert SECRET_KEY not in logged
