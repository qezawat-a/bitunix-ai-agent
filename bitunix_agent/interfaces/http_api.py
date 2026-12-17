"""HTTP + WebSocket API for your Android app (or anything else). Bearer-token protected.

POST /v1/chat                 {"chat_id": "android-1", "message": "long BTC 50 USDT 10x"} -> {"reply": "..."}
GET  /v1/overview             account, positions, orders, TP/SL, risk
GET  /v1/market/{symbol}      market snapshot
GET  /v1/analysis/{symbol}?interval=1h
POST /v1/tools/{tool_name}    call any agent tool directly with JSON args (same confirmation rules)
GET  /v1/tools                list tools with JSON schemas
POST /v1/confirm/{id}         confirm a pending action
GET  /v1/alerts | /v1/tasks | /v1/journal
WS   /v1/stream?token=...     live push: notifications, order/position/tpsl/balance events, tickers
GET  /health                  status (no token)
GET  /v1/models               OpenAI-compatible: lists the "j-rock" model
POST /v1/chat/completions     OpenAI-compatible chat: any app that takes an OpenAI base URL + key
                              (e.g. Agent Trader) can use J-Rock as its brain. Key = API_TOKEN.

Built on Starlette only (pure Python, no pydantic/Rust), so it installs on Termux/Android.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from ..agent.tools import ToolContext

log = logging.getLogger("bitunix.api")


def _json(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(json.loads(json.dumps(data, default=str)), status_code=status)


async def _body(req: Request) -> dict:
    raw = await req.body()
    if not raw:
        return {}
    try:
        d = json.loads(raw)
    except ValueError:
        return {"message": raw.decode("utf-8", "replace")}
    return d if isinstance(d, dict) else {"value": d}


def _local(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost", "testclient")


# Query parameters that must stay inside a sane range. Unbounded values turn a
# read-only endpoint into a memory/CPU sink (months=1000000, limit=10**9).
def _int_param(req: Request, name: str, default: int, lo: int, hi: int) -> int | None:
    """Parse a bounded integer query parameter; None means 'reject with 400'."""
    raw = req.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return None
    if v < lo or v > hi:
        return None
    return v


class _BadParam(ValueError):
    pass


def _app_chat_id(raw: Any) -> str:
    """Client-supplied chat label -> namespaced chat id. The client may only address its own
    `app:` namespace: a ':' would let it spell `tg:123` or `slack:C1` and read another
    interface's memory, alerts and tasks."""
    label = str(raw or "android").strip()
    if not label or len(label) > 64 or ":" in label or "/" in label or any(c.isspace() for c in label):
        raise _BadParam("chat_id must be 1-64 chars without ':' or spaces")
    return f"app:{label}"


def build_app(agent) -> Starlette:
    token = agent.settings.api_token
    clients: set[WebSocket] = set()

    async def broadcast(payload: dict):
        if not clients:
            return
        msg = json.dumps(payload, default=str)
        for ws in list(clients):
            try:
                await ws.send_text(msg)
            except Exception:
                clients.discard(ws)

    async def push(chat_id: str, text: str):
        await broadcast({"type": "notification", "chat_id": chat_id, "text": text})

    agent.add_notifier(push)

    async def on_ws_event(evt: dict):
        await broadcast({"type": "event", **evt})

    for ch in ("order", "position", "tpsl", "balance", "ticker", "price"):
        agent.ws.on(ch, on_ws_event)

    def guarded(fn):
        async def handler(req: Request):
            if token and req.headers.get("authorization", "") != f"Bearer {token}":
                return _json({"detail": "bad token"}, 401)
            if not token and not _local(req.client.host if req.client else ""):
                # The API can run code (run_shell etc.), so without API_TOKEN it only answers this device.
                return _json(
                    {
                        "detail": "API_TOKEN is not set: remote access is off. Set it in chat: set API_TOKEN=a-long-secret"
                    },
                    401,
                )
            try:
                return _json(await fn(req))
            except _BadParam as e:
                return _json({"ok": False, "error": "bad_request", "detail": str(e)}, 400)
            except Exception:
                import uuid

                request_id = uuid.uuid4().hex
                log.exception("api error request_id=%s", request_id)
                return _json({"ok": False, "error": "internal_error", "request_id": request_id}, 500)

        return handler

    def chat_id_of(req: Request, default: str = "android") -> str:
        """Namespaced chat id for this request. Always `app:<label>`: the label comes from the
        query string or the X-Chat-Id header and may never contain ':' (see _app_chat_id)."""
        raw = req.query_params.get("chat_id") or req.headers.get("x-chat-id") or default
        return _app_chat_id(raw)

    async def oa_models(req: Request):
        return {"object": "list", "data": [{"id": "j-rock", "object": "model", "owned_by": "j-rock"}]}

    async def oa_chat(req: Request):
        """OpenAI chat-completions shape. J-Rock keeps its own memory per chat, so only the newest user
        message is passed on; the caller's system prompt and history are ignored."""
        import time
        import uuid

        b = await _body(req)
        msgs = b.get("messages") or []
        text = ""
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "user":
                c = m.get("content")
                if isinstance(c, list):  # content parts
                    c = " ".join(str(p.get("text", "")) for p in c if isinstance(p, dict))
                text = str(c or "").strip()
                break
        cid = _app_chat_id(b.get("user") or req.headers.get("x-chat-id") or "openai")
        reply = await agent.chat(cid, text) if text else ""
        return {
            "id": "chatcmpl-" + uuid.uuid4().hex[:24],
            "object": "chat.completion",
            "created": int(time.time()),
            "model": b.get("model") or "j-rock",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    async def health(req: Request):
        from ..storage.backend import STATUS

        db = (
            {"backend": STATUS["backend"]}
            if not STATUS["error"]
            else {"backend": STATUS["backend"], "error": STATUS["error"]}
        )
        return _json(
            {
                "ok": True,
                "dry_run": agent.rest.dry_run,
                "ws": agent.ws.status(),
                "keys": agent.settings.has_keys,
                "db": db,
            }
        )

    async def chat(req: Request):
        b = await _body(req)
        if not b.get("message"):
            return {"ok": False, "error": "missing_field", "detail": 'send {"chat_id": "android", "message": "..."}'}
        cid_raw = str(b.get("chat_id") or "android")
        cid = _app_chat_id(cid_raw)
        agent.db.register_chat(cid, "app", cid_raw)
        return {"chat_id": cid_raw, "reply": await agent.chat(cid, b["message"])}

    async def overview(req):
        return await agent.engine.overview()

    async def market(req):
        return await agent.engine.market_snapshot(req.path_params["symbol"])

    async def analysis(req):
        return await agent.engine.technical_analysis(req.path_params["symbol"], req.query_params.get("interval", "5m"))

    async def tools(req):
        return [dict(t.schema(), mutating=t.mutating) for t in agent.tools.values()]

    async def call_tool(req):
        # The HTTP path goes through the same confirmation gate as the LLM path: a direct
        # POST /v1/tools/open_position without a ticket returns PENDING_CONFIRMATION.
        # `_confirm: true` in the body is an explicit operator override and still requires
        # the bearer token; it is stripped before the tool sees the args.
        body = await _body(req)
        confirm = body.pop("_confirm", False) is True or str(req.query_params.get("confirm", "")).lower() in (
            "1",
            "true",
            "yes",
        )
        ctx = ToolContext(chat_id=chat_id_of(req), services=agent.services)
        return await agent.executor.execute(req.path_params["name"], body, ctx, confirmed=confirm)

    async def confirm(req):
        ctx = ToolContext(chat_id=chat_id_of(req), services=agent.services)
        return await agent.executor.execute("confirm_action", {"confirmation_id": req.path_params["cid"]}, ctx)

    async def alerts(req):
        return agent.db.alerts(chat_id=chat_id_of(req))

    async def tasks(req):
        return agent.db.tasks(chat_id=chat_id_of(req))

    async def journal(req):
        limit = _int_param(req, "limit", 50, 1, 500)
        if limit is None:
            raise _BadParam("limit must be an integer between 1 and 500")
        return agent.db.journal_rows(limit, chat_id=chat_id_of(req))

    async def stream(ws: WebSocket):
        import asyncio
        import hmac

        # Browsers cannot set an Authorization header. Accept a first-message
        # credential with a deadline, but never subscribe unauthenticated sockets.
        # Legacy query tokens remain supported; reverse proxies must redact them.
        header = ws.headers.get("authorization", "")
        query_token = ws.query_params.get("token", "")
        authenticated = False
        if token:
            if header:
                authenticated = hmac.compare_digest(header, f"Bearer {token}")
            elif query_token:
                authenticated = hmac.compare_digest(query_token, token)
            if (header or query_token) and not authenticated:
                await ws.close(code=4401)
                return
        elif not _local(ws.client.host if ws.client else ""):
            await ws.close(code=4401)
            return
        await ws.accept()
        if token and not authenticated:
            try:
                first = json.loads(await asyncio.wait_for(ws.receive_text(), timeout=5))
            except (ValueError, asyncio.TimeoutError, WebSocketDisconnect):
                await ws.close(code=4401)
                return
            if (
                not isinstance(first, dict)
                or first.get("type") != "auth"
                or not isinstance(first.get("token"), str)
                or not hmac.compare_digest(first["token"], token)
            ):
                await ws.close(code=4401)
                return
        clients.add(ws)
        try:
            while True:
                msg = await ws.receive_text()
                try:
                    data = json.loads(msg)
                except ValueError:
                    data = {"message": msg}
                if isinstance(data, dict) and data.get("message"):
                    try:
                        cid = _app_chat_id(data.get("chat_id", "android"))
                    except _BadParam as e:
                        await ws.send_text(json.dumps({"type": "error", "error": "bad_request", "detail": str(e)}))
                        continue
                    reply = await agent.chat(cid, data["message"])
                    await ws.send_text(json.dumps({"type": "reply", "chat_id": cid, "text": reply}))
        except WebSocketDisconnect:
            pass
        finally:
            clients.discard(ws)

    # ---------------- finance endpoints (ledger, budgets, forecasts) ----------------
    def _fin():
        return agent.finance

    async def finance_overview(req):
        from ..finance.analysis import insights, scorecard

        f = _fin()
        return {
            "scorecard": scorecard(f),
            "budgets": f.budget_status(req.query_params.get("month")),
            "insights": insights(f),
            "cash": f.cash_position(),
            "net_worth": {k: v for k, v in f.net_worth().items() if k != "accounts"},
            "unbudgeted": f.unbudgeted_spend(req.query_params.get("month")),
        }

    async def finance_summary(req):
        return _fin().summary(
            req.query_params.get("period", "month"), req.query_params.get("start"), req.query_params.get("end")
        )

    async def finance_trend(req):
        from ..finance.analysis import trend

        months = _int_param(req, "months", 12, 1, 60)
        if months is None:
            raise _BadParam("months must be an integer between 1 and 60")
        return trend(_fin(), months)

    async def finance_forecast(req):
        from ..finance.analysis import forecast, runway

        months = _int_param(req, "months", 3, 1, 60)
        if months is None:
            raise _BadParam("months must be an integer between 1 and 60")
        f = _fin()
        return {"forecast": forecast(f, months), "runway": runway(f)}

    async def finance_transactions(req):
        limit = _int_param(req, "limit", 50, 1, 500)
        if limit is None:
            raise _BadParam("limit must be an integer between 1 and 500")
        return _fin().list_transactions(
            period=req.query_params.get("period"),
            start=req.query_params.get("start"),
            end=req.query_params.get("end"),
            category=req.query_params.get("category"),
            account=req.query_params.get("account"),
            direction=req.query_params.get("direction"),
            q=req.query_params.get("q"),
            limit=limit,
        )

    async def finance_add_transaction(req):
        b = await _body(req)
        try:
            return {"ok": True, "transaction": _fin().add_transaction(actor="api", **b)}
        except Exception as e:
            return {"ok": False, "error": type(e).__name__, "detail": str(e)}

    async def finance_budgets(req):
        return {"budgets": _fin().budget_status(req.query_params.get("month"))}

    async def finance_set_budget(req):
        b = await _body(req)
        try:
            return {
                "ok": True,
                "budget": _fin().set_budget(
                    b.get("category"), b.get("limit"), rollover=bool(b.get("rollover")), actor="api"
                ),
            }
        except Exception as e:
            return {"ok": False, "error": type(e).__name__, "detail": str(e)}

    async def finance_categories(req):
        f = _fin()
        return {
            "accounts": [
                {"id": a["id"], "name": a["name"], "type": a["type"], "balance": f.account_balance(a["id"])["balance"]}
                for a in f.account_list()
            ],
            "budgets": [b["category"] for b in f.budgets()],
        }

    routes = [
        Route("/", health),
        Route("/health", health),
        Route("/v1/chat", guarded(chat), methods=["POST"]),
        Route("/v1/models", guarded(oa_models)),
        Route("/v1/chat/completions", guarded(oa_chat), methods=["POST"]),
        Route("/v1/overview", guarded(overview)),
        Route("/v1/market/{symbol}", guarded(market)),
        Route("/v1/analysis/{symbol}", guarded(analysis)),
        Route("/v1/tools", guarded(tools)),
        Route("/v1/tools/{name}", guarded(call_tool), methods=["POST"]),
        Route("/v1/confirm/{cid}", guarded(confirm), methods=["POST"]),
        Route("/v1/alerts", guarded(alerts)),
        Route("/v1/tasks", guarded(tasks)),
        Route("/v1/journal", guarded(journal)),
        Route("/v1/finance/overview", guarded(finance_overview)),
        Route("/v1/finance/summary", guarded(finance_summary)),
        Route("/v1/finance/trend", guarded(finance_trend)),
        Route("/v1/finance/forecast", guarded(finance_forecast)),
        Route("/v1/finance/transactions", guarded(finance_transactions)),
        Route("/v1/finance/transactions", guarded(finance_add_transaction), methods=["POST"]),
        Route("/v1/finance/budgets", guarded(finance_budgets)),
        Route("/v1/finance/budgets", guarded(finance_set_budget), methods=["POST"]),
        Route("/v1/finance/categories", guarded(finance_categories)),
        WebSocketRoute("/v1/stream", stream),
    ]
    return Starlette(routes=routes)
