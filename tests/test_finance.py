"""Finance ledger, budgets, analysis and agent-tool tests (all offline, in-memory SQLite)."""
import asyncio
from decimal import Decimal

import pytest

from bitunix_agent.finance import analysis as A
from bitunix_agent.finance.ledger import FinanceError, FinanceStore
from bitunix_agent.finance.money import (from_cents, money, parse_date, period_for, to_cents)
from bitunix_agent.finance.tools import FinanceTools, build_finance_tools

TODAY = "2026-03-15"


def store():
    return FinanceStore(":memory:")


def add(s, **kw):
    kw.setdefault("date", TODAY)
    return s.add_transaction(**kw)


# ---------------------------------------------------------------------- money & periods
def test_money_rounds_and_formats_without_float_drift():
    assert to_cents("1,250.505") == 125051
    assert from_cents(125051) == Decimal("1250.51")
    assert from_cents(125051) * 100 == to_cents("1250.51")
    assert money(125051, "USD") == "1,250.51 USD"
    assert money(-500) == "-5.00"
    for bad in ("abc", "NaN", float("inf")):
        pytest.raises(ValueError, lambda: to_cents(bad))


def test_periods_resolve_and_roll_over():
    assert parse_date("15/03/2026") == TODAY
    assert parse_date("") == parse_date(None)
    p = period_for("month", as_of=TODAY)
    assert p.start == "2026-03-01" and p.end == "2026-04-01"
    assert period_for("last_month", as_of=TODAY).label == "2026-02"
    assert period_for("quarter", as_of=TODAY).label == "2026-Q1"
    assert period_for("next_month", as_of=TODAY).label == "2026-04"
    assert period_for("last_year", as_of=TODAY).label == "2025"
    assert period_for("2026-02").start == "2026-02-01"
    prev = period_for("month", as_of=TODAY).prev()
    assert prev.start == "2026-02-01" and prev.end == "2026-03-01"
    with pytest.raises(ValueError):
        period_for("banana")


# ---------------------------------------------------------------------- ledger
def test_double_entry_always_balances_and_net_worth_follows():
    s = store()
    add(s, amount="1200.50", direction="in", category="sales", description="Invoice 1")
    add(s, amount="400", direction="out", category="rent", description="March rent")
    add(s, amount="99.99", direction="out", category="software", description="SaaS", account="credit-card")
    tb = s.trial_balance("month", start="2026-03-01", end="2026-04-01")
    assert tb["balanced"] and tb["difference_cents"] == 0
    summ = s.summary("month", start="2026-03-01", end="2026-04-01")
    assert summ["income"] == 1200.5 and summ["expenses"] == 499.99
    assert summ["net"] == 700.51
    nw = s.net_worth()
    # bank 1200.50 - 400 cash out = 800.50 assets; credit card 99.99 owed; net = 700.51
    assert nw["assets"] == 800.5 and nw["liabilities"] == 99.99
    assert nw["net_worth"] == 700.51


def test_reversal_keeps_audit_trail_and_voids_the_amount():
    s = store()
    t = add(s, amount="80", direction="out", category="travel", description="taxi")
    rev = s.reverse_transaction(t["id"], reason="duplicate")
    assert rev["reverses_id"] == t["id"] and rev["direction"] == "in"
    assert s.summary("month", start="2026-03-01", end="2026-04-01")["expenses"] == 0
    assert [e["action"] for e in s.audit_log()][:2] == ["reverse_transaction", "add_transaction"]
    s.reverse_transaction(t["id"]) if False else None
    with pytest.raises(FinanceError):
        s.reverse_transaction(t["id"])
    # the original row is still in the database, marked void
    assert s.get_transaction(t["id"])["status"] == "void"


def test_edit_reverses_then_reposts_and_rejects_bad_input():
    s = store()
    t = add(s, amount="100", direction="out", category="marketing")
    fixed = s.update_transaction(t["id"], amount="90", category="marketing")
    assert fixed["amount"] == 90.0 and fixed["id"] != t["id"]
    assert s.summary("month", start="2026-03-01", end="2026-04-01")["expenses"] == 90.0
    with pytest.raises(FinanceError):
        s.update_transaction(t["id"], amount=1)  # already void
    with pytest.raises(FinanceError):
        add(s, amount="-5", direction="out", category="marketing")
    with pytest.raises(FinanceError):
        add(s, amount=5, direction="sideways", category="x")


def test_category_maps_onto_existing_chart_of_accounts():
    s = store()
    t = add(s, amount="50", direction="out", category="software")
    ids = {l["account_id"] for l in t["lines"]}
    assert "expense-software" in ids and "software" not in ids  # no duplicate account created
    assert len([a for a in s.account_list() if a["type"] == "expense"]) == len(
        [a for a in s.account_list() if a["type"] == "expense" and a["id"].startswith("expense-")])


def test_list_transactions_filters_and_totals():
    s = store()
    add(s, date="2026-03-02", amount="10", direction="out", category="software", description="GitHub")
    add(s, date="2026-03-03", amount="20", direction="out", category="travel", description="Uber")
    add(s, date="2026-02-03", amount="30", direction="out", category="travel", description="February flight")
    rows = s.list_transactions(period="2026-03", category="travel")
    assert len(rows) == 1 and rows[0]["description"] == "Uber"
    assert len(s.list_transactions(q="github")) == 1
    assert len(s.list_transactions(period="month", as_of=TODAY, start="2026-03-01", end="2026-04-01")) == 2
    assert len(s.list_transactions(period="last_month", as_of=TODAY)) == 1


# ---------------------------------------------------------------------- budgets
def test_budget_status_on_track_at_risk_over_and_rollover():
    s = store()
    s.set_budget("rent", 400)
    s.set_budget("software", 100, rollover=True)
    s.set_budget("travel", 50)
    s.set_budget("utilities", 100)
    add(s, date="2026-03-05", amount="400", direction="out", category="rent")
    add(s, date="2026-03-05", amount="85", direction="out", category="software")
    add(s, date="2026-03-05", amount="60", direction="out", category="travel")
    add(s, date="2026-03-05", amount="85", direction="out", category="utilities")
    rows = {b["category"]: b for b in s.budget_status("2026-03")}
    # exactly at the limit counts as over budget: nothing is left to spend
    assert rows["rent"]["status"] == "over budget" and rows["rent"]["pct_used"] == 100.0
    assert rows["rent"]["remaining"] == 0.0
    # 85% used and still under the limit is "at risk"
    assert rows["utilities"]["status"] == "at risk" and rows["utilities"]["pct_used"] == 85.0
    assert rows["travel"]["status"] == "over budget" and rows["travel"]["variance"] == 10.0
    # no February spending yet -> the whole February allowance (100) is unused and carries into March
    assert rows["software"]["carryover"] == 100.0
    assert rows["software"]["effective_limit"] == 200.0
    assert rows["software"]["remaining"] == 115.0 and rows["software"]["status"] == "on track"
    # February actually spent 10 -> only 90 unused carries into March
    add(s, date="2026-02-10", amount="10", direction="out", category="software")
    feb = {b["category"]: b for b in s.budget_status("2026-02")}["software"]
    mar = {b["category"]: b for b in s.budget_status("2026-03")}["software"]
    assert feb["spent"] == 10.0 and feb["limit"] == 100.0
    assert mar["carryover"] == 90.0 and mar["effective_limit"] == 190.0
    assert mar["spent"] == 85.0 and mar["remaining"] == 105.0 and mar["status"] == "on track"
    with pytest.raises(FinanceError):
        s.set_budget("rent", 10, period="weekly")


def test_unbudgeted_spend_is_called_out():
    s = store()
    s.set_budget("rent", 500)
    add(s, amount="100", direction="out", category="rent")
    add(s, amount="30", direction="out", category="shipping")
    unb = s.unbudgeted_spend("2026-03")
    assert unb["total"] == 30.0 and unb["items"][0]["category"] == "shipping"


# ---------------------------------------------------------------------- recurring
def test_recurring_posts_due_items_once_and_advances_date():
    s = store()
    r = s.add_recurring("Rent", 1200, "out", frequency="monthly", category="rent", next_date="2026-03-01")
    s.add_recurring("Salary", 5000, "in", frequency="monthly", category="sales", next_date="2026-03-25")
    posted = s.post_recurring(as_of="2026-03-15")
    assert len(posted) == 1 and posted[0]["description"] == "Rent"
    assert s.get_recurring(r["id"])["next_date"] == "2026-04-01"
    assert s.post_recurring(as_of="2026-03-15") == []  # not posted twice
    assert len(s.post_recurring(as_of="2026-03-25")) == 1
    upcoming = s.upcoming_recurring(30, as_of="2026-03-15")
    assert [u["name"] for u in upcoming] == ["Rent"] and upcoming[0]["due"] == "2026-04-01"


# ---------------------------------------------------------------------- analysis
def seed_year(s):
    """Twelve months of 2025 plus January-March 2026, so month-over-month and 6-month windows have data."""
    for m in range(1, 13):
        add(s, date=f"2025-{m:02d}-01", amount=5000, direction="in", category="sales")
        add(s, date=f"2025-{m:02d}-02", amount=1200, direction="out", category="rent")
        add(s, date=f"2025-{m:02d}-03", amount=300 + m * 10, direction="out", category="marketing")
    for m in (1, 2):
        add(s, date=f"2026-{m:02d}-01", amount=5000, direction="in", category="sales")
        add(s, date=f"2026-{m:02d}-02", amount=1200, direction="out", category="rent")
        add(s, date=f"2026-{m:02d}-03", amount=420, direction="out", category="marketing")
    s.add_transaction(date="2026-03-05", amount=3000, direction="in", category="sales")
    s.add_transaction(date="2026-03-06", amount=1200, direction="out", category="rent")
    s.add_transaction(date="2026-03-07", amount=500, direction="out", category="marketing")


def test_trend_forecast_runway_and_comparison():
    s = store()
    seed_year(s)
    t = A.trend(s, months=12, as_of=TODAY)
    assert t["months"][-1]["month"] == "2026-03"
    assert t["avg_expenses"] > 0 and t["trend"] in ("rising", "falling", "flat")
    f = A.forecast(s, months_ahead=3, months_history=6, as_of=TODAY)
    assert len(f["projection"]) == 3 and f["projection"][0]["net"] == round(f["avg_income"] - f["avg_expenses"], 2)
    assert f["projection"][0]["low"] <= f["projection"][0]["cumulative_cash"] <= f["projection"][0]["high"]
    cmp = A.period_comparison(s, "month", as_of=TODAY)
    assert cmp["expenses"]["change"] == round(500 - 420, 2)
    r = A.runway(s, as_of=TODAY)
    assert r["healthy"] is True and r["months_of_runway"] is None


def test_runway_counts_months_of_cash_when_burning():
    s = store()
    add(s, date="2026-03-01", amount=1000, direction="out", category="rent")
    add(s, date="2026-03-01", amount=100, direction="in", category="sales")
    r = A.runway(s, as_of=TODAY)
    # with only the current month on record the burn comes from its run-rate, not a 0 average
    assert r["avg_monthly_net"] < 0 and r["avg_monthly_burn"] > 0
    assert r["months_of_runway"] == 0.0 and r["healthy"] is False  # cash is already negative
    # once a complete month exists, runway = cash / monthly burn
    s.add_transaction(date="2026-02-01", amount=1000, direction="out", category="rent")
    s.add_transaction(date="2026-02-01", amount=700, direction="in", category="sales")
    add(s, date="2026-03-01", amount=3000, direction="in", category="sales")
    r = A.runway(s, as_of=TODAY)
    assert r["avg_monthly_burn"] == 300.0
    assert r["months_of_runway"] == round(r["cash"] / 300.0, 1)
    assert r["healthy"] is False


def test_what_if_and_insights_flag_over_budget_and_unbudgeted():
    s = store()
    seed_year(s)
    s.set_budget("marketing", 300)
    s.set_budget("rent", 1200)
    add(s, amount="45", direction="out", category="shipping")
    wi = A.what_if(s, {"marketing": "+20%", "income": "+10%"})
    assert wi["scenario"]["net"] == round(wi["base"]["net"] + wi["income_delta"] - wi["expense_delta"], 2)
    kinds = {i["kind"] for i in A.insights(s, as_of=TODAY)}
    assert "over_budget" in kinds and "unbudgeted" in kinds
    sc = A.scorecard(s, as_of=TODAY)
    # rent was spent right up to its limit -> over (nothing left); marketing is beyond its limit
    assert sc["budgets_over"] == ["marketing", "rent"] and sc["income"] == 3000


# ---------------------------------------------------------------------- agent tools
def test_finance_tools_round_trip_and_error_handling():
    tools = build_finance_tools(finance_store=store())
    run = lambda name, **a: asyncio.run(tools[name].fn(None, **a))
    assert run("add_transaction", amount=100, direction="out", category="marketing", description="ads")["ok"]
    assert run("add_transaction", amount=500, direction="in", category="sales")["ok"]
    assert run("finance_set_budget", category="marketing", limit=80)["ok"]
    over = run("finance_budget_status")
    assert over["over_budget"] == ["marketing"]
    ov = run("finance_overview")
    assert ov["scorecard"]["net"] == 400.0 and ov["insights"]
    bad = run("finance_summary", period="nonsense")
    assert bad["ok"] is False and bad["detail"]
    bad = run("add_transaction", amount=-1, direction="out")
    assert bad["ok"] is False and "greater than zero" in bad["detail"]
    assert run("finance_what_if", changes={"marketing": "+50%"})["ok"]
    assert run("finance_trial_balance")["balanced"] is True
    csv = run("finance_export_csv", what="budgets")
    assert csv["ok"] and "marketing" in csv["csv"]


def test_bulk_import_keeps_good_rows_and_reports_bad_ones():
    ft = FinanceTools(":memory:")
    res = ft.add_transactions_bulk([
        {"date": "2026-03-01", "amount": 10, "direction": "out", "category": "software"},
        {"date": "2026-03-01", "amount": "bad", "direction": "out", "category": "software"},
        {"date": "2026-03-02", "amount": 20, "direction": "in", "category": "sales"},
    ])
    assert res["ok"] and res["saved"] == 2 and len(res["failed"]) == 1 and res["failed"][0]["row"] == 1


# ---------------------------------------------------------------------- console output
def test_cli_dashboard_and_reports_render_numbers():
    from bitunix_agent.finance import cli
    s = store()
    seed_year(s)
    s.set_budget("marketing", 300)
    add(s, amount="350", direction="out", category="marketing")
    text = cli.dashboard(s, "2026-03")
    assert "FINANCE DASHBOARD  2026-03" in text
    assert "marketing" in text and "over budget" in text
    assert "RUNWAY" in text and "WATCH OUT FOR" in text
    assert " NaN" not in text and " None" not in text
    # a non-month period still works and simply omits the monthly budget table
    q = cli.dashboard(s, "2026-Q1")
    assert "2026-Q1" in q and "BUDGETS" not in q
    assert '"income_cents"' in cli.report(s, "summary", "2026-03")
    assert "category,spent" in cli.report(s, "budgets", "2026-03") or "marketing" in cli.report(s, "budgets", "2026-03")
    assert "tx_" in cli.report(s, "csv", "2026-03")
    with pytest.raises(ValueError):
        cli.report(s, "nonsense")


# ---------------------------------------------------------------------- HTTP API
def test_http_finance_routes_round_trip():
    from starlette.testclient import TestClient
    from bitunix_agent.agent.core import Agent
    from bitunix_agent.config import Settings
    from bitunix_agent.interfaces.http_api import build_app
    a = Agent(Settings(db_path=":memory:", api_token="tok", llm_api_key=""))
    H = {"Authorization": "Bearer tok"}
    today = __import__("datetime").date.today().isoformat()
    with TestClient(build_app(a)) as c:
        assert c.get("/v1/finance/overview").status_code == 401
        assert c.post("/v1/finance/transactions", json={"date": today, "amount": 250, "direction": "out",
                                                        "category": "marketing"}, headers=H).json()["ok"]
        assert c.post("/v1/finance/transactions", json={"date": today, "amount": 900, "direction": "in",
                                                        "category": "sales"}, headers=H).json()["ok"]
        assert c.post("/v1/finance/budgets", json={"category": "marketing", "limit": 200}, headers=H).json()["ok"]
        ov = c.get("/v1/finance/overview", headers=H).json()
        assert ov["scorecard"]["expenses"] == 250.0 and ov["scorecard"]["budgets_over"] == ["marketing"]
        assert c.get("/v1/finance/summary", params={"period": "month"}, headers=H).json()["income_cents"] == 90000
        assert len(c.get("/v1/finance/transactions", headers=H).json()) == 2
        assert c.get("/v1/finance/budgets", headers=H).json()["budgets"][0]["category"] == "marketing"
        cats = c.get("/v1/finance/categories", headers=H).json()
        assert any(a["name"] == "Bank account" for a in cats["accounts"]) and "marketing" in cats["budgets"]
        bad = c.get("/v1/finance/summary", params={"period": "bananas"}, headers=H)
        assert bad.status_code in (400, 422) or bad.json().get("ok") is False
        assert c.get("/v1/finance/trend", headers=H).status_code == 200
        assert c.get("/v1/finance/forecast", headers=H).status_code == 200
        td = c.get("/v1/tools", headers=H).json()
        assert any(t["name"] == "add_transaction" for t in td) or any(t.get("name") == "add_transaction" for t in td.values())
