"""Real PostgreSQL regressions in a throwaway schema; never use production URLs."""

import os
import uuid

import pytest

from bitunix_agent.finance.ledger import FinanceStore
from bitunix_agent.storage.backend import PgConn

pytestmark = pytest.mark.postgres


@pytest.fixture
def pg_conn():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_DATABASE_URL to a disposable PostgreSQL database")
    conn = PgConn(url)
    schema = "review_test_" + uuid.uuid4().hex
    conn.execute(f'CREATE SCHEMA "{schema}"')
    conn.execute(f'SET search_path TO "{schema}"')
    try:
        yield conn
    finally:
        # Only the schema generated above is removed; no existing schema is touched.
        try:
            conn.execute("SET search_path TO public")
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        finally:
            conn.conn.close()


def test_finance_bootstrap_and_repeated_tags_on_postgres(pg_conn):
    store = FinanceStore("unused", conn=pg_conn)
    assert store.get_account("cash", by_name=False)
    assert pg_conn.execute("SELECT name FROM fin_tags WHERE name=?", ("initial",)) == [{"name": "initial"}]
    FinanceStore("unused", conn=pg_conn)  # restart: no duplicated defaults
    tx = store.add_transaction(date="2026-03-15", amount="1.25", direction="out", tags=["demo", "demo"])
    assert tx["amount_cents"] == 125
    assert tx["tags"] == ["demo"]
    assert store.trial_balance("all")["difference_cents"] == 0


def test_ignore_conflict_retains_original_value_on_postgres(pg_conn):
    pg_conn.execute("CREATE TABLE unique_example (id TEXT PRIMARY KEY, value TEXT)")
    query = "INSERT OR IGNORE INTO unique_example(id, value) VALUES (?,?);"
    pg_conn.execute(query, ("same", "first"))
    pg_conn.execute(query, ("same", "second"))
    assert pg_conn.execute("SELECT value FROM unique_example") == [{"value": "first"}]
