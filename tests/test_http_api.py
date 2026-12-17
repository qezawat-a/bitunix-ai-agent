import httpx
from starlette.testclient import TestClient

from bitunix_agent.agent.core import Agent
from bitunix_agent.config import Settings
from bitunix_agent.interfaces.http_api import build_app
from tests.fake_exchange import FakeExchange


def test_http_api_end_to_end():
    fx = FakeExchange("HEDGE")
    a = Agent(
        Settings(
            db_path=":memory:",
            api_token="tok",
            dry_run=False,
            confirm_trades="always",
            bitunix_api_key="K",
            bitunix_secret_key="S",
            llm_api_key="",
        )
    )
    a.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(fx))
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        assert c.get("/v1/overview").status_code == 401
        assert c.get("/v1/market/BTCUSDT", headers=H).json()["last"] == "60000"
        size = c.post(
            "/v1/tools/calc_position_size", json={"symbol": "BTC", "margin_usdt": 60, "leverage": 10}, headers=H
        ).json()
        assert size["qty"] == "0.01"
        pend = c.post("/v1/tools/open_position", json={"symbol": "BTC", "side": "LONG", "qty": 0.01}, headers=H).json()
        assert pend["status"] == "PENDING_CONFIRMATION"
        done = c.post(f"/v1/confirm/{pend['confirmation_id']}", headers=H).json()
        assert done["ok"] is True
        assert len(c.get("/v1/tools", headers=H).json()) >= 75
        assert c.get("/v1/journal", headers=H).json()[0]["action"] == "open_position"
        chat = c.post("/v1/chat", json={"chat_id": "x"}, headers=H).json()
        assert chat["error"] == "missing_field"
        assert c.get("/health").json()["ok"] is True


def test_openai_compatible_endpoint():
    a = Agent(Settings(db_path=":memory:", api_token="tok", llm_api_key=""))
    seen = {}

    async def fake_chat(cid, text):
        seen["cid"], seen["text"] = cid, text
        return "pong"

    a.chat = fake_chat
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        assert c.post("/v1/chat/completions", json={}).status_code == 401
        assert c.get("/v1/models", headers=H).json()["data"][0]["id"] == "j-rock"
        r = c.post(
            "/v1/chat/completions",
            headers=H,
            json={
                "model": "j-rock",
                "max_tokens": 16,
                "messages": [
                    {"role": "system", "content": "you are an app"},
                    {"role": "user", "content": "old"},
                    {"role": "assistant", "content": "x"},
                    {"role": "user", "content": "ping"},
                ],
            },
        ).json()
        assert r["choices"][0]["message"]["content"] == "pong"
        assert seen == {"cid": "app:openai", "text": "ping"}


def _agent(**kw):
    kw.setdefault("db_path", ":memory:")
    kw.setdefault("api_token", "tok")
    kw.setdefault("dry_run", False)
    kw.setdefault("confirm_trades", "always")
    kw.setdefault("bitunix_api_key", "K")
    kw.setdefault("bitunix_secret_key", "S")
    kw.setdefault("llm_api_key", "")
    fx = FakeExchange("HEDGE")
    a = Agent(Settings(**kw))
    a.rest._http = httpx.AsyncClient(transport=httpx.MockTransport(fx))
    return a, fx


def test_http_tools_respect_confirm_trades():
    """B1: POST /v1/tools/{name} must go through the same confirmation gate as the LLM path."""
    a, fx = _agent()
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        pend = c.post("/v1/tools/open_position", json={"symbol": "BTC", "side": "LONG", "qty": 0.01}, headers=H).json()
        assert pend["status"] == "PENDING_CONFIRMATION"
        assert not fx.posted, "no order may be sent before the ticket is confirmed"
        done = c.post(f"/v1/confirm/{pend['confirmation_id']}", headers=H).json()
        assert done["ok"] is True
        assert any(p.endswith("/place_order") for p, _ in fx.posted)


def test_http_confirm_is_scoped_to_the_chat_namespace():
    a, fx = _agent()
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        pend = c.post(
            "/v1/tools/open_position?chat_id=alice", json={"symbol": "BTC", "side": "LONG", "qty": 0.01}, headers=H
        ).json()
        # Bob cannot confirm Alice's ticket by changing the chat label.
        stolen = c.post(f"/v1/confirm/{pend['confirmation_id']}?chat_id=bob", headers=H).json()
        assert stolen.get("ok") is False
        assert not fx.posted
        # Alice can.
        ok = c.post(f"/v1/confirm/{pend['confirmation_id']}?chat_id=alice", headers=H).json()
        assert ok["ok"] is True


def test_http_chat_id_cannot_spoof_other_namespaces():
    """B2: a client may only address its own `app:` namespace, never tg:/slack:."""
    a, _ = _agent()
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        for bad in ("tg:123", "slack:C1", "app:tg:1", "a b"):
            r = c.post(
                "/v1/tools/create_alert?chat_id=" + bad,
                json={"symbol": "BTC", "kind": "price", "op": ">=", "value": 1},
                headers=H,
            )
            assert r.status_code == 400, (bad, r.status_code)
        assert c.post("/v1/chat", json={"chat_id": "tg:123", "message": "hi"}, headers=H).status_code == 400
        # A legitimate label works and lands under app:<label>.
        ok = c.post(
            "/v1/tools/create_alert?chat_id=phone-1",
            json={"symbol": "BTC", "kind": "price", "op": ">=", "value": 1},
            headers=H,
        ).json()
        assert ok["ok"] is True
        assert a.db.alerts(chat_id="app:phone-1")


def test_http_alerts_tasks_journal_are_scoped_per_chat():
    a, _ = _agent()
    a.db.add_alert("app:alice", "BTCUSDT", "price", ">=", 1)
    a.db.add_alert("app:bob", "BTCUSDT", "price", ">=", 2)
    a.db.add_task("app:alice", 60, "scan")
    a.db.add_task("app:bob", 60, "scan")
    a.db.journal("app:alice", "open_position", {}, {}, True)
    a.db.journal("app:bob", "open_position", {}, {}, True)
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        assert all(x["chat_id"] == "app:alice" for x in c.get("/v1/alerts?chat_id=alice", headers=H).json())
        assert all(x["chat_id"] == "app:alice" for x in c.get("/v1/tasks?chat_id=alice", headers=H).json())
        assert all(x["chat_id"] == "app:alice" for x in c.get("/v1/journal?chat_id=alice", headers=H).json())
        assert c.get("/v1/alerts?chat_id=alice", headers=H).json() != c.get("/v1/alerts?chat_id=bob", headers=H).json()


def test_http_query_params_are_bounded():
    a, _ = _agent()
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        assert c.get("/v1/finance/trend?months=1000000", headers=H).status_code == 400
        assert c.get("/v1/finance/forecast?months=1000000", headers=H).status_code == 400
        assert c.get("/v1/finance/trend?months=abc", headers=H).status_code == 400
        assert c.get("/v1/finance/transactions?limit=999999", headers=H).status_code == 400
        assert c.get("/v1/journal?limit=999999", headers=H).status_code == 400
        assert c.get("/v1/finance/trend?months=6", headers=H).status_code == 200
        assert c.get("/v1/journal?limit=10", headers=H).status_code == 200


def test_http_confirm_flag_skips_the_ticket_only_when_asked():
    a, fx = _agent()
    H = {"Authorization": "Bearer tok"}
    with TestClient(build_app(a)) as c:
        r = c.post(
            "/v1/tools/open_position", json={"symbol": "BTC", "side": "LONG", "qty": 0.01, "_confirm": True}, headers=H
        ).json()
        assert r.get("ok") is True
        assert any(p.endswith("/place_order") for p, _ in fx.posted)


def test_websocket_authentication_modes():
    """Both browser first-message auth and legacy query auth must actually work."""
    for mode in ("header", "message", "query"):
        a, _ = _agent()
        seen = []

        async def fake_chat(cid, text):
            seen.append((cid, text))
            return "pong"

        a.chat = fake_chat
        with TestClient(build_app(a)) as c:
            path = "/v1/stream?token=tok" if mode == "query" else "/v1/stream"
            headers = {"Authorization": "Bearer tok"} if mode == "header" else {}
            with c.websocket_connect(path, headers=headers) as ws:
                if mode == "message":
                    ws.send_json({"type": "auth", "token": "tok"})
                ws.send_json({"chat_id": "phone", "message": "ping"})
                assert ws.receive_json() == {"type": "reply", "chat_id": "app:phone", "text": "pong"}
                ws.send_json({"chat_id": "tg:123", "message": "no"})
                assert ws.receive_json()["error"] == "bad_request"
            assert seen == [("app:phone", "ping")]


def test_websocket_rejects_invalid_credentials():
    import pytest
    from starlette.websockets import WebSocketDisconnect

    a, _ = _agent()
    with TestClient(build_app(a)) as c:
        for path, headers in (("/v1/stream?token=bad", {}), ("/v1/stream", {"Authorization": "Bearer bad"})):
            with pytest.raises(WebSocketDisconnect) as exc:
                with c.websocket_connect(path, headers=headers):
                    pass
            assert exc.value.code == 4401
        for first in ({"type": "auth", "token": "bad"}, {"message": "unauthenticated"}, []):
            with c.websocket_connect("/v1/stream") as ws:
                ws.send_json(first)
                with pytest.raises(WebSocketDisconnect) as exc:
                    ws.receive_json()
                assert exc.value.code == 4401


def test_openai_rejects_spoofed_namespace():
    a, _ = _agent()
    with TestClient(build_app(a)) as c:
        r = c.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer tok"},
            json={"user": "tg:123", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r.status_code == 400


def test_http_internal_errors_are_redacted():
    a, _ = _agent()

    async def broken_overview():
        raise RuntimeError("sensitive database configuration")

    a.engine.overview = broken_overview
    with TestClient(build_app(a)) as c:
        r = c.get("/v1/overview", headers={"Authorization": "Bearer tok"})
        assert r.status_code == 500
        assert r.json()["error"] == "internal_error"
        assert len(r.json()["request_id"]) == 32
        assert "sensitive database configuration" not in r.text
