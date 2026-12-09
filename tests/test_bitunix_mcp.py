import httpx
from starlette.testclient import TestClient

from bitunix_mcp import server as srv
from tests.fake_exchange import FakeExchange


class _Sessions(srv.Sessions):
    """Real Session objects, but REST goes to the fake exchange and no real WebSocket is opened."""
    def __init__(self, fx):
        super().__init__(verify=True)
        self.fx = fx

    async def get(self, key, secret):
        import hashlib
        sid = hashlib.sha256(f"{key}:{secret}".encode()).hexdigest()
        if sid in self._by_id:
            return self._by_id[sid]
        s = srv.Session(key, secret)
        s.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(self.fx))
        if key == "bad":
            raise PermissionError("Bitunix rejected the key: 10003")
        self._by_id[sid] = s
        return s


def _rpc(c, url, method, params=None, **kw):
    return c.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, **kw)


def test_standalone_mcp_auth_tools_trade_and_ws_events():
    fx = FakeExchange("HEDGE")
    sessions = _Sessions(fx)
    H = {"X-Bitunix-Api-Key": "K", "X-Bitunix-Secret-Key": "S"}
    with TestClient(srv.build_app(sessions)) as c:
        assert c.get("/health").json()["ok"] is True
        assert _rpc(c, "/mcp", "tools/list").status_code == 401                       # no keys
        assert _rpc(c, "/mcp/bad/x", "tools/list").status_code == 401                 # Bitunix refuses the key
        init = _rpc(c, "/mcp", "initialize", {"protocolVersion": "2025-03-26"}, headers=H).json()
        assert init["result"]["protocolVersion"] == "2025-03-26"
        assert c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=H).status_code == 202
        names = {t["name"] for t in _rpc(c, "/mcp/K/S", "tools/list").json()["result"]["tools"]}   # keys in the URL
        assert {"api_place_order", "api_get_kline", "open_position", "live_subscribe", "live_snapshot",
                "live_account_state", "ws_events", "ws_unsubscribe", "ws_status"} <= names
        assert not names & srv.EXCLUDED
        # same session whichever way the keys come in
        assert len(sessions._by_id) == 1
        bearer = {"Authorization": "Bearer K:S"}
        r = _rpc(c, "/mcp", "tools/call", {"name": "open_position",
                                           "arguments": {"symbol": "BTC", "side": "LONG", "qty": 0.01}}, headers=bearer).json()
        text = r["result"]["content"][0]["text"]
        assert "PENDING_CONFIRMATION" not in text and r["result"]["isError"] is False   # executes directly
        assert any(p.endswith("/trade/place_order") for p, _ in fx.posted)
        # private WebSocket pushes are buffered and readable with ws_events
        s = next(iter(sessions._by_id.values()))
        s._on_event({"kind": "order", "data": {"orderId": "1"}})
        s._on_event({"kind": "position", "data": {"positionId": "p"}})
        ev = _rpc(c, "/mcp", "tools/call", {"name": "ws_events", "arguments": {"since": 1}}, headers=H).json()
        assert '"seq": 2' in ev["result"]["content"][0]["text"] and '"seq": 1,' not in ev["result"]["content"][0]["text"]
        assert _rpc(c, "/mcp", "tools/call", {"name": "schedule_task"}, headers=H).json()["error"]["code"] == -32602
        assert c.get("/mcp", headers=H).status_code == 405


def test_allowed_keys(monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_API_KEYS", "K")
    with TestClient(srv.build_app(_Sessions(FakeExchange()))) as c:
        assert _rpc(c, "/mcp/OTHER/S", "tools/list").status_code == 403
        assert _rpc(c, "/mcp/K/S", "tools/list").status_code == 200
