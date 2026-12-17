"""Finance tools for the agent: record, see, budget, forecast, reconcile.

Every tool returns JSON-serialisable data; the model turns it into a short answer. Money is
returned in whole currency units (e.g. 1250.5) and the internal cents are only used for
arithmetic, so the model never has to deal with rounding.
"""
from __future__ import annotations

from typing import Any

from .analysis import (burn, forecast, insights, period_comparison, runway, scorecard, trend,
                       what_if)
from .ledger import FinanceStore
from .money import period_for, today

S = {"type": "string"}
N = {"type": "number"}
I = {"type": "integer"}
B = {"type": "boolean"}
A = {"type": "array", "items": {"type": "string"}, "description": "list of strings"}


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, **({"required": required} if required else {})}


class FinanceTools:
    """Holds the store; the tool functions are thin wrappers that convert inputs and catch errors."""

    def __init__(self, db_path: str | FinanceStore = "data/agent.db"):
        self.store = db_path if isinstance(db_path, FinanceStore) else FinanceStore(db_path or "data/agent.db")

    # helpers ------------------------------------------------------------
    def _p(self, **kw):
        try:
            return period_for(kw.get("period"), kw.get("start"), kw.get("end"), as_of=kw.get("as_of"))
        except ValueError as e:
            return {"ok": False, "error": "bad_period", "detail": str(e),
                    "next_step": "Use one of the period keywords in finance_categories, or explicit start/end YYYY-MM-DD."}

    def _ok(self, data: Any) -> dict:
        return {"ok": True, **data} if isinstance(data, dict) else {"ok": True, "result": data}

    @staticmethod
    def err(e: Exception) -> dict:
        return {"ok": False, "error": type(e).__name__, "detail": str(e),
                "next_step": "Correct the arguments and try again."}

    # ================================================================ catalog
    def finance_overview(self, **a) -> dict:
        """One call that answers 'how are we doing': score, budget, cash, insights."""
        s = self.store
        return self._ok({
            "today": today(),
            "scorecard": scorecard(s),
            "budgets": s.budget_status(a.get("month") or None, as_of=a.get("as_of")),
            "insights": insights(s, as_of=a.get("as_of")),
            "cash_position": s.cash_position(as_of=a.get("as_of")),
            "net_worth": {k: v for k, v in s.net_worth(as_of=a.get("as_of")).items() if k != "accounts"},
            "upcoming": s.upcoming_recurring(days=30, as_of=a.get("as_of")),
            "goals": s.goals(),
            "unbudgeted": s.unbudgeted_spend(as_of=a.get("as_of")),
        })

    def finance_categories(self, **a) -> dict:
        """List what the ledger actually uses: categories, accounts, tags."""
        s = self.store
        cats = {r["category"]: r["n"] for r in s._all(
            "SELECT category, COUNT(*) n FROM fin_transactions WHERE status='posted' GROUP BY category")}
        tags = [r["name"] for r in s._all("SELECT name FROM fin_tags ORDER BY name")]
        return self._ok({
            "categories": [{"name": k, "transactions": v} for k, v in sorted(cats.items())],
            "budgeted": [b["category"] for b in s.budgets()],
            "accounts": [{"id": x["id"], "name": x["name"], "type": x["type"],
                          "balance": s.account_balance(x["id"])["balance"]} for x in s.account_list()],
            "tags": tags,
            "periods": ["today", "week", "last_week", "month", "last_month", "quarter", "last_quarter",
                        "year", "last_year", "ytd", "last_7d", "last_30d", "last_90d", "all",
                        "next_month", "next_quarter", "next_year", "YYYY-MM", "YYYY-Qn"],
        })

    # ================================================================ transactions
    def add_transaction(self, date: str | None = None, amount: float | str | None = None,
                        direction: str | None = None, category: str | None = None,
                        description: str = "", account: str | None = None,
                        counterparty: str = "", tags: list[str] | None = None,
                        status: str = "posted", ref: str | None = None, **a) -> dict:
        t = self.store.add_transaction(date=date, amount=amount, direction=direction, category=category,
                                       description=description, account=account, counterparty=counterparty,
                                       tags=tags, status=status, ref=ref or "", actor="agent")
        return self._ok({"transaction": t,
                         "note": "recorded. Use finance_overview or finance_budget_status to see the impact."})

    def add_transactions_bulk(self, transactions: list[dict] | None = None, **a) -> dict:
        """Import several rows in one call (bank statement lines, receipts)."""
        rows = transactions or []
        if not rows:
            return {"ok": False, "error": "no_transactions", "detail": "pass transactions: [{date, amount, direction, category, description, account}]"}
        saved, failed = [], []
        for i, row in enumerate(rows):
            try:
                t = self.store.add_transaction(date=row.get("date"), amount=row.get("amount"),
                                               direction=row.get("direction"), category=row.get("category"),
                                               description=row.get("description", ""), account=row.get("account"),
                                               counterparty=row.get("counterparty", ""), tags=row.get("tags"),
                                               status=row.get("status", "posted"), source="import", actor="agent")
                saved.append(t["id"])
            except Exception as e:  # report the bad row, keep the rest
                failed.append({"row": i, "error": str(e), "data": row})
        return self._ok({"saved": len(saved), "failed": failed, "saved_ids": saved})

    def finance_reverse_transaction(self, tx_id: str, reason: str = "", **a) -> dict:
        new = self.store.reverse_transaction(tx_id, reason=reason or "")
        return self._ok({"reversal": new, "note": f"{tx_id} voided; reversal entry {new['id']} keeps the audit trail"})

    def finance_edit_transaction(self, tx_id: str, date: str | None = None, amount: float | None = None,
                                 direction: str | None = None, category: str | None = None,
                                 description: str | None = None, account: str | None = None,
                                 counterparty: str | None = None, tags: list[str] | None = None, **a) -> dict:
        fields = {k: v for k, v in dict(date=date, amount=amount, direction=direction, category=category,
                                        description=description, account=account, counterparty=counterparty,
                                        tags=tags).items() if v is not None}
        new = self.store.update_transaction(tx_id, **fields)
        return self._ok({"transaction": new, "note": "old entry reversed, corrected entry posted"})

    def finance_list_transactions(self, period: str | None = None, start: str | None = None, end: str | None = None,
                                  category: str | None = None, account: str | None = None,
                                  direction: str | None = None, status: str | None = None,
                                  q: str | None = None, tag: str | None = None, limit: int = 50, **a) -> dict:
        p = self._p(period=period, start=start, end=end)
        if isinstance(p, dict):
            return p
        rows = self.store.list_transactions(period=period, start=start, end=end, category=category,
                                            account=account, direction=direction, status=status, q=q, tag=tag,
                                            limit=limit)
        total = sum(r["amount_cents"] for r in rows if r["direction"] == "in")
        out = sum(r["amount_cents"] for r in rows if r["direction"] == "out")
        return self._ok({"period": p.as_dict(), "transactions": rows, "count": len(rows),
                         "total_in": total / 100, "total_out": out / 100})

    # ================================================================ reports
    def finance_summary(self, period: str = "month", start: str | None = None, end: str | None = None,
                        include_pending: bool = False, **a) -> dict:
        p = self._p(period=period, start=start, end=end)
        if isinstance(p, dict):
            return p
        return self._ok(self.store.summary(period=period, start=start, end=end, include_pending=include_pending))

    def finance_compare(self, period: str = "month", as_of: str | None = None, **a) -> dict:
        p = self._p(period=period, as_of=as_of)
        if isinstance(p, dict):
            return p
        return self._ok(period_comparison(self.store, period=period, as_of=as_of))

    def finance_trend(self, months: int = 12, as_of: str | None = None, **a) -> dict:
        return self._ok(trend(self.store, months=int(months or 12), as_of=as_of))

    def finance_forecast(self, months: int = 3, history_months: int = 6, as_of: str | None = None, **a) -> dict:
        return self._ok(forecast(self.store, months_ahead=int(months or 3), months_history=int(history_months or 6), as_of=as_of))

    def finance_runway(self, as_of: str | None = None, **a) -> dict:
        return self._ok(runway(self.store, as_of=as_of))

    def finance_burn(self, months: int = 3, **a) -> dict:
        return self._ok(burn(self.store, months=int(months or 3)))

    def finance_what_if(self, changes: dict | None = None, as_of: str | None = None, **a) -> dict:
        if not isinstance(changes, dict) or not changes:
            return {"ok": False, "error": "no_changes", "detail": 'pass changes like {"marketing": "+20%", "income": +500}',
                    "next_step": "Describe the change as a map of category -> amount or percent string."}
        return self._ok(what_if(self.store, changes=changes, as_of=as_of))

    def finance_insights(self, as_of: str | None = None, **a) -> dict:
        return self._ok({"insights": insights(self.store, as_of=as_of), "scorecard": scorecard(self.store, as_of=as_of)})

    def finance_trial_balance(self, period: str | None = None, **a) -> dict:
        return self._ok(self.store.trial_balance(period=period))

    def finance_net_worth(self, as_of: str | None = None, **a) -> dict:
        return self._ok(self.store.net_worth(as_of=as_of))

    def finance_cash_position(self, as_of: str | None = None, **a) -> dict:
        return self._ok(self.store.cash_position(as_of=as_of))

    # ================================================================ budgets
    def finance_set_budget(self, category: str, limit: float, rollover: bool = False,
                           note: str = "", **a) -> dict:
        b = self.store.set_budget(category, limit, rollover=rollover, note=note)
        return self._ok({"budget": b, "note": "budget is per month; anything above 100% usage shows as over budget"})

    def finance_delete_budget(self, category: str, **a) -> dict:
        if not self.store.delete_budget(category):
            return {"ok": False, "error": "not_found", "detail": f"no budget for {category!r}"}
        return self._ok({"deleted": category})

    def finance_budget_status(self, month: str | None = None, threshold: float | None = None, **a) -> dict:
        rows = self.store.budget_status(month)
        if threshold is not None:
            rows = [r for r in rows if r["pct_used"] is not None and r["pct_used"] >= threshold]
        total_limit = sum(r["effective_cents"] for r in rows)
        total_spent = sum(r["spent_cents"] for r in rows)
        return self._ok({"budgets": rows, "total_limit": total_limit / 100, "total_spent": total_spent / 100,
                         "total_remaining": (total_limit - total_spent) / 100,
                         "over_budget": [r["category"] for r in rows if r["status"] == "over budget"],
                         "unbudgeted": self.store.unbudgeted_spend(month)})

    # ================================================================ recurring & goals
    def finance_add_recurring(self, name: str, amount: float, direction: str, frequency: str = "monthly",
                              category: str | None = None, account: str | None = None,
                              next_date: str | None = None, **a) -> dict:
        r = self.store.add_recurring(name=name, amount=amount, direction=direction, frequency=frequency,
                                     category=category, account=account, next_date=next_date)
        return self._ok({"recurring": r})

    def finance_list_recurring(self, **a) -> dict:
        return self._ok({"recurring": self.store.recurring_list(),
                         "upcoming_30d": self.store.upcoming_recurring(30)})

    def finance_post_recurring(self, as_of: str | None = None, **a) -> dict:
        posted = self.store.post_recurring(as_of=as_of)
        return self._ok({"posted": len(posted), "transactions": posted})

    def finance_add_goal(self, name: str, target: float, target_date: str | None = None,
                         account: str | None = None, **a) -> dict:
        return self._ok({"goal": self.store.add_goal(name=name, target=target, target_date=target_date, account=account)})

    # ================================================================ export / audit
    def finance_export_csv(self, what: str = "transactions", period: str | None = "month", **a) -> dict:
        if what not in ("transactions", "budgets", "summary"):
            return {"ok": False, "error": "bad_export", "detail": "what must be transactions, budgets or summary"}
        csv_text = self.store.export_csv(what=what, period=period)
        return self._ok({"what": what, "rows": len(csv_text.strip().splitlines()) - 1, "csv": csv_text})

    def finance_audit_log(self, limit: int = 30, **a) -> dict:
        return self._ok({"entries": self.store.audit_log(int(limit or 30))})


# ---------------------------------------------------------------------- registration
def build_finance_tools(db_path: str | None = None, finance_store: Any = None) -> "dict[str, Any]":
    """Return {name: Tool} for the agent registry. The Agent passes its shared FinanceStore."""
    from ..agent.tools import Tool

    ft = FinanceTools(finance_store or db_path or "data/agent.db")
    tools: dict[str, Tool] = {}

    def add(name, fn, desc, props=None, required=None, mutating=False):
        def run(ctx, **args):
            try:
                return fn(**args)
            except Exception as e:  # never crash the conversation; give the model something actionable
                return ft.err(e)
        async def arun(ctx, **args):
            return run(ctx, **args)
        tools[name] = Tool(name, desc, _obj(props or {}, required), arun, mutating)

    period_p = {"period": {"type": "string", "description": "month, last_month, quarter, year, ytd, week, last_30d, today, YYYY-MM, YYYY-Q1..Q4, or 'next_month'"},
                "start": {"type": "string", "description": "YYYY-MM-DD (overrides period)"},
                "end": {"type": "string", "description": "YYYY-MM-DD, exclusive"}}

    add("finance_overview", ft.finance_overview,
        "Financial control panel in one call: month scorecard (income, expenses, net, savings rate), budget status "
        "with over-budget flags, cash position, net worth, insights (overspend, rising categories, unbudgeted spend, "
        "runway), upcoming recurring items and goals. Use this first for any 'how are our finances' question.",
        {"month": S, "as_of": S})

    add("finance_categories", ft.finance_categories,
        "List categories, accounts (with balances), tags and accepted period keywords. Use before adding a "
        "transaction when unsure what a category is called.")

    add("add_transaction", ft.add_transaction,
        "Record money in or out (income, expense, refund). amount is positive; direction is 'in' or 'out'. "
        "category is the budget label (rent, payroll, marketing, sales...); account is where the money sits "
        "(cash, bank, credit-card; default bank for in, cash for out). status posted|pending.",
        {"date": {"type": "string", "description": "YYYY-MM-DD; default today"},
         "amount": {"type": "number", "description": "positive amount"},
         "direction": {"type": "string", "enum": ["in", "out"]},
         "category": S, "description": S, "account": S, "counterparty": S, "tags": A,
         "status": {"type": "string", "enum": ["posted", "pending"]}, "ref": S},
        ["amount", "direction"], mutating=True)

    add("add_transactions_bulk", ft.add_transactions_bulk,
        "Import several transactions at once (bank statement or receipt list). Each item: {date, amount, direction, "
        "category, description, account, counterparty, tags}. Bad rows are reported and skipped, good rows are saved.",
        {"transactions": {"type": "array", "items": {"type": "object", "description": "one transaction row"}}},
        ["transactions"], mutating=True)

    add("finance_list_transactions", ft.finance_list_transactions,
        "Search and list transactions: filter by period/start/end, category, account, direction (in/out), status, "
        "free-text q, tag, limit. Returns running totals for the filtered set.",
        {**period_p, "category": S, "account": S, "direction": {"type": "string", "enum": ["in", "out"]},
         "status": {"type": "string", "enum": ["posted", "pending", "void"]}, "q": S, "tag": S, "limit": I})

    add("finance_reverse_transaction", ft.finance_reverse_transaction,
        "Void a mistaken transaction by posting an equal opposite entry. The original stays in the log. "
        "This is the correct way to fix an error; never edit amounts silently.",
        {"tx_id": S, "reason": S}, ["tx_id"], mutating=True)

    add("finance_edit_transaction", ft.finance_edit_transaction,
        "Correct a transaction: the original is reversed and a corrected copy is posted (full audit trail). "
        "Pass only the fields that change.",
        {"tx_id": S, "date": S, "amount": N, "direction": {"type": "string", "enum": ["in", "out"]},
         "category": S, "description": S, "account": S, "counterparty": S, "tags": A}, ["tx_id"], mutating=True)

    add("finance_summary", ft.finance_summary,
        "Profit-and-loss style summary for a period: income, expenses, net, savings rate, breakdown by category, "
        "transaction count. include_pending=true adds pending items.",
        {**period_p, "include_pending": B})

    add("finance_compare", ft.finance_compare,
        "This period vs the previous one: income/expense/net change and per-category change with percentages.",
        {"period": S, "as_of": S})

    add("finance_trend", ft.finance_trend,
        "Month-by-month income, expense, net for the last N months, with averages, volatility and whether "
        "spending is rising, falling or flat.",
        {"months": I, "as_of": S})

    add("finance_forecast", ft.finance_forecast,
        "Project income, expenses, net and cumulative cash for the next N months from the average of complete "
        "months, with a +/- 1 standard deviation band. Includes the current month's run-rate.",
        {"months": I, "history_months": I, "as_of": S})

    add("finance_runway", ft.finance_runway,
        "Months of cash left at the current average monthly burn, and whether the business is net positive.",
        {"as_of": S})

    add("finance_burn", ft.finance_burn,
        "Average monthly income, expenses and net over the last N months.",
        {"months": I})

    add("finance_what_if", ft.finance_what_if,
        "Scenario model: change the monthly run rate and see the new net. changes is a map such as "
        '{"marketing": "+20%", "payroll": -500, "income": "+10%"}.',
        {"changes": {"type": "object", "description": "category -> amount or '+N%' string"}, "as_of": S},
        ["changes"])

    add("finance_insights", ft.finance_insights,
        "Plain-language warnings: over budget, near limit, unbudgeted spend, fast-rising categories, low runway, "
        "upward spending trend, plus the scorecard.",
        {"as_of": S})

    add("finance_trial_balance", ft.finance_trial_balance,
        "Internal control check: total debits vs credits per account for a period. balanced must be true.",
        {"period": S})

    add("finance_net_worth", ft.finance_net_worth,
        "Assets minus liabilities from every account's balance.", {"as_of": S})

    add("finance_cash_position", ft.finance_cash_position,
        "Liquid cash across cash/bank/savings accounts less credit-card balances.", {"as_of": S})

    add("finance_set_budget", ft.finance_set_budget,
        "Create or change the monthly budget for a category. rollover=true carries unused/overspent amounts "
        "into the next month (capped at one month).",
        {"category": S, "limit": N, "rollover": B, "note": S}, ["category", "limit"], mutating=True)

    add("finance_delete_budget", ft.finance_delete_budget, "Remove a category's budget.",
        {"category": S}, ["category"], mutating=True)

    add("finance_budget_status", ft.finance_budget_status,
        "Actual vs budget for a month (default current): limit, spend, remaining, variance, percent used and "
        "status (on track / at risk / over budget), plus unbudgeted spend. threshold filters to budgets at or "
        "above that percent.",
        {"month": S, "threshold": N})

    add("finance_add_recurring", ft.finance_add_recurring,
        "Define a recurring income or expense (rent, salary, subscription). frequency: daily, weekly, biweekly, "
        "monthly, quarterly, yearly. next_date is when it is first due (YYYY-MM-DD).",
        {"name": S, "amount": N, "direction": {"type": "string", "enum": ["in", "out"]}, "frequency": S,
         "category": S, "account": S, "next_date": S}, ["name", "amount", "direction"])

    add("finance_list_recurring", ft.finance_list_recurring,
        "All active recurring items and what is due in the next 30 days.")

    add("finance_post_recurring", ft.finance_post_recurring,
        "Post every recurring item due on or before as_of (default today) and advance its next date.",
        {"as_of": S}, mutating=True)

    add("finance_add_goal", ft.finance_add_goal,
        "Add a savings goal against an account (e.g. 6-month emergency fund in savings).",
        {"name": S, "target": N, "target_date": S, "account": S}, ["name", "target"])

    add("finance_export_csv", ft.finance_export_csv,
        "Export transactions, budgets or the summary as CSV text.",
        {"what": {"type": "string", "enum": ["transactions", "budgets", "summary"]}, "period": S})

    add("finance_audit_log", ft.finance_audit_log,
        "Recent changes to the ledger and budgets: who did what and when.", {"limit": I})

    return tools
