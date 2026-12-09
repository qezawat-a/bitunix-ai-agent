"""Standalone Bitunix futures MCP server (Streamable HTTP, stateless JSON-RPC, pure Python).

No LLM, no Telegram, no database. Each client brings its OWN Bitunix API key + secret; the server keeps one
session per key pair (REST client + public/private WebSocket + trading engine) and closes it after idle time.

Credentials, any one of:
  headers   X-Bitunix-Api-Key: <key>   X-Bitunix-Secret-Key: <secret>
  header    Authorization: Bearer <key>:<secret>
  URL       POST /mcp/<key>/<secret>           (for clients that can't send headers; keep the URL secret)

Tools: every official REST endpoint (api_*), the smart trading tools (open/close/reverse/ladder/TP-SL/breakeven,
analysis, scanners, sizing, liquidation) and WebSocket tools (live_subscribe, live_snapshot, live_account_state,
ws_unsubscribe, ws_subscriptions, ws_status, ws_events). Trades execute directly (no confirmation step).

Env: PORT (default 8080), MCP_DRY_RUN=true to simulate orders, MCP_ALLOWED_API_KEYS=k1,k2 to whitelist keys,
MCP_SESSION_IDLE_S (default 1800), plus the usual RISK_* / BITUNIX_* settings of the agent.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import json
import logging
import os
import time
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from bitunix_agent.agent.tools import Tool, ToolContext, ToolExecutor, build_tools, _obj
from bitunix_agent.config import Settings
from bitunix_agent.engine.risk import RiskManager
from bitunix_agent.engine.trading import TradingEngine
from bitunix_agent.exchange.rest import BitunixREST
from bitunix_agent.exchange.ws import BitunixWS
from bitunix_agent.storage.db import DB

log = logging.getLogger("bitunix.mcp")
VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "bitunix-mcp", "version": "1.0"}

# Need the agent's background monitor, LLM, chat memory or a human confirmation step: not part of a stateless MCP.
EXCLUDED = {"schedule_task", "update_task", "delete_task", "list_tasks", "create_alert", "list_alerts", "delete_alert",
            "set_trailing_stop", "stop_trailing_stop", "remember", "forget", "set_confirmation_mode",
            "confirm_action", "list_pending_confirmations"}
PRIVATE_KINDS = ("order", "position", "tpsl", "balance")


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def ws_tools() -> dict[str, Tool]:
    tools: dict[str, Tool] = {}
    S = {"type": "string"}

    async def unsub(ctx, symbol, channel):
        await ctx.services.ws.unsubscribe(symbol.upper().replace("/", ""), channel)
        return {"ok": True, "subscriptions": ctx.services.ws.public_subscriptions()}
    tools["ws_unsubscribe"] = Tool("ws_unsubscribe", "Unsubscribe a public WebSocket channel (same names as live_subscribe; "
                                   "kline channels look like market_kline_1min).", _obj({"symbol": S, "channel": S}, ["symbol", "channel"]), unsub)

    async def subs(ctx):
        return {"subscriptions": ctx.services.ws.public_subscriptions()}
    tools["ws_subscriptions"] = Tool("ws_subscriptions", "Public WebSocket channels this session is subscribed to.", _obj({}), subs)

    async def status(ctx):
        return ctx.services.ws.status()
    tools["ws_status"] = Tool("ws_status", "WebSocket connection state (public shards, private login).", _obj({}), status)

    async def events(ctx, since=0, limit=50, kinds=None):
        buf = ctx.extra["events"]
        ks = set(kinds) if kinds else None
        rows = [e for e in buf if e["seq"] > int(since or 0) and (ks is None or e["kind"] in ks)][-int(limit or 50):]
        return {"events": rows, "last_seq": buf[-1]["seq"] if buf else int(since or 0)}
    tools["ws_events"] = Tool(
        "ws_events", "Private WebSocket pushes (order fills/cancels, position changes, TP/SL, balance) received since seq. "
        "Call again with since=last_seq to stream.",
        _obj({"since": {"type": "integer", "description": "last seq you saw, 0 = from start"},
              "limit": {"type": "integer"}, "kinds": {"type": "array", "items": {"type": "string", "enum": list(PRIVATE_KINDS)}}}),
        events)
    return tools


class Session:
    def __init__(self, api_key: str, secret_key: str):
        self.settings = Settings(bitunix_api_key=api_key, bitunix_secret_key=secret_key, db_path=":memory:",
                                 dry_run=_truthy(os.getenv("MCP_DRY_RUN")), confirm_trades="never",
                                 llm_api_key="", telegram_token="", api_token="")
        s = self.settings
        self.rest = BitunixREST(api_key, secret_key, base_url=s.bitunix_rest_url, dry_run=s.dry_run, proxy=s.http_proxy)
        self.ws = BitunixWS(api_key, secret_key, public_url=s.bitunix_ws_public, private_url=s.bitunix_ws_private)
        self.engine = TradingEngine(self.rest, self.ws, s, RiskManager(s))
        self.db = DB(":memory:")
        from bitunix_agent.agent.core import Services
        self.services = Services(s, self.rest, self.ws, self.engine, self.db)
        tools = {k: v for k, v in build_tools().items() if k not in EXCLUDED}
        tools.update(ws_tools())
        self.tools = tools
        self.executor = ToolExecutor(tools, self.services)
        self.services.executor = self.executor
        self.events: collections.deque = collections.deque(maxlen=1000)
        self._seq = 0
        for k in PRIVATE_KINDS:
            self.ws.on(k, self._on_event)
        self.last_used = time.time()

    def _on_event(self, evt: dict):
        self._seq += 1
        self.events.append({"seq": self._seq, "ts": int(time.time() * 1000), **evt})

    async def start(self):
        await self.ws.start_private()

    async def close(self):
        with contextlib.suppress(Exception):
            await self.ws.close()
        with contextlib.suppress(Exception):
            await self.rest.close()

    async def call(self, name: str, args: dict) -> Any:
        self.last_used = time.time()
        ctx = ToolContext(chat_id="mcp", services=self.services, confirmed=True, extra={"events": self.events})
        return await self.executor.execute(name, args, ctx, confirmed=True)


class Sessions:
    def __init__(self, idle_s: float = 1800, verify: bool = True):
        self.idle_s, self.verify = idle_s, verify
        self._by_id: dict[str, Session] = {}
        self._lock = asyncio.Lock()

    async def get(self, key: str, secret: str) -> Session:
        sid = hashlib.sha256(f"{key}:{secret}".encode()).hexdigest()
        async with self._lock:
            s = self._by_id.get(sid)
            if s:
                return s
            s = Session(key, secret)
            if self.verify:  # refuse wrong keys up front instead of failing on every call
                try:
                    await s.rest.get_single_account(marginCoin=s.settings.margin_coin)
                except Exception as e:
                    await s.close()
                    raise PermissionError(f"Bitunix rejected the key: {str(e)[:200]}")
            await s.start()
            self._by_id[sid] = s
            return s

    async def reap(self):
        now = time.time()
        for sid, s in list(self._by_id.items()):
            if now - s.last_used > self.idle_s:
                self._by_id.pop(sid, None)
                await s.close()

    async def close_all(self):
        for s in list(self._by_id.values()):
            await s.close()
        self._by_id.clear()


def _ok(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _err(rid, code, msg):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}


def tool_list(tools: dict[str, Tool]) -> list[dict]:
    out = []
    for t in tools.values():
        s = t.schema()
        out.append({"name": s["name"], "description": s.get("description", ""),
                    "inputSchema": s.get("parameters") or {"type": "object", "properties": {}},
                    "annotations": {"readOnlyHint": not t.mutating}})
    return out


async def handle(session: Session, msg: Any) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
    if "id" not in msg:
        return None
    rid, method, params = msg["id"], msg["method"], msg.get("params") or {}
    if method == "initialize":
        v = params.get("protocolVersion")
        return _ok(rid, {"protocolVersion": v if v in VERSIONS else VERSIONS[0],
                         "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO,
                         "instructions": "Bitunix USDT-M futures. Orders execute immediately on the account whose keys you "
                                         "connected with" + (" (DRY RUN: simulated)." if session.settings.dry_run else ".")
                                         + " For live data: live_subscribe then live_snapshot; private pushes: ws_events."})
    if method == "ping":
        return _ok(rid, {})
    if method == "tools/list":
        return _ok(rid, {"tools": tool_list(session.tools)})
    if method == "tools/call":
        name = params.get("name")
        if name not in session.tools:
            return _err(rid, -32602, f"unknown tool: {name}")
        try:
            res = await session.call(name, params.get("arguments") or {})
            bad = isinstance(res, dict) and (res.get("ok") is False or "error" in res)
            return _ok(rid, {"content": [{"type": "text", "text": json.dumps(res, default=str, ensure_ascii=False)}], "isError": bad})
        except Exception as e:
            log.exception("tool %s failed", name)
            return _ok(rid, {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True})
    return _err(rid, -32601, f"method not found: {method}")


def credentials(req: Request) -> tuple[str, str]:
    k, s = req.path_params.get("key", ""), req.path_params.get("secret", "")
    if not (k and s):
        k, s = req.headers.get("x-bitunix-api-key", ""), req.headers.get("x-bitunix-secret-key", "")
    if not (k and s):
        auth = req.headers.get("authorization", "")
        if auth.startswith("Bearer ") and ":" in auth[7:]:
            k, s = auth[7:].split(":", 1)
    return k.strip(), s.strip()


def build_app(sessions: Sessions | None = None) -> Starlette:
    sessions = sessions or Sessions(idle_s=float(os.getenv("MCP_SESSION_IDLE_S", "1800")))
    allowed = {x.strip() for x in os.getenv("MCP_ALLOWED_API_KEYS", "").split(",") if x.strip()}

    async def mcp(req: Request):
        if req.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        key, secret = credentials(req)
        if not (key and secret):
            return JSONResponse({"detail": "send your Bitunix keys: headers X-Bitunix-Api-Key + X-Bitunix-Secret-Key, "
                                           "or Authorization: Bearer KEY:SECRET, or POST /mcp/KEY/SECRET"}, 401)
        if allowed and key not in allowed:
            return JSONResponse({"detail": "this API key is not allowed on this server"}, 403)
        try:
            body = json.loads(await req.body() or b"null")
        except ValueError:
            return JSONResponse(_err(None, -32700, "parse error"), 400)
        try:
            session = await sessions.get(key, secret)
        except PermissionError as e:
            return JSONResponse({"detail": str(e)}, 401)
        if isinstance(body, list):
            out = [r for r in [await handle(session, m) for m in body] if r is not None]
        else:
            out = await handle(session, body)
        if not out:
            return Response(status_code=202)
        return JSONResponse(json.loads(json.dumps(out, default=str)))

    async def health(req: Request):
        return JSONResponse({"ok": True, "server": SERVER_INFO, "sessions": len(sessions._by_id),
                             "dry_run": _truthy(os.getenv("MCP_DRY_RUN"))})

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async def reaper():
            while True:
                await asyncio.sleep(60)
                with contextlib.suppress(Exception):
                    await sessions.reap()
        t = asyncio.create_task(reaper())
        try:
            yield
        finally:
            t.cancel()
            await sessions.close_all()

    routes = [Route("/", health), Route("/health", health),
              Route("/mcp", mcp, methods=["GET", "POST", "DELETE"]),
              Route("/mcp/{key}/{secret}", mcp, methods=["GET", "POST", "DELETE"])]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.sessions = sessions
    return app
