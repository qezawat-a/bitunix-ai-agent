"""Regression tests for the pre-launch audit: bounded calculator, confirmation gate on
code-execution tools, fail-closed allow-lists, TLS verification, position mode."""

import asyncio
import time

import pytest

from bitunix_agent.agent.core import Agent
from bitunix_agent.agent.tools import ToolContext, safe_eval
from bitunix_agent.config import Settings


# --------------------------------------------------------------------------- B3: calculator
def test_safe_eval_rejects_pathological_expressions_quickly():
    for expr in ("9**9**9", "2**100000000", "1e308**10", "10**1024"):
        t0 = time.time()
        with pytest.raises(ValueError):
            safe_eval(expr)
        assert time.time() - t0 < 0.5, expr


def test_safe_eval_still_does_normal_math():
    assert safe_eval("2+2") == 4
    assert safe_eval("2**10") == 1024
    assert safe_eval("sqrt(16) + min(3, 1)") == 5


@pytest.mark.asyncio
async def test_calculator_tool_returns_error_not_hang():
    a = Agent(Settings(db_path=":memory:", llm_api_key="", dry_run=True))
    ctx = ToolContext(chat_id="t", services=a.services)
    t0 = time.time()
    r = await a.executor.execute("calculator", {"expression": "9**9**9"}, ctx)
    assert time.time() - t0 < 3
    assert r.get("error") or r.get("detail")
    ok = await a.executor.execute("calculator", {"expression": "6*7"}, ctx)
    assert ok == {"result": 42}
    await a.stop()


# --------------------------------------------------------------------------- S3: gate on code tools
@pytest.mark.asyncio
async def test_code_execution_tools_need_confirmation_when_live():
    a = Agent(Settings(db_path=":memory:", llm_api_key="", dry_run=False, confirm_trades="always"))
    ctx = ToolContext(chat_id="t", services=a.services)
    for name, args in (
        ("run_shell", {"command": "echo hi"}),
        ("run_python", {"code": "print(1)"}),
        ("create_tool", {"name": "x", "description": "x", "code": "def run(): return 1"}),
        ("add_mcp_server", {"name": "s", "url": "http://127.0.0.1:1/mcp"}),
    ):
        r = await a.executor.execute(name, args, ctx)
        assert r.get("status") == "PENDING_CONFIRMATION", (name, r)
    await a.stop()


@pytest.mark.asyncio
async def test_raw_request_always_needs_confirmation_in_above_mode():
    a = Agent(
        Settings(
            db_path=":memory:", llm_api_key="", dry_run=False, confirm_trades="above", confirm_above_notional=1_000_000
        )
    )
    ctx = ToolContext(chat_id="t", services=a.services)
    r = await a.executor.execute(
        "raw_request",
        {"method": "POST", "path": "/api/v1/futures/trade/place_order", "params": {"notional_usdt": 1}},
        ctx,
    )
    assert r.get("status") == "PENDING_CONFIRMATION"
    await a.stop()


@pytest.mark.asyncio
async def test_set_setting_stays_available_for_dry_run_toggle():
    a = Agent(Settings(db_path=":memory:", llm_api_key="", dry_run=True, confirm_trades="always"))
    ctx = ToolContext(chat_id="t", services=a.services)
    r = await a.executor.execute("set_setting", {"name": "dry_run", "value": "false"}, ctx)
    assert r.get("ok") is True
    await a.stop()


# --------------------------------------------------------------------------- S1: fail-closed allow-lists
def test_telegram_ok_is_fail_closed_without_allowlist():
    from types import SimpleNamespace
    from bitunix_agent.interfaces.telegram_bot import TelegramInterface

    class FakeAgent:
        settings = Settings(telegram_allowed_users=[])
        store = SimpleNamespace(set=lambda *a: None)
        db = SimpleNamespace(register_chat=lambda *a: None)

        def reload_settings(self, *a):
            return None

    calls = []
    tg = TelegramInterface.__new__(TelegramInterface)
    tg.agent = FakeAgent()
    tg.agent.store = SimpleNamespace(set=lambda *a: calls.append(a))
    tg.allowed = set()
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_chat=SimpleNamespace(id=42))
    assert tg.ok(upd) is False
    assert calls == [], "the first stranger must not be saved as owner"


def test_slack_handle_is_fail_closed_without_allowlist():
    from types import SimpleNamespace
    from bitunix_agent.interfaces.slack_bot import SlackInterface

    class FakeAgent:
        settings = Settings(slack_allowed_users=[])
        store = SimpleNamespace(set=lambda *a: None)

        def reload_settings(self, *a):
            return None

    sl = SlackInterface.__new__(SlackInterface)
    sl.agent = FakeAgent()
    sl.allowed = set()
    said = []

    async def say(*a, **kw):
        said.append(a[0] if a else kw.get("text", ""))

    asyncio.run(sl._handle({"user": "U1", "channel": "C1", "text": "hello"}, say))
    assert said and "Not authorized" in said[0]


# --------------------------------------------------------------------------- S4: TLS verification
@pytest.mark.parametrize("query", ("", "?sslmode=require", "?sslmode=prefer", "?sslmode=allow", "?sslmode=verify-full"))
def test_pg_params_verifies_certificates_for_managed_hosts(query, monkeypatch):
    import socket
    from bitunix_agent.storage import backend

    def no_preflight(*args, **kwargs):
        raise AssertionError("TLS setup must not open a separate network connection")

    monkeypatch.setattr(socket, "create_connection", no_preflight)
    p = backend._pg_params("postgresql://u:p@db.example.com:5432/app" + query)
    ctx = p["ssl_context"]
    assert ctx.verify_mode.name == "CERT_REQUIRED"
    assert ctx.check_hostname is True


def test_pg_params_explicit_chain_only_mode_still_requires_certificate():
    from bitunix_agent.storage import backend

    ctx = backend._pg_params("postgresql://u:p@db.example.com/app?sslmode=verify-ca")["ssl_context"]
    assert ctx.verify_mode.name == "CERT_REQUIRED"
    assert ctx.check_hostname is False
    with pytest.raises(ValueError, match="unsupported sslmode"):
        backend._pg_params("postgresql://u:p@db.example.com/app?sslmode=unknown")


# --------------------------------------------------------------------------- S6: position mode
@pytest.mark.asyncio
async def test_position_mode_reads_account():
    import httpx
    from tests.fake_exchange import FakeExchange

    for mode in ("HEDGE", "ONE_WAY"):
        a = Agent(
            Settings(db_path=":memory:", llm_api_key="", dry_run=True, bitunix_api_key="K", bitunix_secret_key="S")
        )
        a.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(FakeExchange(mode)))
        assert await a.engine.position_mode() == mode
        await a.stop()


@pytest.mark.asyncio
async def test_shell_timeout_kills_ordinary_child_processes(tmp_path):
    import sys
    import shlex
    from bitunix_agent.extensions.agent_tools import sh

    marker = tmp_path / "should-not-be-created"
    code = f"import time,pathlib; time.sleep(0.6); pathlib.Path({str(marker)!r}).write_text('survived')"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)} & wait"
    result = await asyncio.wait_for(sh(command, cwd=str(tmp_path), timeout=0.1), timeout=3)
    assert result["timed_out"] is True
    await asyncio.sleep(0.7)
    assert not marker.exists()
