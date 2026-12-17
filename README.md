[![CI](https://github.com/qezawat-a/bitunix-ai-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/qezawat-a/bitunix-ai-agent/actions/workflows/ci.yml)


# Bitunix AI Futures Agent

An AI trading agent wired into your Bitunix futures account. Talk to it on **Telegram**, **Slack**, the **terminal**, or from your own **Android app** over HTTP/WebSocket.

Built straight from the official Bitunix futures docs (snapshot of all 50 pages in `docs_snapshot/`):

| Area | Covered |
|---|---|
| REST endpoints | **35 / 35** (TP/SL 7, Account 7, Market 7, Position 3, Trade 11) |
| Request params | every one, with type, requirement, enums and conditional rules |
| Response fields | every one (documented in the spec, normalized where the live API differs) |
| WebSocket | ping, login, subscribe, unsubscribe + all 10 channels (depth, tickers, ticker, price, kline ×30, trade, balance, position, order, tpsl) |
| Error codes | all 79, each with a fix hint the agent uses to correct itself |
| Changelog | 2026-10-27 kline `startTime` removal, 2026-10-15 `MARK_PRICE` klines, 2026-10-08 open-time semantics, 2026-06-15 WS 5 msg/s limit |

`PARAMETERS.md` lists every endpoint, parameter, enum, rule, response field and push field. `tests/test_spec_vs_docs.py` fails if a single one is missing or differs from the docs.

## Code quality and reviews

See [contributing / rollout](CONTRIBUTING.md), [review standards](code-review-standards.md) and
[the quick checklist](code-review-quick-checklist.md). CI runs offline tests on Python 3.10/3.12, real PostgreSQL
regressions, scoped lint/types/formatting, secrets/dependency checks and Docker smoke tests.
Required independent approvals and protected main are configured as described in `CONTRIBUTING.md`.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                                    # fill in keys
python -m pytest                                        # offline by default; live tests are opt-in
python -m bitunix_agent --check                         # verifies keys, signature, permissions
python -m bitunix_agent --cli                           # chat in the terminal
python -m bitunix_agent --finance                       # finance dashboard (no LLM, no keys)
python -m bitunix_agent                                 # Telegram + Slack + HTTP API together
```

Docker: `docker compose up -d --build`

**Android / Termux:** `bash install_termux.sh`. Every dependency is pure Python (Starlette instead of FastAPI, plain-HTTP LLM calls), so nothing needs Rust or a C compiler. Slack is optional (`requirements-slack.txt`). Run with `termux-wake-lock` so Android doesn't kill it.

**Start with `DRY_RUN=true`.** Every order is validated and built exactly as it would be sent, but nothing reaches Bitunix. Say "turn dry run off" (or set `DRY_RUN=false`) when you are happy.

## What you can say

- `long BTC with 100 USDT margin at 20x, SL 58500, TP 63000`
- `short ETH risking 1% of my balance, stop at 3420`
- `ladder 5 limit buys on SOL between 150 and 140, total 2000 USDT`
- `close half my BTC long` · `close everything` · `reverse my ETH position`
- `move my stop to breakeven` · `trail my BTC stop 1.5% after 64000`
- `analyze BTC on 15m, 1h, 4h, 1d and give me a plan`
- `top gainers with volume over 10M` · `most negative funding right now`
- `alert me if ETH mark drops below 3000` · `every hour check my positions and report`
- `what's my win rate this month?` · `show the raw history of TP/SL orders`
- Persian works too: `یک لانگ بیت‌کوین با ۵۰ دلار و لوریج ۱۰ باز کن`

## Finance & budgets

The same agent also keeps the books. A complete double-entry ledger, monthly budgets, cash-flow analysis and a
plain-language dashboard live in `bitunix_agent/finance/`, shared by chat, the HTTP API and the terminal.

```bash
python -m bitunix_agent --finance                       # this month's dashboard
python -m bitunix_agent --finance --period 2026-02      # a specific month (or quarter, year, ytd, last_month, all)
python -m bitunix_agent --finance --report csv --period 2026-02   # dump transactions as CSV
python -m bitunix_agent --finance --report forecast     # what the next months look like
```

Say in chat (Telegram/Slack/CLI), or call the tool directly:

| You say | It does |
|---|---|
| `record 1200 rent paid by bank` | double-entry transaction, category `rent`, account `bank` |
| `invoice paid: 5000 into sales` | income entry |
| `set marketing budget to 300 a month` | monthly budget, warns at 80 % and when over |
| `how are we doing this month?` | income, expenses, net, savings rate, budget status |
| `what did we spend on software in February?` | filtered list with a total |
| `forecast the next 3 months` | average of recent months with a ±1σ band and runway |
| `what if marketing goes up 20%?` | scenario: new net and savings rate |
| `are we over budget?` / `where did the money go?` | budget status and unbudgeted spend |
| `oops, that 350 was 250` | `finance_edit_transaction` reverses the old entry and posts the corrected one |
| `export transactions to CSV` | CSV for the period |

**How the ledger stays honest**
- Every transaction is a balanced journal entry in `fin_transactions` + `fin_lines` (assets/expenses debit-normal,
  liabilities/income credit-normal; credit cards show as negative). `finance_trial_balance` proves debits = credits.
- Corrections never edit history: `finance_reverse_transaction` voids the original and posts an opposite entry,
  `finance_edit_transaction` does reverse + re-post. Every write lands in `fin_audit`.
- Amounts are integers in minor units (`Decimal`/cents), never floats; 1,250.505 rounds half-up exactly once.
- Categories map onto the seeded chart of accounts (`cash`, `bank`, `savings`, `credit-card`, `loan`, `receivable`,
  `payable`, income/expense accounts) — you can still use any category name; it gets an account on first use.
- Budgets are monthly per category: `on track`, `at risk` at ≥ 80 % used, `over budget` at ≥ 100 % (nothing left).
  `rollover=true` carries last month's unspent amount (capped at one month's limit) into this month.
- Recurring items (rent, salary) are posted when due by `finance_post_recurring`; the background monitor also does it
  hourly and announces what it posted. Add with `finance_add_recurring`.

**HTTP API** (bearer `API_TOKEN`): `GET /v1/finance/overview`, `/summary?period=`, `/trend`, `/forecast`,
`/transactions?period=&category=&account=&direction=&q=`, `/budgets?month=`, `/categories`;
`POST /v1/finance/transactions`, `POST /v1/finance/budgets`.

**Tool names** (also visible in `GET /v1/tools`): `add_transaction`, `add_transactions_bulk`,
`finance_list_transactions`, `finance_reverse_transaction`, `finance_edit_transaction`, `finance_summary`,
`finance_compare`, `finance_trend`, `finance_forecast`, `finance_runway`, `finance_burn`, `finance_what_if`,
`finance_insights`, `finance_trial_balance`, `finance_net_worth`, `finance_cash_position`, `finance_set_budget`,
`finance_delete_budget`, `finance_budget_status`, `finance_add_recurring`, `finance_list_recurring`,
`finance_post_recurring`, `finance_add_goal`, `finance_export_csv`, `finance_audit_log`, `finance_overview`,
`finance_categories`.

**Assumptions**: one currency per deployment (no FX), cash-basis (no accruals), monthly budgets only, forecasts are
averages of recent active months with a ±1 standard-deviation band (not a prediction — it says so in the reply),
`based_on_months` tells you how much history it had. The ledger lives in the same SQLite/Postgres database as the
agent (`DB_PATH`/`DATABASE_URL`); set `FINANCE_DB_PATH` to keep it in a separate file.

## How it thinks

```
chat (Telegram/Slack/Android/CLI)
   └─ Agent (LLM tool loop, memory per chat, "never say I can't" policy)
        ├─ 35 api_* tools  ← generated from the official spec (every parameter + enum)
        ├─ smart tools     ← open/close/TP-SL/trailing/ladder/sizing/analysis/scanners/alerts/schedules
        ├─ ToolExecutor    ← confirmations, journal, error → hint → retry
        └─ TradingEngine   ← HEDGE vs ONE_WAY, rounding, leverage, chunking, TP/SL checks, risk rails
             ├─ BitunixREST  (validation → exact signing → rate limits → safe retries → normalization)
             └─ BitunixWS    (login, ping, 5 msg/s throttle, 300-channel sharding, reconnect, live state)
```

### Never "I can't"
Every failure comes back to the model as a structured error with the official message and a concrete fix (`hint`). The system prompt forbids "I can't"; the agent fixes parameters, switches tools, reads `api_docs`, or offers the closest alternative. Guard-rail violations return an **adjusted plan** (e.g. "20x instead of 50x", "qty 0.012 to keep risk at 1%"), never a flat refusal. If the user explicitly overrides, the agent can pass `skip_risk=true`.

### Safety you control
- `CONFIRM_TRADES=always|never|above` — the agent shows a ticket and waits for "yes" (`confirm_action`).
- Kill switch, max leverage, max notional, max risk per trade, daily loss limit, stop-loss requirement, symbol allow list.
- Every exchange action is journaled in SQLite (`trade_journal` tool, `/v1/journal`).
- The brain must be able to call tools. `LLM_MODEL=auto` only accepts a model that answers with a real `tool_calls` response and skips chat-only ones; with no tool-capable model the agent refuses instead of inventing balances, positions or prices.
- Telegram/Slack allow lists by user id; HTTP API protected by a bearer token.
- POST requests are never blindly re-sent after a network error; every order carries a clientId so state can be checked.

## Doc vs live-API differences handled for you
Verified against the live API on 2026-11-26:
- `get_funding_rate` returns an object (doc example shows a list) and the rate in **percent** units; history returns plain fractions.
- `get_kline` returns newest-first with string times → normalized to oldest-first integer ms.
- `defaultMarginMode` comes back as `"1"`/`"2"`.
- TP/SL stop types: table says `MARK_PRICE`/`LAST_PRICE`, some examples say `MARK`/`LAST` → both accepted, full names sent.
- `cancel_orders` table lists `orderId/clientId` at top level; they belong inside `orderList` items.
- `cancel_all_orders` returns `orderId` while the table says `id` → both keys provided.
- WS `unsubscribe`: the example uses `channel`, the table uses `ch` → only the table form `ch` is sent.
- `get_kline` REST interval `3m`: not in the docs table, but the live API serves it and the WS kline docs list `3min` → kept as a documented deviation (see the note in `spec_generated.py`).
- HEDGE close follows the official table (close long = `BUY`+`CLOSE`+`positionId`). If Bitunix rejects it with `10002` or `10008`, the engine retries with the opposite side + `reduceOnly=true` (a rejected request executes nothing).

## When Bitunix updates the docs
```bash
python tools/fetch_docs.py     # re-download all 50 pages
python tools/gen_spec.py       # rebuild spec + typed methods
python tools/gen_parameters_md.py
pytest                         # tells you exactly which field changed
```
New endpoints are reachable immediately through the `raw_request` tool.

## Interfaces

**Telegram**: create a bot with @BotFather, set `TELEGRAM_BOT_TOKEN`, send `/start` once to see your user id, put it in `TELEGRAM_ALLOWED_USER_IDS`, restart. Commands: `/status /positions /kill /dryrun on|off /reset`.

**Slack**: create an app, enable Socket Mode (app token `xapp-…` with `connections:write`), bot scopes `app_mentions:read chat:write im:history im:read im:write`, subscribe to `app_mention` and `message.im`, install, set both tokens.

**Android**: see `ANDROID.md`. The server exposes `/v1/chat`, `/v1/tools/{name}`, `/v1/confirm/{id}`, `/v1/stream` (live pushes) and status at `/health`.

**Any OpenAI-compatible app (e.g. Agent Trader)**: J-Rock also speaks the OpenAI API, so any app that takes a
"Base URL + API key" can use J-Rock as its brain:

| Field in the app | Value |
|---|---|
| Base URL | `https://your-domain` (e.g. your Railway domain, no port) |
| API key | your `API_TOKEN` |
| Model | `j-rock` |

Endpoints: `GET /v1/models`, `POST /v1/chat/completions`. J-Rock keeps its own memory, so only the newest user message is used.

## Files
```
bitunix_agent/
  exchange/   spec_generated.py (from docs) · endpoints_generated.py (35 typed methods) · rest.py · ws.py · ws_spec.py
              signing.py · validation.py · errors.py · constants.py · symbols.py · rate_limit.py
  engine/     trading.py · risk.py · indicators.py · monitor.py
  agent/      core.py · tools.py · llm.py
  interfaces/ telegram_bot.py · slack_bot.py · http_api.py
  storage/    db.py
  finance/    ledger.py (double-entry ledger, budgets, recurring, goals, audit) · analysis.py (compare, trend, forecast, runway, what-if, insights)
              money.py · tools.py (agent tools) · cli.py (dashboard/report)
docs_snapshot/  official pages as text + parsed tables
tools/          fetch_docs.py · gen_spec.py · gen_parameters_md.py
tests/          spec-vs-docs, signing, every endpoint request, validation, engine, agent loop, LLM adapters, HTTP API, live public
```

Trading futures with leverage can lose more than you expect quickly. The analysis tools give opinions from data, not guarantees.


## J-Rock as a full agent (everything from chat, no .env needed)

Talk to it in Telegram or Slack:

| You say | It does |
|---|---|
| `set LLM_PROVIDER=deepseek` then `set LLM_API_KEY=sk-...` | sets its brain (works even before it has an LLM) |
| `set BITUNIX_API_KEY=...`, `set DRY_RUN=false`, `settings`, `restart` | any setting, stored in data/agent.db |
| "learn this skill: ..." / "install the skill at <url>" | saves a markdown skill, follows it when relevant |
| "add the MCP server https://host/mcp with token X" / "add MCP: npx -y @modelcontextprotocol/server-filesystem /sdcard" | connects it, its tools become J-Rock's tools |
| "make a tool that ..." | writes a Python tool, loads it, tests it |
| "review your code", "fix the bug in X", "clone github.com/me/app and fix its tests" | reads, edits, runs tests, commits and pushes |

Telegram and Slack are **fail-closed**: a bot with an empty allow-list answers nobody and tells the sender their id
and the exact `TELEGRAM_ALLOWED_USER_IDS=<id>` / `SLACK_ALLOWED_USER_IDS=<id>` line to set. Set that before you expose
the bot; the first stranger who messages a public bot never becomes its owner.
The HTTP API refuses remote requests until you `set API_TOKEN=...` because it can run code.
**Treat `API_TOKEN` as a single-operator/admin credential, not a multi-user login.** All holders share the account
and can select any `app:<label>` chat; labels are not an authorization boundary. HTTP clients cannot select
Telegram or Slack namespaces. Live tool calls honor confirmation tickets; an authenticated operator can explicitly
bypass a ticket with `"_confirm": true` or `?confirm=true`. Host-execution tools require tickets when live,
but `set_setting` remains available without one and `DRY_RUN` is not a host-code sandbox.
For WebSockets, use an Authorization header or send `{"type":"auth","token":"..."}` as the first message within
five seconds. Legacy query tokens are deprecated: disabling app access logs does not redact reverse-proxy logs.
PostgreSQL TLS verifies certificates by default, including `sslmode=require`; invalid certificates fail closed.
Shell timeouts terminate the command's ordinary process group, but deliberately detached code needs OS-level isolation.
On Railway, set `DATABASE_URL` (Neon/Postgres) or attach a Volume at `/app/data` so settings, skills and MCP servers
survive redeploys, and `set GITHUB_TOKEN=...` so J-Rock can push its own fixes (Railway then redeploys).


## Railway: variables to set

| Variable | Needed | What to put |
|---|---|---|
| `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL` (+ `LLM_BASE_URL` for `custom`) | yes | the brain. It must be able to emit `tool_calls` — `LLM_MODEL=auto` probes the gateway and skips chat-only models |
| `BITUNIX_API_KEY`, `BITUNIX_SECRET_KEY` | for trading | Bitunix API keys (Futures permission) |
| `DRY_RUN` | yes | `true` = simulate, `false` = real orders |
| `TELEGRAM_BOT_TOKEN` | for Telegram | from @BotFather. Only ONE copy of the bot may run (stop Termux if Railway runs it) |
| `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` | for Slack | `xoxb-...` and `xapp-...` |
| `API_TOKEN` | yes when you have a domain | long random secret, protects the API |
| `API_HOST` | no | leave empty or `0.0.0.0`, never your domain |
| `DATABASE_URL` | recommended | Neon/Postgres URL: memory, settings, skills and MCP survive redeploys |
| `GITHUB_TOKEN` | for self-coding | classic token with `repo` scope, so J-Rock can push its own fixes |
| `TELEGRAM_PROXY`, `SLACK_PROXY`, `BITUNIX_PROXY`, `TELEGRAM_API_URL` | no | leave empty on Railway (they're for Iran/Termux) |

Domain: Railway > Settings > Networking > Custom domain, target port `8080`. Check `https://your-domain/health`:
it shows the WebSocket state, whether keys are set and which database is in use (`db.backend`).

Without `DATABASE_URL`, attach a Volume at `/app/data` instead, or everything set from chat is lost on redeploy.
