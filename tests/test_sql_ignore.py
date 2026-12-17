"""Conflict handling must be atomic and valid on both supported backends."""

import pytest

from bitunix_agent.finance.ledger import FinanceStore
from bitunix_agent.storage.backend import SqliteConn, translate


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT OR IGNORE INTO fin_tags(name, created) VALUES (?,?)",
        "insert or ignore into fin_tags(name, created) values (?,?);",
        "  INSERT OR IGNORE INTO fin_tags(name, created) VALUES (?,?);  ",
    ],
)
def test_ignore_translation_is_postgres_compatible(sql):
    statements = translate(sql)
    assert len(statements) == 1
    statement = statements[0]
    assert "OR IGNORE" not in statement.upper()
    assert statement.endswith(" ON CONFLICT DO NOTHING")
    assert "?" not in statement
    assert "; ON CONFLICT" not in statement
    assert statement.count("%s") == 2


def test_sqlite_ignore_does_not_replace_existing_rows():
    conn = SqliteConn(":memory:")
    try:
        conn.execute("CREATE TABLE example (id TEXT PRIMARY KEY, value TEXT)")
        sql = "INSERT OR IGNORE INTO example VALUES (?,?)"
        conn.execute(sql, ("same", "first"))
        conn.execute(sql, ("same", "second"))
        assert dict(conn.execute("SELECT * FROM example")[0]) == {"id": "same", "value": "first"}
        store = FinanceStore(":memory:")
        try:
            tx = store.add_transaction(amount="1.25", direction="out", tags=["demo", "demo"])
            assert tx["tags"] == ["demo"]
            assert store.trial_balance("all")["difference_cents"] == 0
        finally:
            store.conn.conn.close()
    finally:
        conn.conn.close()
