"""Finance ledger + budget management on top of the agent's DB layer (SQLite or Postgres).

Design goals
- Double-entry: every cash movement is a balanced pair (or more) of lines that sum to zero.
- Append-only: transactions are never edited in place. A correction reverses the old entry and
  posts a new one, so the audit trail is complete and the trial balance is always zero.
- Budgets are per category and per month, with carry-over for rolling annual limits.
- Cash-basis reporting by default; accrual is available by including pending items.

Tables
  fin_accounts        chart of accounts (asset / liability / income / expense / equity)
  fin_transactions    journal entry header (date, description, category, status, source, counterparty)
  fin_lines           journal lines (account, debit_cents, credit_cents)
  fin_budgets         monthly budget per category (limit_cents), optional rollover
  fin_recurring       recurring income/expense definitions
  fin_tags            tag vocabulary
  fin_tx_tags         tag <-> transaction
  fin_audit           every change, who and when (immutable log)
  fin_goals           savings / spending targets
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

from .money import clean_text, from_cents, parse_date, period_for, to_cents, today

SCHEMA = """
CREATE TABLE IF NOT EXISTS fin_accounts (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL, currency TEXT DEFAULT 'USD',
  opening_cents INTEGER DEFAULT 0, is_active INTEGER DEFAULT 1, note TEXT, created TEXT
);
CREATE TABLE IF NOT EXISTS fin_transactions (
  id TEXT PRIMARY KEY, date TEXT NOT NULL, description TEXT, category TEXT, account_id TEXT,
  amount_cents INTEGER NOT NULL, direction TEXT NOT NULL, status TEXT DEFAULT 'posted',
  counterparty TEXT, source TEXT DEFAULT 'manual', ref TEXT, reverses_id TEXT,
  created TEXT, updated TEXT
);
CREATE INDEX IF NOT EXISTS ix_fin_tx_date ON fin_transactions(date);
CREATE INDEX IF NOT EXISTS ix_fin_tx_cat ON fin_transactions(category, date);
CREATE INDEX IF NOT EXISTS ix_fin_tx_acc ON fin_transactions(account_id, date);
CREATE TABLE IF NOT EXISTS fin_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tx_id TEXT NOT NULL, account_id TEXT NOT NULL,
  debit_cents INTEGER DEFAULT 0, credit_cents INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_fin_lines_tx ON fin_lines(tx_id);
CREATE INDEX IF NOT EXISTS ix_fin_lines_acc ON fin_lines(account_id);
CREATE TABLE IF NOT EXISTS fin_budgets (
  id TEXT PRIMARY KEY, category TEXT NOT NULL, period TEXT NOT NULL DEFAULT 'monthly',
  limit_cents INTEGER NOT NULL, rollover INTEGER DEFAULT 0, start_date TEXT, end_date TEXT,
  note TEXT, created TEXT, updated TEXT,
  UNIQUE(category, period)
);
CREATE TABLE IF NOT EXISTS fin_recurring (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT, account_id TEXT, amount_cents INTEGER NOT NULL,
  direction TEXT NOT NULL, frequency TEXT NOT NULL, next_date TEXT NOT NULL, day_of_month INTEGER,
  active INTEGER DEFAULT 1, note TEXT, created TEXT, last_posted TEXT
);
CREATE TABLE IF NOT EXISTS fin_tags (name TEXT PRIMARY KEY, created TEXT);
CREATE TABLE IF NOT EXISTS fin_tx_tags (tx_id TEXT NOT NULL, tag TEXT NOT NULL, PRIMARY KEY (tx_id, tag));
CREATE TABLE IF NOT EXISTS fin_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, actor TEXT, action TEXT, entity TEXT, entity_id TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS fin_goals (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, target_cents INTEGER NOT NULL, target_date TEXT,
  account_id TEXT, note TEXT, created TEXT, active INTEGER DEFAULT 1
);
"""

ACCOUNT_TYPES = ("asset", "liability", "income", "expense", "equity")
DIRECTIONS = ("in", "out")
STATUSES = ("posted", "pending", "void")
FREQUENCIES = ("daily", "weekly", "biweekly", "monthly", "quarterly", "yearly")

# Default chart of accounts, created on first run. Ids are stable slugs so budgets and recurring
# rules can refer to them by name.
DEFAULT_ACCOUNTS = [
    ("cash", "Cash", "asset"),
    ("bank", "Bank account", "asset"),
    ("savings", "Savings", "asset"),
    ("receivable", "Accounts receivable", "asset"),
    ("inventory", "Inventory", "asset"),
    ("payable", "Accounts payable", "liability"),
    ("credit-card", "Credit card", "liability"),
    ("loan", "Loans", "liability"),
    ("equity", "Owner equity", "equity"),
    ("income-sales", "Sales revenue", "income"),
    ("income-services", "Service revenue", "income"),
    ("income-other", "Other income", "income"),
    ("expense-payroll", "Payroll", "expense"),
    ("expense-rent", "Rent", "expense"),
    ("expense-utilities", "Utilities", "expense"),
    ("expense-supplies", "Supplies", "expense"),
    ("expense-marketing", "Marketing", "expense"),
    ("expense-software", "Software & tools", "expense"),
    ("expense-travel", "Travel", "expense"),
    ("expense-fees", "Fees & commissions", "expense"),
    ("expense-tax", "Taxes", "expense"),
    ("expense-other", "Other expense", "expense"),
]

DEFAULT_CATEGORIES = ["sales", "services", "other_income", "payroll", "rent", "utilities", "supplies",
                      "marketing", "software", "travel", "fees", "tax", "other"]


def _now() -> float:
    return time.time()


def _nid(prefix: str = "tx") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


class FinanceError(ValueError):
    """A user-correctable finance error (bad input, unknown account, ...)."""


class FinanceStore:
    def __init__(self, db_path: str, conn=None):
        from ..storage.backend import connect
        self.conn = conn or connect(db_path)
        self.conn.script(SCHEMA)
        self._ensure_seed()

    # ------------------------------------------------------------------ low level
    def _x(self, sql: str, args: tuple = ()) -> list:
        return self.conn.execute(sql, args)

    def _one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = self._x(sql, args)
        return dict(rows[0]) if rows else None

    def _all(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self._x(sql, args)]

    def audit(self, actor: str, action: str, entity: str, entity_id: str, detail: Any = None):
        self._x("INSERT INTO fin_audit(ts, actor, action, entity, entity_id, detail) VALUES (?,?,?,?,?,?)",
                (_now(), actor or "system", action, entity, str(entity_id), json.dumps(detail, default=str)[:2000]))

    def _ensure_seed(self):
        if not self.account_list(active_only=False):
            for slug_, name, typ in DEFAULT_ACCOUNTS:
                self.create_account(name, typ, id=slug_, actor="seed")
            self._x("INSERT OR IGNORE INTO fin_tags(name, created) VALUES (?,?)", ("initial", _now()))

    # ------------------------------------------------------------------ accounts
    def create_account(self, name: str, type_: str = "expense", currency: str = "USD",
                       opening_balance: float = 0, id: str | None = None, note: str = "", actor: str = "") -> dict:
        t = (type_ or "").strip().lower()
        if t not in ACCOUNT_TYPES:
            raise FinanceError(f"account type must be one of {', '.join(ACCOUNT_TYPES)}")
        nm = clean_text(name, 120)
        if not nm:
            raise FinanceError("account name is required")
        slug_ = id or _slug_id(nm)
        if self.get_account(slug_, by_name=False):
            # make the id unique instead of overwriting an existing account
            i = 2
            while self.get_account(f"{slug_}-{i}", by_name=False):
                i += 1
            slug_ = f"{slug_}-{i}"
        self._x("INSERT INTO fin_accounts(id, name, type, currency, opening_cents, is_active, note, created) VALUES (?,?,?,?,?,?,?,?)",
                (slug_, nm, t, (currency or "USD").upper(), to_cents(opening_balance), 1, clean_text(note, 300), time.strftime("%Y-%m-%d")))
        self.audit(actor, "create_account", "account", slug_, {"name": nm, "type": t})
        return self.get_account(slug_)

    def get_account(self, ref: str, by_name: bool = True) -> dict | None:
        if not ref:
            return None
        r = self._one("SELECT * FROM fin_accounts WHERE id=?", (ref,))
        if r:
            return r
        if by_name:
            r = self._one("SELECT * FROM fin_accounts WHERE lower(name)=lower(?)", (ref.strip(),))
            if r:
                return r
            # allow "Cash" -> "cash", "expense-rent" -> "Rent"
            r = self._one("SELECT * FROM fin_accounts WHERE lower(id)=lower(?)", (ref.strip().replace(" ", "-"),))
        return r

    def resolve_account(self, ref: str | None, default_type: str | None = None) -> str:
        """Return an account id for a name/id, creating an account when missing."""
        if not ref:
            if default_type == "income":
                return "income-other"
            if default_type == "expense":
                return "expense-other"
            return "cash"
        a = self.get_account(ref)
        if a:
            return a["id"]
        # create on the fly under the given type, never failing a transaction for a typo
        typ = default_type or "expense"
        nm = clean_text(ref, 80)
        created = self.create_account(nm, "expense" if typ != "income" else "income", actor="auto")
        return created["id"]

    def _account_for_category(self, cat: str, target_type: str) -> str | None:
        """Find a default account matching a category label (rent -> Rent, sales -> Sales revenue)."""
        c = clean_text(cat, 60).lower()
        if not c:
            return None
        for a in self.account_list():
            if a["type"] != target_type:
                continue
            nm = a["name"].lower()
            short = a["id"].split("-")[-1]
            words = set(nm.replace("&", " ").split())
            if nm == c or a["id"] == c or short == c or c in words or nm.startswith(c + " "):
                return a["id"]
        return None

    def account_list(self, active_only: bool = True) -> list[dict]:
        q = "SELECT * FROM fin_accounts"
        if active_only:
            q += " WHERE is_active=1"
        return self._all(q + " ORDER BY type, name")

    def account_balance(self, account_id: str, as_of: str | None = None) -> dict:
        a = self.get_account(account_id, by_name=False)
        if not a:
            raise FinanceError(f"unknown account {account_id!r}")
        q = ("SELECT COALESCE(SUM(l.debit_cents),0) d, COALESCE(SUM(l.credit_cents),0) c "
             "FROM fin_lines l JOIN fin_transactions t ON t.id=l.tx_id "
             "WHERE l.account_id=? AND t.status='posted' AND t.date<?")
        args: list = [account_id, as_of or "9999-12-31"]
        row = self._one(q, tuple(args))
        opening = int(a["opening_cents"] or 0)
        debit = int(row["d"] or 0) + (opening if a["type"] in ("asset", "expense") else 0)
        credit = int(row["c"] or 0) + (opening if a["type"] in ("liability", "income", "equity") else 0)
        normal = debit - credit if a["type"] in ("asset", "expense") else credit - debit
        # Liabilities are credit-normal: a drawn credit card/loan shows as a negative balance
        # ("you owe 50"), which matches how bank feeds show it and keeps net worth arithmetic simple.
        if a["type"] == "liability" and normal != 0:
            normal = -abs(normal)
        return {"account": a["name"], "id": a["id"], "type": a["type"], "balance_cents": normal,
                "balance": float(from_cents(normal)), "debit_cents": debit, "credit_cents": credit}

    def _is_credit_card(self, account_id: str) -> bool:
        """Credit cards carry a negative balance when used: liability is drawn down, not increased."""
        a = self.get_account(account_id, by_name=False)
        return bool(a and a["type"] == "liability" and "credit" in (a["id"] + " " + a["name"]).lower())

    # ------------------------------------------------------------------ transactions
    def add_transaction(self, date: str | None = None, amount: float | str | None = None,
                        direction: str | None = None, category: str | None = None,
                        description: str = "", account: str | None = None, counter_account: str | None = None,
                        status: str = "posted", counterparty: str = "", tags: list[str] | None = None,
                        source: str = "manual", ref: str = "", actor: str = "agent",
                        auto_reverse: bool = True) -> dict:
        """Post one journal entry.

        A simple entry touches a cash account and an income/expense/asset account:
            direction="out" -> debit expense account, credit cash (money leaves the cash account)
            direction="in"  -> debit cash, credit income account
        `account` is the *cash* side (bank/cash/credit-card...), `counter_account` is the category side.
        `category` is the friendly label used by budgets and reports.
        """
        d = parse_date(date)
        if amount is None:
            raise FinanceError("amount is required")
        cents = to_cents(amount)
        if cents <= 0:
            raise FinanceError("amount must be greater than zero")
        st = (status or "posted").strip().lower()
        if st not in STATUSES:
            raise FinanceError(f"status must be one of {', '.join(STATUSES)}")
        dr = (direction or "").strip().lower()
        if dr in ("debit", "expense", "out", "paid", "payment", "withdrawal", "spend"):
            dr = "out"
        elif dr in ("credit", "income", "in", "received", "deposit", "sale", "revenue"):
            dr = "in"
        else:
            raise FinanceError("direction must be 'in' or 'out'")

        cat = clean_text(category or ("income" if dr == "in" else "other"), 60)
        cash_id = self.resolve_account(account or ("bank" if dr == "in" else "cash"), default_type="asset")
        target_type = "income" if dr == "in" else "expense"
        if counter_account:
            counter = self.resolve_account(counter_account, default_type=target_type)
        else:
            # prefer an existing default account for the category (rent -> Rent) before creating one
            known = self._account_for_category(cat, target_type)
            counter = known or self.resolve_account(cat, default_type=target_type)

        now = today()
        tid = _nid("tx")
        self._x("INSERT INTO fin_transactions(id, date, description, category, account_id, amount_cents, direction, status, "
                "counterparty, source, ref, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, d, clean_text(description, 300), cat, cash_id, cents, dr, st,
                 clean_text(counterparty, 120), source, clean_text(ref, 120), now, now))

        # ---- journal lines: every entry must balance (debits == credits).
        # asset / expense accounts are debit-normal; liability / income / equity are credit-normal.
        #   money in : debit the cash account, credit the income account
        #   money out: debit the expense account, credit the cash account
        # A liability "cash" account (credit card) flips naturally: spending debits it, making the
        # liability balance grow (it is owed), and paying it off credits it back down.
        # The counter leg is always the expense/income side: debit for a spend, credit for income.
        # The cash leg is the opposite. A liability cash account (credit card) is credit-normal, so
        # spending on it debits the liability (it goes negative = money owed) and a payment credits it.
        counter_debit = (dr == "out")
        if counter_debit:
            self._x("INSERT INTO fin_lines(tx_id, account_id, debit_cents, credit_cents) VALUES (?,?,?,?)", (tid, counter, cents, 0))
            self._x("INSERT INTO fin_lines(tx_id, account_id, debit_cents, credit_cents) VALUES (?,?,?,?)", (tid, cash_id, 0, cents))
        else:
            self._x("INSERT INTO fin_lines(tx_id, account_id, debit_cents, credit_cents) VALUES (?,?,?,?)", (tid, counter, 0, cents))
            self._x("INSERT INTO fin_lines(tx_id, account_id, debit_cents, credit_cents) VALUES (?,?,?,?)", (tid, cash_id, cents, 0))
        self._tag(tid, tags or [])
        self.audit(actor, "add_transaction", "transaction", tid,
                   {"date": d, "amount": float(from_cents(cents)), "direction": dr, "category": cat, "account": cash_id})
        return self.get_transaction(tid)

    def get_transaction(self, tx_id: str) -> dict | None:
        t = self._one("SELECT * FROM fin_transactions WHERE id=?", (tx_id,))
        if not t:
            return None
        t["amount"] = float(from_cents(t["amount_cents"]))
        t["tags"] = [r["tag"] for r in self._all("SELECT tag FROM fin_tx_tags WHERE tx_id=?", (tx_id,))]
        t["lines"] = self._all("SELECT account_id, debit_cents, credit_cents FROM fin_lines WHERE tx_id=?", (tx_id,))
        return t

    def _tag(self, tx_id: str, tags: list[str]):
        for raw in tags or []:
            t = clean_text(raw, 40).lower()
            if not t:
                continue
            self._x("INSERT OR IGNORE INTO fin_tags(name, created) VALUES (?,?)", (t, _now()))
            self._x("INSERT OR IGNORE INTO fin_tx_tags(tx_id, tag) VALUES (?,?)", (tx_id, t))

    def list_transactions(self, period: str | None = None, start: str | None = None, end: str | None = None,
                          category: str | None = None, account: str | None = None, direction: str | None = None,
                          status: str | None = None, q: str | None = None, tag: str | None = None,
                          include_void: bool = False, limit: int = 100, as_of: str | None = None) -> list[dict]:
        # A bare search (q, tag, category, account) should look through the whole history; only a
        # time-based filter defaults to the current month.
        searching = bool(q or tag or category or account or direction or status)
        if period is None and not start and not end and searching:
            period = "all"
        p = period_for(period, start, end, as_of=as_of)
        sql = ("SELECT t.* FROM fin_transactions t "
               "WHERE t.date>=? AND t.date<? ")
        args: list = [p.start, p.end]
        if not include_void:
            sql += " AND t.status<>'void'"
        if status:
            sql += " AND t.status=?"
            args.append(status)
        if category:
            sql += " AND lower(t.category)=lower(?)"
            args.append(category)
        if account:
            sql += " AND t.account_id=?"
            args.append(account)
        if direction:
            sql += " AND t.direction=?"
            args.append(direction)
        if tag:
            sql += " AND t.id IN (SELECT tx_id FROM fin_tx_tags WHERE tag=?)"
            args.append(tag)
        if q:
            sql += " AND (lower(t.description) LIKE ? OR lower(t.counterparty) LIKE ? OR lower(t.category) LIKE ?)"
            like = f"%{q.lower()}%"
            args += [like, like, like]
        sql += " ORDER BY t.date DESC, t.id DESC LIMIT ?"
        args.append(int(limit))
        rows = self._all(sql, tuple(args))
        for r in rows:
            r["amount"] = float(from_cents(r["amount_cents"]))
        return rows

    def reverse_transaction(self, tx_id: str, reason: str = "", actor: str = "agent") -> dict:
        """Void a transaction by posting an equal and opposite entry. The original stays in the log."""
        t = self.get_transaction(tx_id)
        if not t:
            raise FinanceError(f"unknown transaction {tx_id!r}")
        if t["status"] == "void":
            raise FinanceError(f"transaction {tx_id} is already void")
        if t.get("reverses_id"):
            raise FinanceError("cannot reverse a reversal entry")
        if self._one("SELECT id FROM fin_transactions WHERE reverses_id=?", (tx_id,)):
            raise FinanceError(f"transaction {tx_id} was already reversed")
        self._x("UPDATE fin_transactions SET status='void', updated=?, description=? WHERE id=?",
                (time.strftime("%Y-%m-%d"), clean_text(t["description"], 300), tx_id))
        new = self.add_transaction(date=t["date"], amount=float(from_cents(t["amount_cents"])),
                                   direction=("out" if t["direction"] == "in" else "in"),
                                   category=t["category"], description=f"Reversal of {tx_id}: {reason}".strip(),
                                   account=t["account_id"], status="posted", counterparty=t.get("counterparty") or "",
                                   source="reversal", ref=tx_id, actor=actor, auto_reverse=False)
        self._x("UPDATE fin_transactions SET reverses_id=? WHERE id=?", (tx_id, new["id"]))
        self.audit(actor, "reverse_transaction", "transaction", tx_id, {"reason": reason, "reversal_id": new["id"]})
        return self.get_transaction(new["id"]) or new

    def update_transaction(self, tx_id: str, **fields) -> dict:
        """Edit a posted entry without losing history: the original is reversed and a new one posted."""
        t = self.get_transaction(tx_id)
        if not t:
            raise FinanceError(f"unknown transaction {tx_id!r}")
        if t["status"] == "void":
            raise FinanceError("cannot edit a void transaction")
        allowed = {"date", "amount", "direction", "category", "description", "account", "counterparty", "status", "tags"}
        unknown = set(fields) - allowed
        if unknown:
            raise FinanceError(f"unknown field(s) {sorted(unknown)}")
        merged = {
            "date": fields.get("date") or t["date"],
            "amount": fields.get("amount", t["amount"]),
            "direction": fields.get("direction") or t["direction"],
            "category": fields.get("category") or t["category"],
            "description": fields.get("description", t["description"]) or "",
            "account": fields.get("account") or t["account_id"],
            "counterparty": fields.get("counterparty", t.get("counterparty")) or "",
            "status": fields.get("status") or t["status"],
            "tags": fields.get("tags", t.get("tags") or []),
        }
        self.reverse_transaction(tx_id, reason="edited", actor="agent")
        new = self.add_transaction(actor="agent", **merged)
        self.audit("agent", "edit_transaction", "transaction", tx_id, {"new_id": new["id"], "fields": list(fields)})
        return new

    # ------------------------------------------------------------------ reporting
    def trial_balance(self, period: str | None = None, start: str | None = None, end: str | None = None) -> dict:
        """All lines must sum to zero debit vs credit; used as an internal control check."""
        p = period_for(period, start, end)
        rows = self._all(
            "SELECT l.account_id, a.name, a.type, COALESCE(SUM(l.debit_cents),0) d, COALESCE(SUM(l.credit_cents),0) c "
            "FROM fin_lines l JOIN fin_transactions t ON t.id=l.tx_id JOIN fin_accounts a ON a.id=l.account_id "
            "WHERE t.status='posted' AND t.date>=? AND t.date<? GROUP BY l.account_id, a.name, a.type", (p.start, p.end))
        total_d = sum(int(r["d"]) for r in rows)
        total_c = sum(int(r["c"]) for r in rows)
        return {"period": p.as_dict(), "balanced": total_d == total_c, "total_debit_cents": total_d,
                "total_credit_cents": total_c, "difference_cents": total_d - total_c,
                "accounts": [{"account": r["name"], "id": r["account_id"], "type": r["type"],
                              "debit": float(from_cents(int(r["d"]))), "credit": float(from_cents(int(r["c"])))} for r in rows]}

    def summary(self, period: str | None = "month", start: str | None = None, end: str | None = None,
                as_of: str | None = None, include_pending: bool = False) -> dict:
        """Income statement + cash movement for a period."""
        p = period_for(period, start, end, as_of=as_of)
        statuses = ("posted", "pending") if include_pending else ("posted",)
        q = ("SELECT direction, category, SUM(amount_cents) c, COUNT(*) n FROM fin_transactions "
             "WHERE date>=? AND date<? AND status IN (%s) GROUP BY direction, category" % ",".join("?" * len(statuses)))
        rows = self._all(q, (p.start, p.end, *statuses))
        income: dict[str, int] = {}
        expense: dict[str, int] = {}
        for r in rows:
            bucket = income if r["direction"] == "in" else expense
            bucket[r["category"] or "other"] = bucket.get(r["category"] or "other", 0) + int(r["c"])
        total_in = sum(income.values())
        total_out = sum(expense.values())
        return {
            "period": p.as_dict(),
            "income_cents": total_in, "expenses_cents": total_out, "net_cents": total_in - total_out,
            "income": float(from_cents(total_in)), "expenses": float(from_cents(total_out)),
            "net": float(from_cents(total_in - total_out)),
            "savings_rate_pct": round((total_in - total_out) / total_in * 100, 1) if total_in else None,
            "by_income": {k: float(from_cents(v)) for k, v in sorted(income.items(), key=lambda kv: -kv[1])},
            "by_expense": {k: float(from_cents(v)) for k, v in sorted(expense.items(), key=lambda kv: -kv[1])},
            "transaction_count": sum(int(r["n"]) for r in rows),
        }

    def monthly_summary(self, months: int = 12, as_of: str | None = None) -> list[dict]:
        """Month-by-month income, expense and net (most recent last)."""
        p = period_for("month", as_of=as_of)
        cur = p.start[:7]
        # walk back `months` months from the current one
        y, m = int(cur[:4]), int(cur[5:7])
        out = []
        for i in range(months - 1, -1, -1):
            mm = m - i
            yy = y
            while mm <= 0:
                mm += 12
                yy -= 1
            mp = period_for(f"{yy}-{mm:02d}")
            s = self.summary(start=mp.start, end=mp.end)
            out.append({"month": mp.label, "income": s["income"], "expenses": s["expenses"], "net": s["net"],
                        "income_cents": s["income_cents"], "expenses_cents": s["expenses_cents"], "net_cents": s["net_cents"]})
        return out

    def net_worth(self, as_of: str | None = None) -> dict:
        """Assets minus liabilities, from every account's current balance."""
        assets = 0
        liabilities = 0
        detail = []
        for a in self.account_list():
            bal = self.account_balance(a["id"], as_of=as_of)
            c = bal["balance_cents"]
            if a["type"] == "asset":
                assets += c
            elif a["type"] == "liability":
                liabilities += -c if c < 0 else c
            detail.append({"account": a["name"], "type": a["type"], "balance": float(from_cents(c))})
        return {"assets_cents": assets, "liabilities_cents": liabilities,
                "net_worth_cents": assets - liabilities,
                "assets": float(from_cents(assets)), "liabilities": float(from_cents(liabilities)),
                "net_worth": float(from_cents(assets - liabilities)), "accounts": detail}

    def cash_position(self, as_of: str | None = None) -> dict:
        """Liquid cash: asset accounts that hold cash (not receivable/inventory) less credit balances owed."""
        rows = []
        total = 0
        for a in self.account_list():
            if a["type"] not in ("asset", "liability") or a["id"] in ("receivable", "inventory"):
                continue
            bal = self.account_balance(a["id"], as_of=as_of)
            c = bal["balance_cents"]
            if a["type"] == "liability":
                c = -abs(c)
            total += c
            rows.append({"account": a["name"], "balance_cents": c, "balance": float(from_cents(c))})
        return {"cash_cents": total, "cash": float(from_cents(total)), "accounts": rows}

    # ------------------------------------------------------------------ budgets
    def set_budget(self, category: str, limit: float, period: str = "monthly", rollover: bool = False,
                   note: str = "", actor: str = "agent") -> dict:
        cat = clean_text(category, 60)
        if not cat:
            raise FinanceError("category is required")
        per = (period or "monthly").strip().lower()
        if per not in ("monthly", "weekly", "quarterly", "yearly"):
            raise FinanceError("budget period must be monthly, weekly, quarterly or yearly")
        if per != "monthly":
            raise FinanceError("budgets are set per month; use 'monthly' and scale the limit")
        cents = to_cents(limit)
        if cents < 0:
            raise FinanceError("budget limit cannot be negative")
        now = today()
        existing = self._one("SELECT * FROM fin_budgets WHERE lower(category)=lower(?) AND period=?", (cat, per))
        if existing:
            self._x("UPDATE fin_budgets SET limit_cents=?, rollover=?, note=?, updated=? WHERE id=?",
                    (cents, int(bool(rollover)), clean_text(note, 200), now, existing["id"]))
            bid = existing["id"]
            action = "update_budget"
        else:
            bid = _nid("bud")
            self._x("INSERT INTO fin_budgets(id, category, period, limit_cents, rollover, start_date, end_date, note, created, updated) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (bid, cat, per, cents, int(bool(rollover)), None, None, clean_text(note, 200), now, now))
            action = "create_budget"
        self.audit(actor, action, "budget", bid, {"category": cat, "limit": float(from_cents(cents)), "rollover": rollover})
        return self.get_budget(cat) or {}

    def get_budget(self, category: str) -> dict | None:
        r = self._one("SELECT * FROM fin_budgets WHERE lower(category)=lower(?) AND period='monthly'", (category,))
        if r:
            r["limit"] = float(from_cents(r["limit_cents"]))
        return r

    def delete_budget(self, category: str) -> bool:
        r = self.get_budget(category)
        if not r:
            return False
        self._x("DELETE FROM fin_budgets WHERE id=?", (r["id"],))
        self.audit("agent", "delete_budget", "budget", r["id"], {"category": category})
        return True

    def budgets(self) -> list[dict]:
        rows = self._all("SELECT * FROM fin_budgets ORDER BY category")
        for r in rows:
            r["limit"] = float(from_cents(r["limit_cents"]))
        return rows

    def budget_status(self, month: str | None = None, as_of: str | None = None) -> list[dict]:
        """Actual vs budget for a month (default: current month), with carry-over applied when set.

        Variance is spend - limit: positive = over budget (unfavourable), negative = under (favourable).
        `pct_used` is spend/limit. Status is on track / at risk (>= 80% and some budget left)
        / over budget (> 100%, i.e. spend exceeds the limit).
        """
        p = period_for(month or "month", as_of=as_of)
        out = []
        for b in self.budgets():
            spent = self._all(
                "SELECT COALESCE(SUM(amount_cents),0) s FROM fin_transactions WHERE direction='out' AND status='posted' "
                "AND lower(category)=lower(?) AND date>=? AND date<?", (b["category"], p.start, p.end))
            actual = int(spent[0]["s"] or 0) if spent else 0
            limit = int(b["limit_cents"])
            # carry-over: add the unused (or subtract overspend) of the previous month, capped at one month
            carry = 0
            if b["rollover"]:
                prev = p.prev()
                prev_spent = self._all(
                    "SELECT COALESCE(SUM(amount_cents),0) s FROM fin_transactions WHERE direction='out' AND status='posted' "
                    "AND lower(category)=lower(?) AND date>=? AND date<?", (b["category"], prev.start, prev.end))
                prev_actual = int(prev_spent[0]["s"] or 0) if prev_spent else 0
                carry = max(-limit, min(limit, limit - prev_actual))
            effective = limit + carry
            variance = actual - effective
            pct = (actual / effective * 100) if effective else None
            status = "on track"
            if effective > 0 and actual >= effective:
                status = "over budget"   # at or beyond the limit: nothing is left to spend
            elif pct is not None and pct >= 80:
                status = "at risk"
            out.append({
                "category": b["category"], "limit": float(from_cents(limit)), "carryover": float(from_cents(carry)),
                "effective_limit": float(from_cents(effective)), "spent": float(from_cents(actual)),
                "remaining": float(from_cents(effective - actual)), "variance": float(from_cents(variance)),
                "pct_used": round(pct, 1) if pct is not None else None, "status": status,
                "limit_cents": limit, "spent_cents": actual, "effective_cents": effective,
                "remaining_cents": effective - actual, "variance_cents": variance,
                "month": p.label,
            })
        return out

    def unbudgeted_spend(self, month: str | None = None, as_of: str | None = None) -> dict:
        """Spend in categories that have no budget line, the biggest source of 'where did it go'."""
        p = period_for(month or "month", as_of=as_of)
        budgeted = {b["category"].lower() for b in self.budgets()}
        rows = self._all(
            "SELECT lower(category) c, SUM(amount_cents) s FROM fin_transactions WHERE direction='out' AND status='posted' "
            "AND date>=? AND date<? GROUP BY lower(category)", (p.start, p.end))
        items = [{"category": r["c"], "spent": float(from_cents(int(r["s"])))} for r in rows
                 if r["c"] not in budgeted]
        return {"period": p.as_dict(), "total": round(sum(i["spent"] for i in items), 2), "items": items}

    def budget_alerts(self, month: str | None = None, threshold: float = 80.0) -> list[dict]:
        """Budgets at/over `threshold` percent, for scheduled check-ins."""
        return [b for b in self.budget_status(month) if b["pct_used"] is not None and b["pct_used"] >= threshold]

    # ------------------------------------------------------------------ recurring
    def add_recurring(self, name: str, amount: float, direction: str, frequency: str = "monthly",
                      category: str | None = None, account: str | None = None, next_date: str | None = None,
                      day_of_month: int | None = None, note: str = "", actor: str = "agent") -> dict:
        nm = clean_text(name, 100)
        if not nm:
            raise FinanceError("name is required")
        f = (frequency or "monthly").strip().lower()
        if f not in FREQUENCIES:
            raise FinanceError(f"frequency must be one of {', '.join(FREQUENCIES)}")
        dr = (direction or "").strip().lower()
        if dr in ("expense", "out", "payment", "paid"):
            dr = "out"
        elif dr in ("income", "in", "receive", "received"):
            dr = "in"
        else:
            raise FinanceError("direction must be 'in' or 'out'")
        cents = to_cents(amount)
        if cents <= 0:
            raise FinanceError("amount must be greater than zero")
        nd = parse_date(next_date or today())
        rid = _nid("rec")
        self._x("INSERT INTO fin_recurring(id, name, category, account_id, amount_cents, direction, frequency, next_date, "
                "day_of_month, active, note, created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, nm, clean_text(category or ("income" if dr == "in" else "other"), 60),
                 self.resolve_account(account, default_type="asset" if dr == "in" else "asset"),
                 cents, dr, f, nd, int(day_of_month) if day_of_month else int(nd[8:10]), 1, clean_text(note, 200), time.strftime("%Y-%m-%d")))
        self.audit(actor, "create_recurring", "recurring", rid, {"name": nm, "amount": float(from_cents(cents)), "frequency": f})
        return self.get_recurring(rid)

    def get_recurring(self, rid: str) -> dict | None:
        r = self._one("SELECT * FROM fin_recurring WHERE id=?", (rid,))
        if r:
            r["amount"] = float(from_cents(r["amount_cents"]))
        return r

    def recurring_list(self, active_only: bool = True) -> list[dict]:
        q = "SELECT * FROM fin_recurring" + (" WHERE active=1" if active_only else "") + " ORDER BY next_date"
        rows = self._all(q)
        for r in rows:
            r["amount"] = float(from_cents(r["amount_cents"]))
        return rows

    def delete_recurring(self, rid: str) -> bool:
        if not self.get_recurring(rid):
            return False
        self._x("UPDATE fin_recurring SET active=0 WHERE id=?", (rid,))
        self.audit("agent", "delete_recurring", "recurring", rid)
        return True

    def upcoming_recurring(self, days: int = 30, as_of: str | None = None) -> list[dict]:
        """Recurring items due in the next `days` days, with their due date advanced as needed."""
        ref = parse_date(as_of)
        cutoff = _add_days(ref, days)
        out = []
        for r in self.recurring_list():
            nd = r["next_date"]
            if nd > cutoff:
                break
            out.append({"id": r["id"], "name": r["name"], "amount": r["amount"], "direction": r["direction"],
                        "category": r["category"], "due": nd, "frequency": r["frequency"]})
        return out

    def post_recurring(self, as_of: str | None = None, actor: str = "system") -> list[dict]:
        """Post every active recurring item that is due on or before as_of, then advance its next date."""
        ref = parse_date(as_of)
        due = self._all("SELECT * FROM fin_recurring WHERE active=1 AND next_date<=? ORDER BY next_date", (ref,))
        posted = []
        for r in due:
            tx = self.add_transaction(date=r["next_date"], amount=float(from_cents(r["amount_cents"])),
                                      direction=r["direction"], category=r["category"], description=r["name"],
                                      account=r["account_id"], status="posted", counterparty=r["name"],
                                      source="recurring", ref=r["id"], actor=actor)
            nxt = _advance(r["next_date"], r["frequency"])
            self._x("UPDATE fin_recurring SET next_date=?, last_posted=? WHERE id=?", (nxt, r["next_date"], r["id"]))
            posted.append(tx)
        if posted:
            self.audit(actor, "post_recurring", "recurring", "batch", {"count": len(posted)})
        return posted

    # ------------------------------------------------------------------ goals
    def add_goal(self, name: str, target: float, target_date: str | None = None, account: str | None = None,
                 note: str = "", actor: str = "agent") -> dict:
        nm = clean_text(name, 100)
        if not nm:
            raise FinanceError("goal name is required")
        cents = to_cents(target)
        if cents <= 0:
            raise FinanceError("target must be greater than zero")
        gid = _nid("goal")
        self._x("INSERT INTO fin_goals(id, name, target_cents, target_date, account_id, note, created, active) VALUES (?,?,?,?,?,?,?,1)",
                (gid, nm, cents, parse_date(target_date) if target_date else None,
                 self.resolve_account(account, default_type="asset") if account else "savings",
                 clean_text(note, 200), time.strftime("%Y-%m-%d")))
        self.audit(actor, "create_goal", "goal", gid, {"name": nm, "target": float(from_cents(cents))})
        return self.get_goal(gid)

    def get_goal(self, gid: str) -> dict | None:
        return self._one("SELECT * FROM fin_goals WHERE id=?", (gid,))

    def goals(self) -> list[dict]:
        rows = self._all("SELECT * FROM fin_goals WHERE active=1 ORDER BY target_date")
        for r in rows:
            r["target"] = float(from_cents(r["target_cents"]))
            bal = self.account_balance(r["account_id"]) if r["account_id"] else None
            current = max(0, bal["balance_cents"]) if bal else 0
            r["current"] = float(from_cents(current))
            r["pct"] = round(current / r["target_cents"] * 100, 1) if r["target_cents"] else None
        return rows

    # ------------------------------------------------------------------ audit / export
    def audit_log(self, limit: int = 50) -> list[dict]:
        return self._all("SELECT * FROM fin_audit ORDER BY id DESC LIMIT ?", (int(limit),))

    def export_csv(self, what: str = "transactions", period: str | None = None) -> str:
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        if what == "budgets":
            w.writerow(["category", "limit", "spent", "remaining", "pct_used", "status", "month"])
            for b in self.budget_status(period):
                w.writerow([b["category"], b["limit"], b["spent"], b["remaining"], b["pct_used"], b["status"], b["month"]])
        elif what == "summary":
            s = self.summary(period)
            w.writerow(["period", "income", "expenses", "net", "savings_rate_pct"])
            w.writerow([s["period"]["label"], s["income"], s["expenses"], s["net"], s["savings_rate_pct"]])
        else:
            w.writerow(["id", "date", "description", "category", "direction", "amount", "account", "status", "counterparty", "tags"])
            for t in self.list_transactions(period=period, limit=5000):
                w.writerow([t["id"], t["date"], t["description"], t["category"], t["direction"], t["amount"],
                            t["account_id"], t["status"], t.get("counterparty") or "", ",".join(t.get("tags") or [])])
        return buf.getvalue()


# ---------------------------------------------------------------------- helpers
def _slug_id(name: str) -> str:
    import re
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s or "account"


def _add_days(d: str, n: int) -> str:
    from datetime import date, timedelta
    return (date.fromisoformat(d) + timedelta(days=n)).isoformat()


def _advance(d: str, frequency: str) -> str:
    """Next occurrence of a recurring item strictly after d."""
    from datetime import date, timedelta
    x = date.fromisoformat(d)
    f = frequency.lower()
    if f == "daily":
        return (x + timedelta(days=1)).isoformat()
    if f == "weekly":
        return (x + timedelta(days=7)).isoformat()
    if f == "biweekly":
        return (x + timedelta(days=14)).isoformat()
    if f == "quarterly":
        from .money import add_months
        return add_months(x, 3).isoformat()
    if f == "yearly":
        from .money import add_months
        return add_months(x, 12).isoformat()
    from .money import add_months
    return add_months(x, 1).isoformat()
