"""MCP server (Streamable HTTP, stateless JSON) so Claude or any MCP client can call J-Rock's tools.

POST /mcp            header  Authorization: Bearer <API_TOKEN>
POST /mcp/<API_TOKEN>        for clients that can't send headers (e.g. a claude.ai custom connector URL)

Every tool in agent.tools is exposed with the same executor and the same confirmation rules as
/v1/tools/{name}: a trade comes back PENDING_CONFIRMATION and the client calls confirm_action.
The client's own model does the thinking; J-Rock's LLM is not used for these calls.
Pure Python, no MCP SDK (installs on Termux).
"""
from __future__ import annotations

import hmac
import json
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ..agent.tools import ToolContext

log = logging.getLogger("bitunix.mcp_server")
VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "j-rock", "version": "1.0"}


def _ok(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _err(rid, code, msg):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}


def _tool_list(agent) -> list[dict]:
    out = []
    for t in agent.tools.values():
        s = t.schema()
        params = s.get("parameters") or {"type": "object", "properties": {}}
        out.append({"name": s["name"], "description": s.get("description", ""), "inputSchema": params,
                    "annotations": {"readOnlyHint": not getattr(t, "mutating", False)}})
    return out


async def _handle(agent, msg: Any, chat_id: str) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
    rid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if "id" not in msg:  # notification (notifications/initialized etc.): no reply
        return None
    if method == "initialize":
        v = params.get("protocolVersion")
        return _ok(rid, {"protocolVersion": v if v in VERSIONS else VERSIONS[0],
                         "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO,
                         "instructions": "J-Rock Bitunix futures tools. Trades may return PENDING_CONFIRMATION: "
                                         "call confirm_action with its confirmation_id only after the user agrees."})
    if method == "ping":
        return _ok(rid, {})
    if method == "tools/list":
        return _ok(rid, {"tools": _tool_list(agent)})
    if method == "tools/call":
        name = params.get("name")
        if name not in agent.tools:
            return _err(rid, -32602, f"unknown tool: {name}")
        args = params.get("arguments") or {}
        ctx = ToolContext(chat_id=chat_id, services=agent.services)
        try:
            res = await agent.executor.execute(name, args, ctx)
            bad = isinstance(res, dict) and res.get("ok") is False
            return _ok(rid, {"content": [{"type": "text", "text": json.dumps(res, default=str, ensure_ascii=False)}],
                             "isError": bad})
        except Exception as e:
            log.exception("mcp tool %s failed", name)
            return _ok(rid, {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True})
    return _err(rid, -32601, f"method not found: {method}")


def build_mcp_endpoint(agent, token: str, is_local):
    async def endpoint(req: Request):
        given = req.path_params.get("tok") or ""
        auth = req.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            given = given or auth[7:]
        if token:
            if not hmac.compare_digest(given.encode(), token.encode()):
                return JSONResponse({"detail": "bad token"}, status_code=401)
        elif not is_local(req.client.host if req.client else ""):
            return JSONResponse({"detail": "API_TOKEN is not set: remote access is off. Set it in chat: set API_TOKEN=a-long-secret"}, 401)
        if req.method != "POST":  # no server-initiated stream in stateless mode
            return Response(status_code=405, headers={"Allow": "POST"})
        try:
            body = json.loads(await req.body() or b"null")
        except ValueError:
            return JSONResponse(_err(None, -32700, "parse error"), status_code=400)
        chat_id = "app:mcp"
        if isinstance(body, list):
            out = [r for r in [await _handle(agent, m, chat_id) for m in body] if r is not None]
        else:
            out = await _handle(agent, body, chat_id)
        if not out:
            return Response(status_code=202)
        return JSONResponse(json.loads(json.dumps(out, default=str)))
    return endpoint
