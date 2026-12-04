"""One small connection layer for SQLite (default) and Postgres (Neon, Supabase, Railway Postgres...).

Set DATABASE_URL=postgresql://user:pass@host/db?sslmode=require and everything J-Rock stores (chat memory, journal,
alerts, tasks, settings set from chat, skills, MCP servers, custom tools) lives in Postgres, so it survives redeploys
without a disk. Without DATABASE_URL it uses the SQLite file at DB_PATH, exactly as before.

Postgres goes through pg8000 (pure Python, installs on Termux) over TCP 5432, or, for Neon, over Neon's SQL-over-HTTP
API on port 443 (httpx) when TCP 5432 is blocked (DB_TRANSPORT=auto|tcp|https). The SQL in this project is written for
SQLite; the few differences are translated here: ? placeholders, AUTOINCREMENT, REAL, INSERT OR REPLACE.
"""
from __future__ import annotations

import logging
import os
import json
import re
import socket
import sqlite3
import threading
import time
from decimal import Decimal
from urllib.parse import parse_qs, unquote, urlparse

log = logging.getLogger("jrock.db")

# Primary key of every table that uses INSERT OR REPLACE (the key is always the first value inserted).
REPLACE_KEYS = {"chats": "chat_id", "trailing": "position_id", "notes": "key", "kv_settings": "name", "kv_files": "path"}


def database_url() -> str:
    return (os.getenv("DATABASE_URL") or "").strip()


def use_postgres(path: str) -> bool:
    """Tests and :memory: always stay on SQLite."""
    return path != ":memory:" and database_url().startswith(("postgres://", "postgresql://"))


def pg_active(path: str) -> bool:
    return use_postgres(path) and database_url() in _PG


def describe(path: str) -> str:
    if use_postgres(path):
        u = urlparse(database_url())
        base = f"postgres {u.hostname}/{(u.path or '/').lstrip('/')}"
        c = _PG.get(database_url())
        return f"{base} via {c.transport}" if c is not None else base
    return f"sqlite {path}"


_PG: dict[str, "Conn"] = {}
_PG_LOCK = threading.Lock()
STATUS = {"backend": "sqlite", "transport": None, "error": None}


def _tun():
    from .. import tunables
    return tunables


def is_neon_host(host: str | None) -> bool:
    h = (host or "").lower().rstrip(".")
    return h.endswith(".neon.tech") or h.endswith(".neon.build")


def _scrub(text: str, url: str) -> str:
    """Never let a password (or the whole URL) reach a log line or /health."""
    try:
        pw = unquote(urlparse(url).password or "")
    except Exception:
        pw = ""
    text = text.replace(url, "<DATABASE_URL>")
    if pw:
        text = text.replace(pw, "***")
    return text


def _err(e: Exception, url: str) -> str:
    return _scrub(f"{type(e).__name__}: {e}", url)[:300]


def _tcp_probe(host: str, port: int, timeout: float):
    """Plain TCP connect to host:port (no TLS, no auth). Raises OSError/TimeoutError when blocked."""
    socket.create_connection((host, port), timeout=timeout).close()


def open_postgres(url: str) -> "Conn":
    """Open DATABASE_URL with the transport DB_TRANSPORT asks for.

    auto  : TCP probe to host:port with DB_CONNECT_TIMEOUT_SEC, then pg8000. If that fails and the host is a Neon host,
            Neon SQL-over-HTTP on port 443. If both fail, raise (connect() then falls back to SQLite).
    tcp   : pg8000 only (the old behaviour).
    https : Neon SQL-over-HTTP only.
    """
    t = _tun()
    mode = t.text("DB_TRANSPORT")
    u = urlparse(url)
    host, port = u.hostname or "localhost", u.port or 5432
    errors: list[str] = []
    if mode in ("auto", "tcp"):
        try:
            if mode == "auto":
                _tcp_probe(host, port, t.positive("DB_CONNECT_TIMEOUT_SEC"))
            c = PgConn(url)
            log.info("database: postgres %s over tcp (port %s)", host, port)
            return c
        except Exception as e:
            errors.append(f"tcp {host}:{port}: {_err(e, url)}")
            if mode == "tcp":
                raise ConnectionError("; ".join(errors)) from None
            if not is_neon_host(host):
                raise ConnectionError("; ".join(errors) + " (not a Neon host, so no HTTPS fallback)") from None
            log.warning("database: TCP %s:%s unreachable (%s); switching to Neon HTTPS (port 443)", host, port, errors[-1])
    try:
        c = NeonHttpConn(url)
        log.info("database: postgres %s over https (Neon SQL-over-HTTP %s)", host, c.endpoint)
        return c
    except Exception as e:
        errors.append(f"https: {_err(e, url)}")
        raise ConnectionError("; ".join(errors)) from None


def connect(path: str) -> "Conn":
    """Postgres connections are shared (one per URL); SQLite gets its own connection per call, as before."""
    if use_postgres(path):
        url = database_url()
        with _PG_LOCK:
            if url not in _PG:
                try:
                    _PG[url] = open_postgres(url)
                    STATUS.update(backend=describe(path), transport=_PG[url].transport, error=None)
                except Exception as e:
                    # Never crash the agent over the database: keep running on the local SQLite file and say why.
                    STATUS.update(backend=f"sqlite {path} (fallback)", transport=None, error=_scrub(str(e), url)[:600])
                    log.error("DATABASE_URL set but Postgres is unreachable (%s). Using SQLite %s for now.",
                              STATUS["error"], path)
                    return SqliteConn(path)
            return _PG[url]
    return SqliteConn(path)


class Conn:
    lock: threading.RLock
    transport = "sqlite"

    def execute(self, sql: str, args: tuple = ()) -> list:
        raise NotImplementedError

    def script(self, sql: str):
        for stmt in [s.strip() for s in sql.split(";")]:
            if stmt:
                self.execute(stmt)


class SqliteConn(Conn):
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()

    def execute(self, sql: str, args: tuple = ()) -> list:
        with self.lock:
            rows = self.conn.execute(sql, args).fetchall()
            self.conn.commit()
            return rows


def _pg_params(url: str) -> dict:
    u = urlparse(url)
    q = {k: v[-1] for k, v in parse_qs(u.query).items()}
    p = {"user": unquote(u.username or ""), "password": unquote(u.password or "") or None,
         "host": u.hostname or "localhost", "port": u.port or 5432, "database": unquote((u.path or "/").lstrip("/")) or None,
         "timeout": _tun().positive("DB_TIMEOUT_SEC"), "application_name": "j-rock"}
    local = p["host"] in ("localhost", "127.0.0.1", "::1") or p["host"].endswith(".internal")
    mode = q.get("sslmode", "disable" if local else "require")
    if mode != "disable":
        import ssl
        ctx = ssl.create_default_context()
        if mode in ("require", "prefer", "allow") and "neon.tech" not in p["host"]:
            # libpq "require" = encrypted, certificate not checked (self-signed hosts). Neon has real certs: verify them.
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        p["ssl_context"] = ctx
    return p


def translate(sql: str) -> list[str]:
    """SQLite SQL -> Postgres SQL. Returns one or more statements."""
    s = sql.replace("?", "%s")
    s = re.sub(r"INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY", s, flags=re.I)
    s = re.sub(r"\bREAL\b", "DOUBLE PRECISION", s)
    s = re.sub(r'(?<![\w"])(trailing)(?![\w"])', r'"\1"', s)  # reserved word in Postgres
    m = re.match(r'\s*INSERT OR REPLACE INTO ("?\w+"?)', s, flags=re.I)
    if m:
        table = m.group(1).strip('"')
        key = REPLACE_KEYS[table]
        return [f'DELETE FROM "{table}" WHERE {key}=%s', re.sub(r"INSERT OR REPLACE", "INSERT", s, count=1, flags=re.I)]
    return [s]


class PgConn(Conn):
    transport = "tcp"

    def __init__(self, url: str):
        self.url = url
        self.lock = threading.RLock()
        self.conn = None
        self._connect()

    def _connect(self):
        import pg8000.dbapi
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = pg8000.dbapi.connect(**_pg_params(self.url))

    def _run(self, sql: str, args: tuple) -> list:
        cur = self.conn.cursor()
        stmts = translate(sql)
        try:
            rows: list = []
            for i, stmt in enumerate(stmts):
                a = (args[0],) if (len(stmts) > 1 and i == 0) else args
                cur.execute(stmt, tuple(a))
                if cur.description:
                    cols = [d[0] for d in cur.description]
                    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            self.conn.commit()
            return rows
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass
            raise

    def execute(self, sql: str, args: tuple = ()) -> list:
        with self.lock:
            try:
                return self._run(sql, args)
            except Exception as e:
                # Neon suspends idle computes and closes idle connections: reconnect once and retry.
                if not _is_connection_error(e):
                    raise
                log.warning("postgres connection lost (%s), reconnecting", type(e).__name__)
                self._connect()
                return self._run(sql, args)


def _is_connection_error(e: Exception) -> bool:
    name = type(e).__name__
    text = str(e).lower()
    return (isinstance(e, (OSError, ConnectionError)) or name in ("InterfaceError", "OperationalError")
            or "network error" in text or "connection" in text or "broken pipe" in text or "timed out" in text)


# ---------------------------------------------------------------------------------------------------- Neon HTTPS
# Neon's SQL-over-HTTP API (what @neondatabase/serverless uses for neon()): POST https://api.<host minus first label>/sql
# with header Neon-Connection-String: <DATABASE_URL>, body {"query": "...$1...", "params": [...]} or, for several
# statements in one transaction, {"queries": [{...}, ...]}. With Neon-Array-Mode + Neon-Raw-Text-Output every value
# comes back as Postgres text and is parsed here by its type OID, so rows look exactly like the pg8000 path's.

class NeonHTTPError(Exception):
    """A query the server rejected (HTTP 400 carries Postgres' message/code) or an unexpected HTTP answer."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status, self.code = status, code


def to_dollar(stmt: str) -> str:
    """translate()'s %s placeholders -> Postgres $1, $2, ... (%% -> %)."""
    n = 0

    def rep(m: re.Match) -> str:
        nonlocal n
        if m.group(0) == "%%":
            return "%"
        n += 1
        return f"${n}"
    return re.sub(r"%%|%s", rep, stmt)


def http_statements(sql: str, args: tuple = ()) -> list[tuple[str, list]]:
    """SQLite SQL + args -> [(postgres $n statement, params)], with the same arg split as PgConn._run."""
    stmts = translate(sql)
    out = []
    for i, stmt in enumerate(stmts):
        a = (args[0],) if (len(stmts) > 1 and i == 0) else tuple(args)
        out.append((to_dollar(stmt), [_param(v) for v in a]))
    return out


def _param(v):
    """Python value -> the text form Postgres parses (as the JS driver's prepareValue does)."""
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(v).hex()
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    if isinstance(v, float):
        return repr(v) if v == v and v not in (float("inf"), float("-inf")) else {"inf": "Infinity", "-inf": "-Infinity"}.get(repr(v), "NaN")
    return str(v)


_INT_OIDS = {20, 21, 23, 26}
_FLOAT_OIDS = {700, 701}


def _value(text, oid):
    """Postgres text output -> the Python type pg8000 would return for the column types J-Rock uses."""
    if text is None:
        return None
    try:
        if oid in _INT_OIDS:
            return int(text)
        if oid in _FLOAT_OIDS:
            return float(text)
        if oid == 16:
            return text in ("t", "true", True)
        if oid == 1700:
            return Decimal(text)
        if oid in (114, 3802):
            return json.loads(text)
    except (ValueError, TypeError, ArithmeticError):
        return text
    return text


def _rows(result: dict) -> tuple[list[dict], bool]:
    """One Neon result -> (rows as dicts, had a result set). rowAsArray results are lists; object mode is accepted too."""
    fields = result.get("fields") or []
    if not fields:
        return [], False
    names = [f.get("name") for f in fields]
    oids = [f.get("dataTypeID") for f in fields]
    out = []
    for r in result.get("rows") or []:
        if isinstance(r, dict):
            out.append({n: _value(r.get(n), o) for n, o in zip(names, oids)})
        else:
            out.append({n: _value(v, o) for n, v, o in zip(names, r, oids)})
    return out, True


def neon_endpoints(url: str) -> list[str]:
    forced = (_tun().text("DB_HTTP_ENDPOINT") or "").strip()
    if forced:
        return [forced]
    host = urlparse(url).hostname or ""
    eps = []
    if not host.startswith("api."):
        eps.append("https://" + re.sub(r"^[^.]+\.", "api.", host) + "/sql")
    eps.append(f"https://{host}/sql")
    return eps


class _QuietNeonRequests(logging.Filter):
    """httpx logs every request at INFO; the database polls every few seconds, so keep those lines out of the log."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not ("neon" in msg and "/sql" in msg and "HTTP Request" in msg)


logging.getLogger("httpx").addFilter(_QuietNeonRequests())


class NeonHttpConn(Conn):
    transport = "https"
    RETRY_STATUS = (502, 503, 504)

    def __init__(self, url: str, client=None):
        import httpx
        self.url = url
        self.lock = threading.RLock()
        self.client = client or httpx.Client(timeout=_tun().positive("DB_TIMEOUT_SEC"))
        self.endpoint = None
        errors = []
        for ep in neon_endpoints(url):
            self.endpoint = ep
            try:
                rows = self._post({"query": "SELECT 1 AS ok", "params": []})
                if _rows(rows)[0] == [{"ok": 1}]:
                    return
                errors.append(f"{ep}: unexpected answer")
            except NeonHTTPError as e:
                if e.status == 400:  # Neon answered (bad password, unknown db...): another endpoint will not help
                    raise ConnectionError(f"Neon HTTPS {ep}: {e}") from None
                errors.append(f"{ep}: {_err(e, url)}")
            except Exception as e:
                errors.append(f"{ep}: {_err(e, url)}")
        raise ConnectionError("Neon HTTPS unreachable: " + "; ".join(errors))

    def _headers(self) -> dict:
        h = {"Neon-Connection-String": self.url, "Neon-Raw-Text-Output": "true", "Neon-Array-Mode": "true",
             "Content-Type": "application/json"}
        return h

    def _post(self, body: dict) -> dict:
        import httpx
        last: Exception | None = None
        for attempt in range(2):  # one retry: Neon wakes a suspended compute, or the request never left
            try:
                r = self.client.post(self.endpoint, json=body, headers=self._headers())
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                last = ConnectionError(_err(e, self.url))
                time.sleep(0.5)
                continue
            if r.status_code in self.RETRY_STATUS and attempt == 0:
                last = NeonHTTPError(_scrub(f"HTTP {r.status_code}: {r.text[:200]}", self.url), r.status_code)
                time.sleep(0.5)
                continue
            if r.status_code == 200:
                return r.json()
            try:
                j = r.json()
                msg, code = j.get("message") or r.text, j.get("code")
            except Exception:
                msg, code = r.text, None
            raise NeonHTTPError(_scrub(f"HTTP {r.status_code}: {msg}"[:500], self.url), r.status_code, code)
        raise last  # type: ignore[misc]

    def execute(self, sql: str, args: tuple = ()) -> list:
        stmts = http_statements(sql, args)
        with self.lock:
            if len(stmts) == 1:
                q, p = stmts[0]
                return _rows(self._post({"query": q, "params": p}))[0]
            # INSERT OR REPLACE -> DELETE + INSERT in one transaction, like pg8000's single commit
            res = self._post({"queries": [{"query": q, "params": p} for q, p in stmts]})
            results = res.get("results")
            if not isinstance(results, list):
                raise NeonHTTPError("Neon: unexpected batch answer")
            rows: list = []
            for one in results:
                r, has = _rows(one)
                if has:
                    rows = r
            return rows
