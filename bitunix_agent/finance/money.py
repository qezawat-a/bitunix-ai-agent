"""Accounting helpers: money, dates, periods.

Every amount is handled as Decimal, never float, so the ledger never drifts by rounding.
Amounts are stored in minor units (cents, or the smallest unit of the currency) as integers.
"""
from __future__ import annotations

import calendar
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable

# ---------------------------------------------------------------------- money


def dec(x) -> Decimal:
    """Safe Decimal conversion. Rejects NaN/inf and junk."""
    if isinstance(x, Decimal):
        d = x
    else:
        s = str(x).strip().replace(",", "").replace("_", "")
        # symbols are stripped so "1,250.50" and "$1,250.50" both parse
        s = re.sub(r"^[^\d\-.+]+|[^\d\-.]+$", "", s)
        try:
            d = Decimal(s)
        except InvalidOperation as e:
            raise ValueError(f"not a number: {x!r}") from e
    if not d.is_finite():
        raise ValueError(f"not a finite number: {x!r}")
    return d


def to_cents(amount) -> int:
    """Round half-up to integer minor units."""
    return int((dec(amount) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_cents(cents: int) -> Decimal:
    return (Decimal(int(cents)) / Decimal(100)).quantize(Decimal("0.01"))


def money(cents: int, currency: str = "") -> str:
    v = from_cents(cents)
    sign = "-" if v < 0 else ""
    body = f"{abs(v):,.2f}"
    return f"{sign}{body} {currency}".strip() if currency else f"{sign}{body}"


# ---------------------------------------------------------------------- dates
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def parse_date(s: str | None) -> str:
    """Normalise to YYYY-MM-DD. Accepts YYYY-MM-DD, DD/MM/YYYY, YYYY/MM/DD."""
    if s is None or str(s).strip() == "" or str(s).lower() in ("today", "now"):
        return today()
    t = str(s).strip()
    m = DATE_RE.match(t)
    if m:
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return d.isoformat()
    for fmt in ("%d/%m/%Y", "%Y/%m/%d", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"bad date {s!r}: use YYYY-MM-DD")


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    day = min(d.day, calendar.monthrange(y, m + 1)[1])
    return date(y, m + 1, day)


class Period:
    """A closed-open date range [start, end) plus a label."""

    def __init__(self, start: str, end: str, label: str = ""):
        self.start = start
        self.end = end  # exclusive
        self.label = label or f"{start}..{end}"

    @property
    def days(self) -> int:
        return max(1, (date.fromisoformat(self.end) - date.fromisoformat(self.start)).days)

    def contains(self, d: str) -> bool:
        return self.start <= d < self.end

    def prev(self) -> "Period":
        s = date.fromisoformat(self.start)
        e = date.fromisoformat(self.end)
        # month-aligned periods step back by calendar month (Feb 1 -> Jan 1), not by day count,
        # so a short February cannot push the previous period into the middle of January.
        if s.day == 1 and e == add_months(s, 1):
            ps = add_months(s, -1)
            return Period(ps.isoformat(), s.isoformat(), "previous " + self.label)
        span = (e - s).days
        return Period((s - timedelta(days=span)).isoformat(), s.isoformat(), "previous " + self.label)

    def as_dict(self) -> dict:
        return {"start": self.start, "end": self.end, "label": self.label, "days": self.days}

    def __repr__(self):
        return f"<Period {self.start}..{self.end}>"


def period_for(period: str | None = None, start: str | None = None, end: str | None = None,
               as_of: str | None = None) -> Period:
    """Build a Period from a keyword or an explicit range.

    Keywords: today, week, last_week, month (default), last_month, quarter, last_quarter, year, last_year, ytd,
    last_7d/30d/90d, all, next_month, next_quarter, next_year, or YYYY-MM / YYYY-Q1..Q4 / YYYY.
    """
    as_of = parse_date(as_of)
    ref = date.fromisoformat(as_of)
    p = (period or "month").strip().lower()

    if start or end:
        s = start or "2000-01-01"
        e = end or "2100-01-01"
        s, e = parse_date(s), parse_date(e)
        if e <= s:
            raise ValueError("end must be after start")
        return Period(s, e, "custom")

    if p == "today":
        return Period(as_of, (ref + timedelta(days=1)).isoformat(), "today")
    if p == "yesterday":
        return Period((ref - timedelta(days=1)).isoformat(), as_of, "yesterday")
    if p == "week":
        week_start = ref - timedelta(days=ref.weekday())
        return Period(week_start.isoformat(), (week_start + timedelta(days=7)).isoformat(), "this week")
    if p == "last_week":
        week_start = ref - timedelta(days=ref.weekday()) - timedelta(days=7)
        return Period(week_start.isoformat(), (week_start + timedelta(days=7)).isoformat(), "last week")
    if p in ("7d", "last_7d"):
        return Period((ref - timedelta(days=6)).isoformat(), (ref + timedelta(days=1)).isoformat(), "last 7 days")
    if p in ("30d", "last_30d"):
        return Period((ref - timedelta(days=29)).isoformat(), (ref + timedelta(days=1)).isoformat(), "last 30 days")
    if p in ("90d", "last_90d"):
        return Period((ref - timedelta(days=89)).isoformat(), (ref + timedelta(days=1)).isoformat(), "last 90 days")
    if p == "month":
        return month_period(ref.year, ref.month)
    if p == "last_month":
        first = ref.replace(day=1)
        return month_period(*_month_back(first, 1))
    if p == "next_month":
        return month_period(*_month_forward(ref.replace(day=1), 1))
    if p == "quarter":
        q = (ref.month - 1) // 3 + 1
        return quarter_period(ref.year, q)
    if p == "last_quarter":
        q = (ref.month - 1) // 3 + 1
        y, q = (ref.year, q - 1) if q > 1 else (ref.year - 1, 4)
        return quarter_period(y, q)
    if p == "next_quarter":
        q = (ref.month - 1) // 3 + 1
        y, q = (ref.year, q + 1) if q < 4 else (ref.year + 1, 1)
        return quarter_period(y, q)
    if p == "year":
        return Period(f"{ref.year}-01-01", f"{ref.year + 1}-01-01", str(ref.year))
    if p == "last_year":
        return Period(f"{ref.year - 1}-01-01", f"{ref.year}-01-01", str(ref.year - 1))
    if p == "next_year":
        return Period(f"{ref.year + 1}-01-01", f"{ref.year + 2}-01-01", str(ref.year + 1))
    if p == "ytd":
        return Period(f"{ref.year}-01-01", (ref + timedelta(days=1)).isoformat(), "YTD")
    if p == "all":
        return Period("2000-01-01", "2100-01-01", "all")
    if re.fullmatch(r"\d{4}-\d{2}", p):
        return month_period(int(p[:4]), int(p[5:7]))
    m = re.fullmatch(r"(\d{4})[- ]?q([1-4])", p)
    if m:
        return quarter_period(int(m.group(1)), int(m.group(2)))
    if re.fullmatch(r"\d{4}", p):
        return Period(f"{p}-01-01", f"{int(p) + 1}-01-01", p)
    raise ValueError(f"unknown period {period!r}: use month, last_month, quarter, year, ytd, week, last_30d, today, "
                     f"next_month, next_quarter, next_year, YYYY-MM, YYYY-Qn, or start/end dates")


def _month_back(d: date, n: int) -> tuple[int, int]:
    m = d.month - n
    y = d.year
    while m < 1:
        m += 12
        y -= 1
    return y, m


def _month_forward(d: date, n: int) -> tuple[int, int]:
    m = d.month + n
    y = d.year
    while m > 12:
        m -= 12
        y += 1
    return y, m


def month_period(year: int, month: int) -> Period:
    start = date(year, month, 1)
    end = add_months(start, 1)
    return Period(start.isoformat(), end.isoformat(), f"{year}-{month:02d}")


def quarter_period(year: int, quarter: int) -> Period:
    first = 3 * (quarter - 1) + 1
    start = date(year, first, 1)
    end = add_months(start, 3)
    return Period(start.isoformat(), end.isoformat(), f"{year}-Q{quarter}")


# ---------------------------------------------------------------------- misc
def clean_text(s: str | None, limit: int = 500) -> str:
    t = " ".join(str(s or "").split())
    return t[:limit]


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-") or "general"


def months_between(a: str, b: str) -> int:
    """Whole months from date a to date b (can be negative)."""
    da, db = date.fromisoformat(a), date.fromisoformat(b)
    return (db.year - da.year) * 12 + (db.month - da.month)


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sum_cents(rows: Iterable[dict], key: str = "amount_cents") -> int:
    return sum(int(r.get(key) or 0) for r in rows)
