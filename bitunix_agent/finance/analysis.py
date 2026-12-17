"""Analysis on top of the ledger: variance, trends, forecasting, runway, what-if scenarios.

Everything here is read-only and returns plain dicts/lists so the agent tools and the HTTP API
can hand them straight to the model or to a chart.
"""
from __future__ import annotations

import math

from .ledger import FinanceStore
from .money import period_for, today


def _pct(a: float, b: float) -> float | None:
    if not b:
        return None
    return round((a - b) / abs(b) * 100, 1)


def _avg(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _stdev(xs: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = _avg(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


# ---------------------------------------------------------------------- variance vs prior period
def period_comparison(store: FinanceStore, period: str = "month", as_of: str | None = None) -> dict:
    """This period vs the one before it, by category, with the change in both money and percent."""
    cur = period_for(period, as_of=as_of)
    prev = cur.prev()
    a = store.summary(start=cur.start, end=cur.end)
    b = store.summary(start=prev.start, end=prev.end)
    cats = sorted(set(a["by_expense"]) | set(b["by_expense"]))
    rows = []
    for c in cats:
        x, y = a["by_expense"].get(c, 0.0), b["by_expense"].get(c, 0.0)
        rows.append({"category": c, "current": x, "previous": y, "change": round(x - y, 2),
                     "change_pct": _pct(x, y)})
    rows.sort(key=lambda r: -abs(r["change"]))
    inc = sorted(set(a["by_income"]) | set(b["by_income"]))
    income_rows = [{"category": c, "current": a["by_income"].get(c, 0.0), "previous": b["by_income"].get(c, 0.0),
                    "change": round(a["by_income"].get(c, 0.0) - b["by_income"].get(c, 0.0), 2),
                    "change_pct": _pct(a["by_income"].get(c, 0.0), b["by_income"].get(c, 0.0))} for c in inc]
    return {
        "current_period": cur.as_dict(), "previous_period": prev.as_dict(),
        "income": {"current": a["income"], "previous": b["income"], "change": round(a["income"] - b["income"], 2),
                   "change_pct": _pct(a["income"], b["income"])},
        "expenses": {"current": a["expenses"], "previous": b["expenses"], "change": round(a["expenses"] - b["expenses"], 2),
                     "change_pct": _pct(a["expenses"], b["expenses"])},
        "net": {"current": a["net"], "previous": b["net"], "change": round(a["net"] - b["net"], 2)},
        "expense_categories": rows, "income_categories": income_rows,
    }


# ---------------------------------------------------------------------- trends
def trend(store: FinanceStore, months: int = 12, as_of: str | None = None) -> dict:
    """Monthly series plus growth rates and the direction of travel."""
    series = store.monthly_summary(months=months, as_of=as_of)
    out = [{"month": s["month"], "income": s["income"], "expenses": s["expenses"], "net": s["net"]} for s in series]
    incomes = [s["income"] for s in series]
    expenses = [s["expenses"] for s in series]
    nets = [s["net"] for s in series]
    first_half = expenses[: len(expenses) // 2]
    second_half = expenses[len(expenses) // 2:]
    direction = "flat"
    if len(second_half) >= 2 and len(first_half) >= 2:
        d = _avg(second_half) - _avg(first_half)
        if d > _avg(first_half) * 0.05:
            direction = "rising"
        elif d < -_avg(first_half) * 0.05:
            direction = "falling"
    return {
        "months": out,
        "avg_income": round(_avg(incomes), 2), "avg_expenses": round(_avg(expenses), 2),
        "avg_net": round(_avg(nets), 2), "stdev_expenses": round(_stdev(expenses), 2),
        "trend": direction, "total_income": round(sum(incomes), 2), "total_expenses": round(sum(expenses), 2),
        "total_net": round(sum(nets), 2),
    }


# ---------------------------------------------------------------------- forecast
def forecast(store: FinanceStore, months_ahead: int = 3, months_history: int = 6, as_of: str | None = None) -> dict:
    """Simple, explainable forecast: average of recent months, with +/- 1 stdev band and cash runway.

    Uses the last `months_history` complete months (the current month is excluded when it is
    only partly elapsed, to avoid understating the run rate).
    """
    series = store.monthly_summary(months=months_history + 1, as_of=as_of)
    current = series[-1]
    history = series[:-1] if len(series) > 1 else series
    # Months before the books existed (or with no activity at all) must not dilute the average:
    # keep only months that actually recorded something.
    active = [s for s in history if s["income"] or s["expenses"]]
    # run-rate: where the current month is pacing, used as a fallback when no complete month has data
    p = period_for("month", as_of=as_of)
    from datetime import date
    day = date.fromisoformat(as_of).day if as_of else date.fromisoformat(today()).day
    run_rate_income = round(current["income"] / max(1, day) * p.days, 2)
    run_rate_expense = round(current["expenses"] / max(1, day) * p.days, 2)

    used_run_rate = False
    if not active:
        # no complete month has activity yet: project from the current month's run-rate instead of zeros
        inc_avg, exp_avg = run_rate_income, run_rate_expense
        net_avg = round(inc_avg - exp_avg, 2)
        inc = exp = net = []
        used_run_rate = True
    else:
        inc = [s["income"] for s in active]
        exp = [s["expenses"] for s in active]
        net = [s["net"] for s in active]
        inc_avg, exp_avg, net_avg = _avg(inc), _avg(exp), _avg(net)

    rows = []
    cum = store.cash_position(as_of=as_of)["cash"]
    sd = _stdev(exp)
    for i in range(1, months_ahead + 1):
        c = round(cum + net_avg, 2)
        rows.append({"month": f"+{i}", "income": round(inc_avg, 2), "expenses": round(exp_avg, 2),
                     "net": round(net_avg, 2), "cumulative_cash": c,
                     "low": round(cum + net_avg - sd, 2), "high": round(cum + net_avg + sd, 2)})
        cum = c
    return {
        "based_on_months": len(active), "current_month": current,
        "run_rate": {"income": run_rate_income, "expenses": run_rate_expense,
                     "note": "current month extrapolated to the full month"},
        "avg_income": round(inc_avg, 2), "avg_expenses": round(exp_avg, 2), "avg_net": round(net_avg, 2),
        "expense_volatility": round(sd, 2),
        "projection": rows, "ending_cash": rows[-1]["cumulative_cash"] if rows else store.cash_position()["cash"],
        "method": ("current month's run-rate (no complete month with data yet)" if used_run_rate
                   else "average of complete months; confidence band is +/- 1 standard deviation of monthly expenses"),
    }


def runway(store: FinanceStore, as_of: str | None = None) -> dict:
    """How many months the current cash lasts at the recent average burn (net negative months)."""
    f = forecast(store, months_ahead=1, months_history=6, as_of=as_of)
    cash = store.cash_position(as_of=as_of)["cash"]
    burn = -f["avg_net"] if f["avg_net"] < 0 else 0
    months = round(max(0.0, cash) / burn, 1) if burn > 0 else None
    return {"cash": cash, "avg_monthly_net": f["avg_net"], "avg_monthly_burn": round(burn, 2),
            "months_of_runway": months,
            "healthy": burn == 0, "note": ("positive net every month" if burn == 0
                                          else ("cash is already negative" if cash < 0 else None))}


def burn(store: FinanceStore, as_of: str | None = None, months: int = 3) -> dict:
    t = trend(store, months=months, as_of=as_of)
    return {"avg_monthly_expenses": t["avg_expenses"], "avg_monthly_income": t["avg_income"],
            "avg_monthly_net": t["avg_net"], "months": months}


# ---------------------------------------------------------------------- scenarios
def what_if(store: FinanceStore, changes: dict[str, float] | None = None, as_of: str | None = None) -> dict:
    """Apply hypothetical changes to the monthly run rate.

    changes: {"marketing": +200, "payroll": -500, "income": +10%}  (percent strings allowed).
    Positive means more spending for an expense category, more income for "income".
    """
    base = forecast(store, months_ahead=1, months_history=6, as_of=as_of)
    inc0, exp0 = base["avg_income"], base["avg_expenses"]
    exp_detail: dict[str, float] = {}
    inc_delta = 0.0
    for k, raw in (changes or {}).items():
        pct = isinstance(raw, str) and str(raw).strip().endswith("%")
        val = float(str(raw).strip().rstrip("%"))
        if k.lower() in ("income", "revenue"):
            inc_delta = inc0 * val / 100 if pct else val
            continue
        if pct:
            spend = float(store.summary("month")["by_expense"].get(k, 0))
            exp_detail[k] = spend * val / 100
        else:
            exp_detail[k] = val
    exp_delta = sum(exp_detail.values())
    return {
        "base": {"income": inc0, "expenses": exp0, "net": round(inc0 - exp0, 2)},
        "changes": changes or {},
        "expense_delta": round(exp_delta, 2), "income_delta": round(inc_delta, 2),
        "scenario": {"income": round(inc0 + inc_delta, 2), "expenses": round(exp0 + exp_delta, 2),
                     "net": round(inc0 + inc_delta - exp0 - exp_delta, 2)},
        "net_change": round(inc_delta - exp_delta, 2),
        "note": "monthly run rate based on the last complete months",
    }


# ---------------------------------------------------------------------- top movers / warnings
def insights(store: FinanceStore, as_of: str | None = None) -> list[dict]:
    """Plain-language findings the agent can lead with: overspend, concentration, unbudgeted, trend."""
    out: list[dict] = []
    status = store.budget_status(as_of=as_of)
    for b in status:
        if b["status"] == "over budget":
            over = abs(b["remaining"])
            detail = (f"{b['category']} is {over:,.2f} over its {b['limit']:,.2f} budget ({b['pct_used']}% used)"
                      if over > 0 else
                      f"{b['category']} has used its whole {b['limit']:,.2f} budget ({b['pct_used']}% used); nothing left")
            out.append({"kind": "over_budget", "category": b["category"], "detail": detail,
                        "impact": round(b["remaining"], 2)})
        elif b["status"] == "at risk":
            out.append({"kind": "near_limit", "category": b["category"],
                        "detail": f"{b['category']} is at {b['pct_used']}% of budget with {b['remaining']:,.2f} left",
                        "impact": round(b["remaining"], 2)})
    unb = store.unbudgeted_spend(as_of=as_of)
    for item in unb["items"][:3]:
        out.append({"kind": "unbudgeted", "category": item["category"],
                    "detail": f"{item['spent']:,.2f} spent in '{item['category']}' which has no budget line",
                    "impact": item["spent"]})
    comp = period_comparison(store, "month", as_of=as_of)
    for row in comp["expense_categories"][:3]:
        if row["change_pct"] is not None and row["change_pct"] >= 25 and row["change"] > 0:
            out.append({"kind": "rising", "category": row["category"],
                        "detail": f"{row['category']} rose {row['change_pct']}% vs last month ({row['change']:+,.2f})",
                        "impact": row["change"]})
    r = runway(store, as_of=as_of)
    if r["months_of_runway"] is not None and r["months_of_runway"] < 6:
        out.append({"kind": "runway", "detail": f"cash covers about {r['months_of_runway']} months at the current burn",
                    "impact": r["months_of_runway"]})
    t = trend(store, months=6, as_of=as_of)
    if t["trend"] == "rising":
        out.append({"kind": "trend", "detail": f"spending is trending up: {t['avg_expenses']:,.2f}/mo average", "impact": None})
    return out


def scorecard(store: FinanceStore, as_of: str | None = None) -> dict:
    """Small set of headline KPIs for a dashboard or a quick answer."""
    s = store.summary("month", as_of=as_of)
    comp = period_comparison(store, "month", as_of=as_of)
    t = trend(store, 6, as_of=as_of)
    bs = store.budget_status(as_of=as_of)
    nw = store.net_worth(as_of=as_of)
    return {
        "month": s["period"]["label"],
        "income": s["income"], "expenses": s["expenses"], "net": s["net"],
        "savings_rate_pct": s["savings_rate_pct"],
        "income_change_pct": comp["income"]["change_pct"],
        "expense_change_pct": comp["expenses"]["change_pct"],
        "budget_used_pct": round(sum(b["spent_cents"] for b in bs) / sum(b["effective_cents"] for b in bs) * 100, 1)
        if bs and sum(b["effective_cents"] for b in bs) else None,
        "budgets_over": [b["category"] for b in bs if b["status"] == "over budget"],
        "budgets_at_risk": [b["category"] for b in bs if b["status"] == "at risk"],
        "cash": store.cash_position(as_of=as_of)["cash"],
        "net_worth": nw["net_worth"],
        "avg_monthly_net_6m": t["avg_net"],
        "spend_trend": t["trend"],
    }
