"""Terminal finance console: works without an LLM, for when you just want the numbers.

    python -m bitunix_agent --finance                 # dashboard for the current month
    python -m bitunix_agent --finance --period 2026-02
"""
from __future__ import annotations

import json

from .analysis import forecast, insights, period_comparison, runway, trend
from .ledger import FinanceStore
from .money import period_for, today


def _bar(pct: float, width: int = 20) -> str:
    filled = max(0, min(width, int(round(pct / 100 * width))))
    return "#" * filled + "." * (width - filled)


def dashboard(store: FinanceStore, period: str | None = None) -> str:
    p = period_for(period or "month")
    # The P&L follows the requested period; cash and net worth are always "as of now".
    inc = store.summary(start=p.start, end=p.end)
    comp = period_comparison(store, period or "month")
    nw = store.net_worth()
    cash = store.cash_position()
    lines = [f"FINANCE DASHBOARD  {p.label}   (today {today()})", "=" * 60,
             f"  Income      {inc['income']:>12,.2f}",
             f"  Expenses    {inc['expenses']:>12,.2f}",
             f"  Net         {inc['net']:>12,.2f}"
             + (f"   (savings rate {inc['savings_rate_pct']}%)" if inc["savings_rate_pct"] is not None else ""),
             f"  Cash        {cash['cash']:>12,.2f}",
             f"  Net worth   {nw['net_worth']:>12,.2f}"]
    if comp and (comp["income"]["change_pct"] is not None or comp["expenses"]["change_pct"] is not None):
        lines.append(f"  vs previous period: income {comp['income']['change_pct']}%"
                     f"  expenses {comp['expenses']['change_pct']}%")
    lines.append("")
    # Budgets are monthly, so the budget table only shows for a single calendar month.
    month = p.start[:7] if p.end == period_for(p.start[:7]).end else None
    bs = store.budget_status(month, as_of=p.start) if month else []
    if bs:
        lines.append("BUDGETS")
        lines.append(f"  {'category':<14}{'spent':>10}{'limit':>10}{'left':>10}  {'used':>6}  status")
        for b in bs:
            left = b["remaining"]
            lines.append(f"  {b['category']:<14}{b['spent']:>10,.2f}{b['effective_limit']:>10,.2f}{left:>10,.2f}"
                         f"  {b['pct_used'] or 0:>5.1f}%  {b['status']}  {_bar(b['pct_used'] or 0)}")
    elif month:
        lines.append("BUDGETS: none set yet.  Try: finance_set_budget(category='rent', limit=1200)")
    lines.append("")
    unb = store.unbudgeted_spend(month, as_of=p.start) if month else {"items": []}
    if unb["items"]:
        lines.append("UNBUDGETED SPEND  " + ", ".join(f"{i['category']} {i['spent']:,.2f}" for i in unb["items"]))
        lines.append("")
    ins = insights(store, as_of=p.start) if month else []
    if ins:
        lines.append("WATCH OUT FOR")
        for i in ins:
            lines.append(f"  - {i['detail']}")
        lines.append("")
    r = runway(store)
    lines.append(f"RUNWAY: cash {r['cash']:,.2f}, monthly burn {r['avg_monthly_burn']:,.2f}"
                 + (f", {r['months_of_runway']} months left" if r["months_of_runway"] is not None else " (not burning cash)"))
    return "\n".join(lines)


def report(store: FinanceStore, what: str = "all", period: str | None = None) -> str:
    if what == "budgets":
        return json.dumps(store.budget_status(period), indent=2, default=str)
    if what == "summary":
        return json.dumps(store.summary(period), indent=2, default=str)
    if what == "transactions":
        return json.dumps(store.list_transactions(period=period, limit=500), indent=2, default=str)
    if what == "trend":
        return json.dumps(trend(store, 12), indent=2, default=str)
    if what == "forecast":
        return json.dumps(forecast(store, 3), indent=2, default=str)
    if what == "csv":
        return store.export_csv("transactions", period)
    if what == "all":
        return dashboard(store, period)
    raise ValueError(f"unknown report {what!r}")
