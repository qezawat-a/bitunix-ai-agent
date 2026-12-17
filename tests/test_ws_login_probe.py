"""Offline tests for the WebSocket login probe: combination matrix and ack parsing."""

import importlib.util
import pathlib
import sys

import pytest

PROBE = pathlib.Path(__file__).resolve().parents[1] / "tools/ws_login_probe.py"


def load_probe():
    spec = importlib.util.spec_from_file_location("ws_login_probe", PROBE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["ws_login_probe"] = module
    spec.loader.exec_module(module)
    return module


probe = load_probe()


def test_matrix_covers_every_documented_combination():
    pairs = probe.combinations()
    assert ("params", "seconds") in pairs
    assert ("simple", "seconds") in pairs
    assert ("params", "milliseconds") in pairs
    assert ("simple", "milliseconds") in pairs
    assert len(pairs) == len(set(pairs))
    # The form the client ships with is probed first, so the tool confirms the
    # current behaviour before trying the alternatives.
    assert pairs[0] == ("simple", "seconds")


@pytest.mark.parametrize(
    "message,code,authenticated",
    [
        # The live endpoint nests the verdict in "data".
        ({"op": "login", "data": {"result": True}}, None, True),
        ({"op": "login", "data": {"result": False, "msg": "invalid params"}}, None, False),
        # Legacy shapes.
        ({"op": "login", "code": 0}, 0, True),
        ({"op": "login", "code": "0"}, 0, True),
        ({"event": "login", "success": True}, None, True),
        ({"op": "login", "code": 10007}, 10007, False),
        ({"op": "login", "code": "10004"}, 10004, False),
        ({"op": "login", "code": 0, "success": False}, 0, False),
        # Not a login verdict at all.
        ({"ch": "balance", "data": {}}, None, False),
    ],
)
def test_classify_reads_the_exchange_verdict(message, code, authenticated):
    got_code, got_auth, reason = probe.classify(message)
    assert got_code == code
    assert got_auth is authenticated
    if not authenticated and "invalid params" in str(message):
        assert "invalid params" in reason


def test_probe_requires_credentials(monkeypatch, capsys):
    monkeypatch.delenv("BITUNIX_API_KEY", raising=False)
    monkeypatch.delenv("BITUNIX_SECRET_KEY", raising=False)
    assert probe.main([]) == 2
    assert "BITUNIX_API_KEY" in capsys.readouterr().err


def test_probe_output_never_contains_the_secret(monkeypatch, capsys):
    monkeypatch.setenv("BITUNIX_API_KEY", "public-key")
    monkeypatch.setenv("BITUNIX_SECRET_KEY", "super-secret-value")
    monkeypatch.setattr(probe.asyncio, "run", lambda coro: (coro.close(), [])[1])
    probe.main([])
    out = capsys.readouterr().out
    assert "super-secret-value" not in out
    assert "public-key" not in out
