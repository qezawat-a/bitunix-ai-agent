import httpx
from starlette.testclient import TestClient

from bitunix_agent.agent.core import Agent
from bitunix_agent.config import Settings
from bitunix_agent.interfaces.http_api import build_app
from tests.fake_exchange import FakeExchange


def _rpc(c, url, method, params=None, rid=1, **kw):
    return c.post(url, json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}, **kw)


def test_mcp_server_tools_and_confirmation():
    fx = FakeExchange("HEDGE")
    a = Agent(Settings(db_path=":memory:", api_token="tok", dry_run=False, confirm_trades="always",
                       bitunix_api_key="K", bitunix_secret_key="S", llm_api_key=""))
    a.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(fx))
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        assert _rpc(c, "/mcp", "tools/list").status_code == 401
        assert _rpc(c, "/mcp/wrong", "tools/list").status_code == 401
        init = _rpc(c, "/mcp", "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                              "clientInfo": {"name": "t", "version": "1"}}, headers=H).json()
        assert init["result"]["protocolVersion"] == "2025-06-18"
        assert "tools" in init["result"]["capabilities"]
        assert c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=H).status_code == 202
        tools = _rpc(c, "/mcp/tok", "tools/list").json()["result"]["tools"]  # token in path, no header
        assert len(tools) >= 75 and all("inputSchema" in t for t in tools)
        r = _rpc(c, "/mcp", "tools/call", {"name": "calc_position_size",
                                           "arguments": {"symbol": "BTC", "margin_usdt": 60, "leverage": 10}}, headers=H).json()
        assert '"qty": "0.01"' in r["result"]["content"][0]["text"]
        r = _rpc(c, "/mcp", "tools/call", {"name": "open_position",
                                           "arguments": {"symbol": "BTC", "side": "LONG", "qty": 0.01}}, headers=H).json()
        assert "PENDING_CONFIRMATION" in r["result"]["content"][0]["text"]
        assert _rpc(c, "/mcp", "tools/call", {"name": "nope"}, headers=H).json()["error"]["code"] == -32602
        assert _rpc(c, "/mcp", "bogus", headers=H).json()["error"]["code"] == -32601
        assert c.get("/mcp", headers=H).status_code == 405
