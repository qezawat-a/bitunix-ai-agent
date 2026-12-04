"""Neon SQL-over-HTTP transport (DB_TRANSPORT) against a mocked Neon endpoint.

The fake endpoint speaks Neon's wire format (POST /sql, Neon-Connection-String header, {"query","params"} or
{"queries": [...]}, array-mode raw-text answers with fields[].dataTypeID) and runs the SQL on an in-memory SQLite,
so every DB / settings / filesync operation goes through the real HTTPS code path."""
import json
import logging
import re
import sqlite3
import time

import httpx
import pytest

from bitunix_agent.storage import backend
from bitunix_agent.storage.backend import NeonHTTPError, NeonHttpConn, SqliteConn, http_statements, to_dollar

URL = "postgresql://jrock:s3cretPW99@ep-test-sound-abc123-pooler.c-9.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
API = "https://api.c-9.us-east-2.aws.neon.tech/sql"
HOST_EP = "https://ep-test-sound-abc123-pooler.c-9.us-east-2.aws.neon.tech/sql"


class FakeNeon:
    def __init__(self, fail: dict | None = None):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.calls: list[dict] = []
        self.fail = fail or {}  # endpoint -> list of ("status", code) / ("connect",) consumed in order

    @staticmethod
    def _sqlite(q: str) -> str:
        q = q.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        return re.sub(r"\$(\d+)", r"?\1", q)

    def _run(self, q: str, params: list) -> dict:
        cur = self.db.execute(self._sqlite(q), params)
        if not cur.description:
            return {"command": q.split()[0].upper(), "rowCount": cur.rowcount, "fields": [], "rows": [], "rowAsArray": True}
        rows = cur.fetchall()
        fields = []
        for i, d in enumerate(cur.description):
            vals = [r[i] for r in rows if r[i] is not None]
            v = vals[0] if vals else None
            oid = 20 if isinstance(v, int) else 701 if isinstance(v, float) else 25
            fields.append({"name": d[0], "dataTypeID": oid})
        text = [[None if v is None else str(v) for v in r] for r in rows]
        return {"command": "SELECT", "rowCount": len(rows), "fields": fields, "rows": text, "rowAsArray": True}

    def handler(self, request: httpx.Request) -> httpx.Response:
        ep = str(request.url)
        body = json.loads(request.content)
        self.calls.append({"url": ep, "headers": dict(request.headers), "body": body})
        plan = self.fail.get(ep)
        if plan:
            step = plan.pop(0)
            if step[0] == "connect":
                raise httpx.ConnectError("blocked", request=request)
            return httpx.Response(step[1], json={"message": f"fail {step[1]}", "code": "XX000"})
        assert request.headers["Neon-Connection-String"] == URL
        assert request.headers["Neon-Array-Mode"] == "true" and request.headers["Neon-Raw-Text-Output"] == "true"
        try:
            if "queries" in body:
                with self.db:  # one transaction, like Neon's batch
                    return httpx.Response(200, json={"results": [self._run(x["query"], x["params"]) for x in body["queries"]]})
            out = self._run(body["query"], body["params"])
            self.db.commit()
            return httpx.Response(200, json=out)
        except sqlite3.Error as e:
            return httpx.Response(400, json={"message": str(e), "code": "42601"})

    def client(self, **kw):
        return _ORIG_CLIENT(transport=httpx.MockTransport(self.handler), **kw)


_ORIG_CLIENT = httpx.Client


@pytest.fixture
def neon(monkeypatch):
    fake = FakeNeon()
    monkeypatch.setattr(httpx, "Client", fake.client)
    monkeypatch.setattr(backend, "_PG", {})
    monkeypatch.setenv("DATABASE_URL", URL)
    for k in ("DB_TRANSPORT", "DB_HTTP_ENDPOINT"):
        monkeypatch.delenv(k, raising=False)
    return fake


def _tcp_blocked(*a, **k):
    raise TimeoutError("timed out")


# ------------------------------------------------------------------------------------------- placeholders
def test_placeholders_become_dollar_numbers():
    assert to_dollar("SELECT * FROM t WHERE a=%s AND b=%s") == "SELECT * FROM t WHERE a=$1 AND b=$2"
    assert to_dollar("SELECT '5%%' , %s") == "SELECT '5%' , $1"
    assert http_statements("SELECT content FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?", ("c", 40)) == [
        ("SELECT content FROM messages WHERE chat_id=$1 ORDER BY id DESC LIMIT $2", ["c", "40"])]
    (d, dp), (i, ip) = http_statements("INSERT OR REPLACE INTO notes VALUES (?,?,?)", ("k", "v", 1.5))
    assert d == 'DELETE FROM "notes" WHERE key=$1' and dp == ["k"]
    assert i == "INSERT INTO notes VALUES ($1,$2,$3)" and ip == ["k", "v", "1.5"]
    (q, p), = http_statements("UPDATE trailing SET best_price=? WHERE position_id=?", (None, "p1"))
    assert q == 'UPDATE "trailing" SET best_price=$1 WHERE position_id=$2' and p == [None, "p1"]
    assert "BIGSERIAL PRIMARY KEY" in http_statements("CREATE TABLE m (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL)")[0][0]


def test_param_and_value_conversion():
    assert [backend._param(v) for v in (None, True, False, 3, 0.1, float("inf"), b"\x01\xff", {"a": 1})] == [
        None, "true", "false", "3", "0.1", "Infinity", "\\x01ff", '{"a": 1}']
    r, has = backend._rows({"fields": [{"name": "i", "dataTypeID": 20}, {"name": "f", "dataTypeID": 701},
                                       {"name": "b", "dataTypeID": 16}, {"name": "t", "dataTypeID": 25},
                                       {"name": "n", "dataTypeID": 1700}, {"name": "j", "dataTypeID": 3802}],
                            "rows": [["7", "1.25", "t", "x", "2.50", '{"k": [1]}'], [None, None, "f", None, None, None]]})
    assert has and r[0] == {"i": 7, "f": 1.25, "b": True, "t": "x", "n": backend.Decimal("2.50"), "j": {"k": [1]}}
    assert r[1] == {"i": None, "f": None, "b": False, "t": None, "n": None, "j": None}
    assert backend._rows({"fields": [], "rows": []}) == ([], False)


# ------------------------------------------------------------------------------------------- db.py over HTTPS
def test_db_operations_over_https(neon, monkeypatch, tmp_path):
    monkeypatch.setenv("DB_TRANSPORT", "https")
    from bitunix_agent.storage.db import DB
    db = DB(str(tmp_path / "agent.db"))
    assert isinstance(db.conn, NeonHttpConn) and backend.STATUS["transport"] == "https"
    assert "via https" in backend.STATUS["backend"] and backend.STATUS["error"] is None
    assert neon.calls[0]["url"] == API

    db.add_message("c1", {"role": "user", "content": "hi"})
    db.add_message("c1", {"role": "assistant", "content": "yo"})
    assert [m["content"] for m in db.history("c1")] == ["hi", "yo"]
    db.clear_history("c1")
    assert db.history("c1") == []

    db.register_chat("c1", "telegram", "111")
    db.register_chat("c1", "telegram", "222")  # INSERT OR REPLACE -> one batch transaction
    assert [(c["chat_id"], c["address"]) for c in db.chats()] == [("c1", "222")]
    assert "queries" in neon.calls[-2]["body"] and len(neon.calls[-2]["body"]["queries"]) == 2

    db.journal("c1", "open", {"s": "BTC"}, {"ok": 1}, True)
    j = db.journal_rows()
    assert j[0]["action"] == "open" and j[0]["ok"] == 1 and isinstance(j[0]["id"], int) and isinstance(j[0]["ts"], float)

    aid = db.add_alert("c1", "BTCUSDT", "price", ">", 100000, "n")
    assert db.alerts()[0]["value"] == 100000.0 and db.alerts(chat_id="c1")[0]["id"] == aid
    db.fire_alert(aid, repeat=False)
    assert db.alerts() == [] and db.alerts(active_only=False)[0]["last_fired"] > 0

    tid = db.add_task("c1", 60, "scan", first_run=time.time() - 1)
    assert [t["id"] for t in db.due_tasks()] == [tid] and db.tasks("c1")[0]["every_sec"] == 60
    db.bump_task(tid, 60)
    assert db.due_tasks() == []
    db.delete_task(tid)
    assert db.tasks() == []

    cid = db.add_confirmation("c1", "open_position", {"qty": 1}, "open 1")
    assert len(db.pending_confirmations("c1")) == 1
    assert db.take_confirmation(cid, "c1")["args"] == {"qty": 1}
    assert db.take_confirmation(cid, "c1") is None

    db.set_trailing("p1", "c1", "BTCUSDT", "LONG", 1.5)
    db.update_trailing_best("p1", 101.5)
    t = db.trailing()[0]
    assert t["best_price"] == 101.5 and t["callback_pct"] == 1.5 and t["activation_price"] is None
    db.set_trailing("p1", "c1", "BTCUSDT", "LONG", 2.0)
    assert len(db.trailing()) == 1 and db.trailing()[0]["callback_pct"] == 2.0
    db.stop_trailing("p1")
    assert db.trailing() == []

    db.set_note("a", "1"); db.set_note("a", "2"); db.set_note("b", "3")
    assert db.notes() == {"a": "2", "b": "3"}
    db.delete_note("a")
    assert db.notes() == {"b": "3"}


def test_settings_store_and_filesync_over_https(neon, monkeypatch, tmp_path):
    monkeypatch.setenv("DB_TRANSPORT", "https")
    from bitunix_agent.extensions.store import SettingsStore
    from bitunix_agent.storage.filesync import FileSync
    st = SettingsStore(str(tmp_path / "agent.db"))
    st.set("SCAN_TOP", "9"); st.set("SCAN_TOP", "10")
    assert st.get("scan_top") == "10" and st.all() == {"SCAN_TOP": "10"}
    st.set("SCAN_TOP", "")
    assert st.get("SCAN_TOP") is None and st.all() == {}

    data = tmp_path / "data"; (data / "skills").mkdir(parents=True)
    (data / "skills" / "a.md").write_text("skill A")
    fs = FileSync(str(tmp_path / "agent.db"), str(data))
    assert fs.enabled and fs.sync_once() == 1 and fs.sync_once() == 0
    (data / "skills" / "a.md").unlink()
    (data / "skills" / "b.md").write_text("skill B")
    assert fs.sync_once() == 2
    fresh = tmp_path / "fresh"
    assert FileSync(str(tmp_path / "agent.db"), str(fresh)).restore() == 1
    assert (fresh / "skills" / "b.md").read_text() == "skill B"


# ------------------------------------------------------------------------------------------- DB_TRANSPORT=auto
def test_auto_switches_to_https_when_tcp_blocked(neon, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(backend, "_tcp_probe", _tcp_blocked)
    with caplog.at_level(logging.INFO, logger="jrock.db"):
        c = backend.connect(str(tmp_path / "a.db"))
    assert isinstance(c, NeonHttpConn) and backend.STATUS["transport"] == "https" and backend.STATUS["error"] is None
    assert c.execute("SELECT ? AS x", (5,))[0]["x"] == "5"
    text = caplog.text
    assert "switching to Neon HTTPS" in text and "over https" in text
    assert "s3cretPW99" not in text and URL not in text
    assert backend.connect(str(tmp_path / "a.db")) is c  # shared, opened once
    assert backend.pg_active(str(tmp_path / "a.db"))


def test_auto_uses_tcp_when_it_works(neon, monkeypatch, tmp_path):
    class FakePg(backend.Conn):
        transport = "tcp"

        def __init__(self, url):
            self.url = url

    probes = []
    monkeypatch.setattr(backend, "_tcp_probe", lambda h, p, t: probes.append((h, p, t)))
    monkeypatch.setattr(backend, "PgConn", FakePg)
    monkeypatch.setenv("DB_CONNECT_TIMEOUT_SEC", "2.5")
    c = backend.connect(str(tmp_path / "a.db"))
    assert isinstance(c, FakePg) and backend.STATUS["transport"] == "tcp" and neon.calls == []
    assert probes == [("ep-test-sound-abc123-pooler.c-9.us-east-2.aws.neon.tech", 5432, 2.5)]


def test_tcp_mode_never_tries_https(neon, monkeypatch, tmp_path):
    monkeypatch.setenv("DB_TRANSPORT", "tcp")

    def boom(url):
        raise TimeoutError("timed out")
    monkeypatch.setattr(backend, "PgConn", boom)
    c = backend.connect(str(tmp_path / "a.db"))
    assert isinstance(c, SqliteConn) and neon.calls == [] and "fallback" in backend.STATUS["backend"]


def test_auto_non_neon_host_falls_back_to_sqlite(neon, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@db.example.com:5432/x")
    monkeypatch.setattr(backend, "_tcp_probe", _tcp_blocked)
    c = backend.connect(str(tmp_path / "a.db"))
    assert isinstance(c, SqliteConn) and neon.calls == []
    assert "not a Neon host" in backend.STATUS["error"]


def test_auto_both_fail_falls_back_to_sqlite_without_leaking(neon, monkeypatch, tmp_path):
    monkeypatch.setattr(backend, "_tcp_probe", _tcp_blocked)
    neon.fail = {API: [("connect",), ("connect",)], HOST_EP: [("status", 503), ("status", 503)]}
    monkeypatch.setattr(backend.time, "sleep", lambda s: None)
    c = backend.connect(str(tmp_path / "a.db"))
    assert isinstance(c, SqliteConn) and backend.STATUS["transport"] is None
    err = backend.STATUS["error"]
    assert "tcp" in err and "https" in err and "s3cretPW99" not in err and URL not in err
    assert [x["url"] for x in neon.calls] == [API, API, HOST_EP, HOST_EP]


def test_endpoint_fallback_and_forced_endpoint(neon, monkeypatch):
    neon.fail = {API: [("connect",), ("connect",)]}
    monkeypatch.setattr(backend.time, "sleep", lambda s: None)
    c = NeonHttpConn(URL)
    assert c.endpoint == HOST_EP
    monkeypatch.setenv("DB_HTTP_ENDPOINT", "https://proxy.example/sql")
    assert backend.neon_endpoints(URL) == ["https://proxy.example/sql"]


def test_auth_error_does_not_try_other_endpoint(neon):
    neon.fail = {API: [("status", 400)]}
    with pytest.raises(ConnectionError):
        NeonHttpConn(URL)
    assert [x["url"] for x in neon.calls] == [API]


def test_query_errors_raise_and_5xx_is_retried_once(neon, monkeypatch):
    monkeypatch.setattr(backend.time, "sleep", lambda s: None)
    c = NeonHttpConn(URL)
    with pytest.raises(NeonHTTPError) as e:
        c.execute("SELEC nonsense")
    assert e.value.status == 400
    neon.fail = {API: [("status", 503)]}
    assert c.execute("SELECT 2 AS two")[0]["two"] == 2
    neon.fail = {API: [("status", 503), ("status", 503)]}
    with pytest.raises(NeonHTTPError):
        c.execute("SELECT 2 AS two")


def test_db_transport_is_a_setting(monkeypatch):
    from bitunix_agent import tunables
    from bitunix_agent.extensions.store import KNOWN, NEEDS_RESTART
    assert tunables.text("DB_TRANSPORT") == "auto"
    monkeypatch.setenv("DB_TRANSPORT", "HTTPS")
    assert tunables.text("DB_TRANSPORT") == "https"
    monkeypatch.setenv("DB_TRANSPORT", "carrier-pigeon")
    assert tunables.text("DB_TRANSPORT") == "auto"
    assert tunables.num("DB_CONNECT_TIMEOUT_SEC") == 5 and tunables.num("DB_TIMEOUT_SEC") == 30
    for k in ("DB_TRANSPORT", "DB_CONNECT_TIMEOUT_SEC", "DB_TIMEOUT_SEC", "DB_HTTP_ENDPOINT"):
        assert k in KNOWN and k in NEEDS_RESTART
