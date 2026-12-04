# J-Rock: AI Toobit Futures Agent

An AI trading agent wired into your **Toobit USDT-M perpetual futures** account. Talk to it on **Telegram**, **Slack**, the
**terminal**, from your own **Android app** over HTTP/WebSocket, from any **OpenAI-compatible app**, or through its **MCP server**.

Built on the official Toobit API docs (https://api-docs.toobit.com):

| Area | Covered |
|---|---|
| Orders | **API v2** `/api/v2/futures/*`: new / batch (JSON body) / update / cancel / query orders, open + history orders, user trades |
| Plan orders | **v2** `algo-order` `STOP` / `STOP_MARKET`: place, list, update, cancel |
| TP/SL | create with v1 `position/trading-stop` (the v2 docs say there is no v2 creation endpoint); list / update (incl. switch to LIMIT) / cancel on **v2** algo orders |
| Leverage | **v2** `POST /api/v2/futures/leverage` |
| v1 only (no v2 equivalent) | market data (`/quote/v1/*`, exchangeInfo, funding, risk limits, time), balance, positions, history positions, leverage/margin query, margin type, position margin, commission rate, flash close, listenKey |
| WebSocket | public ticker / tickers / mark price / trade / depth / kline, private balance / position / order / TP-SL (user data stream) |
| Error codes | the full official USDT-M table, each with a fix hint the agent uses to correct itself |

The package directory is still called `bitunix_agent` (and `python -m bitunix_agent` still starts it): renaming it would
break existing Railway/Docker/Termux start commands and the self-update restart, so it was kept. There is no Bitunix code left.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                                    # fill in keys
pytest                                                  # offline mocks + live public Toobit API
python -m bitunix_agent --check                         # verifies keys, signature, permissions
python -m bitunix_agent --cli                           # chat in the terminal
python -m bitunix_agent                                 # Telegram + Slack + HTTP API together
```

Docker: `docker compose up -d --build`

**Android / Termux:** `bash install_termux.sh`. Every dependency is pure Python (Starlette instead of FastAPI, plain-HTTP LLM calls), so nothing needs Rust or a C compiler. Slack is optional (`requirements-slack.txt`). Run with `termux-wake-lock` so Android doesn't kill it.

**Start with `DRY_RUN=true`.** Every order is validated and built exactly as it would be sent, but nothing reaches Toobit. Say "turn dry run off" (or set `DRY_RUN=false`) when you are happy.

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

## How it thinks

```
chat (Telegram/Slack/Android/CLI)
   └─ Agent (LLM tool loop, memory per chat, "never say I can't" policy)
        ├─ api_* tools     ← one per Toobit call (exchange/toobit/tool_spec.py), each naming its v2/v1 endpoint
        ├─ smart tools     ← open/close/TP-SL/trailing/ladder/sizing/analysis/scanners/alerts/schedules
        ├─ ToolExecutor    ← confirmations, journal, error → hint → retry
        └─ TradingEngine   ← HEDGE only, rounding, leverage, chunking, TP/SL checks, risk rails
             ├─ ToobitREST   (symbols, base coin ↔ contracts, HMAC signing incl. v2 JSON bodies, clock sync,
             │                weight + order rate limits, 429 back-off, safe retries, DRY_RUN)
             └─ ToobitWS     (public streams, listenKey user stream with keepalive, reconnect, live state)
```

### Never "I can't"
Every failure comes back to the model as a structured error with the official message and a concrete fix (`hint`). The system prompt forbids "I can't"; the agent fixes parameters, switches tools, reads `api_docs`, or offers the closest alternative. Guard-rail violations return an **adjusted plan** (e.g. "20x instead of 50x", "qty 0.012 to keep risk at 1%"), never a flat refusal. If the user explicitly overrides, the agent can pass `skip_risk=true`.

### Safety you control
- `CONFIRM_TRADES=always|never|above` — the agent shows a ticket and waits for "yes" (`confirm_action`).
- Kill switch, max leverage, max notional, max risk per trade, daily loss limit, stop-loss requirement, symbol allow list.
- Every exchange action is journaled in SQLite (`trade_journal` tool, `/v1/journal`).
- Telegram/Slack allow lists by user id; HTTP API protected by a bearer token.
- POST requests are never blindly re-sent after a network error; every order carries a clientId so state can be checked.

## Toobit settings

| Setting | Value |
|---|---|
| `TOOBIT_API_KEY` | Toobit API key (toobit.com > API Management, enable futures trading) |
| `TOOBIT_API_SECRET` | Toobit API secret |
| `TOOBIT_TPSL_STOP_TYPE` | optional: `LAST_PRICE` (default, Toobit `CONTRACT_PRICE`) or `MARK_PRICE`, the TP/SL trigger used when a request names none |
| `TOOBIT_RECV_WINDOW` | optional: signed-request window in ms (default 5000, max 60000) |
| `TOOBIT_PROXY` | optional: proxy for Toobit (never J-Rock's own port; `direct` ignores `HTTPS_PROXY`) |
| `TOOBIT_REST_URL` / `TOOBIT_WS_URL` | optional: default `https://api.toobit.com` / `wss://stream.toobit.com` |
| `TOOBIT_LISTENKEY_KEEPALIVE_MIN` | optional: user-stream keepalive (default 30 min; Toobit expires the key after 60) |

Set them in `.env`, as Railway variables, or from chat (`set TOOBIT_API_KEY ...`, then `restart`). Start with `DRY_RUN=true`.

How it works: you keep writing `BTCUSDT` and sizes in the base coin; the client maps `BTCUSDT` to `BTC-SWAP-USDT`, converts
base coin to Toobit contracts (`contractMultiplier`, floored to `minTradePrecision`), uses v2 `side` BUY/SELL +
`positionSide` LONG/SHORT (open long BUY+LONG, close long SELL+LONG, open short SELL+SHORT, close short BUY+SHORT), signs with
HMAC-SHA256 (`timestamp` + `recvWindow`, clock synced with `/api/v1/time`; v2 JSON bodies are compact and signed byte-for-byte
after the query string) and respects Toobit's rate limits (3000 weight/min, 60 orders/2 s, back-off on HTTP 429).
Toobit has no position ids, so a position is named `BTCUSDT:LONG` / `BTCUSDT:SHORT`.

What to know:
- TP/SL trigger on the **last price** by default (Toobit `CONTRACT_PRICE`); `MARK_PRICE` is available.
- Toobit TP and SL are separate orders. An existing whole-position TP or SL is amended on v2 (`algo-order/update`, which
  replaces the order: it gets a new orderId), never duplicated. Partial TP/SL (ladders) are created market-trigger only
  (trading-stop has no limit price); `modify_tpsl_order` can switch one to LIMIT afterwards.
- Attached TP/SL go on opening orders only (Toobit creates none for closing orders).
- `funding rate` is shown in percent units (Toobit returns a fraction; the raw value is `fundingRateFraction`).
- Closed-position history has no per-position funding (reported as 0); fees = open fee + close fee.
- No mark-price kline WebSocket on Toobit (REST mark klines work); kline intervals are Toobit's (no `3d`).
- USDT-margined contracts only. New Toobit endpoints are reachable at once through the `raw_request` tool.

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
bitunix_agent/            (package name kept, see above)
  exchange/   errors.py (Toobit error table) · symbols.py (rules cache, rounding) · factory.py
              toobit/  rest.py (v2 + v1) · ws.py · signing.py · symbols.py · tool_spec.py (api_* tool schemas)
  engine/     trading.py · risk.py · indicators.py · monitor.py
  agent/      core.py · tools.py · llm.py
  interfaces/ telegram_bot.py · slack_bot.py · http_api.py · mcp_http.py
  storage/    db.py · backend.py · filesync.py
tests/          Toobit client (mocked v2/v1 HTTP), engine, agent loop, LLM adapters, HTTP API, MCP, live public Toobit
```

Trading futures with leverage can lose more than you expect quickly. The analysis tools give opinions from data, not guarantees.


## J-Rock as a full agent (everything from chat, no .env needed)

Talk to it in Telegram or Slack:

| You say | It does |
|---|---|
| `set LLM_PROVIDER=deepseek` then `set LLM_API_KEY=sk-...` | sets its brain (works even before it has an LLM) |
| `set TOOBIT_API_KEY=...`, `set DRY_RUN=false`, `settings`, `restart` | any setting, stored in data/agent.db |
| "learn this skill: ..." / "install the skill at <url>" | saves a markdown skill, follows it when relevant |
| "add the MCP server https://host/mcp with token X" / "add MCP: npx -y @modelcontextprotocol/server-filesystem /sdcard" | connects it, its tools become J-Rock's tools |
| "make a tool that ..." | writes a Python tool, loads it, tests it |
| "review your code", "fix the bug in X", "clone github.com/me/app and fix its tests" | reads, edits, runs tests, commits and pushes |

The first person who messages the bot becomes its owner (allow-list saved automatically).
The HTTP API refuses remote requests until you `set API_TOKEN=...` because it can run code.
On Railway, set `DATABASE_URL` (Neon/Postgres) or attach a Volume at `/app/data` so settings, skills and MCP servers
survive redeploys, and `set GITHUB_TOKEN=...` so J-Rock can push its own fixes (Railway then redeploys).


## Railway: variables to set

| Variable | Needed | What to put |
|---|---|---|
| `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL` (+ `LLM_BASE_URL` for `custom`) | yes | the brain |
| `TOOBIT_API_KEY`, `TOOBIT_API_SECRET` | for trading | Toobit API keys (futures trading permission) |
| `DRY_RUN` | yes | `true` = simulate, `false` = real orders |
| `TELEGRAM_BOT_TOKEN` | for Telegram | from @BotFather. Only ONE copy of the bot may run (stop Termux if Railway runs it) |
| `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` | for Slack | `xoxb-...` and `xapp-...` |
| `API_TOKEN` | yes when you have a domain | long random secret, protects the API |
| `API_HOST` | no | leave empty or `0.0.0.0`, never your domain |
| `DATABASE_URL` | recommended | Neon/Postgres URL: memory, settings, skills and MCP survive redeploys |
| `GITHUB_TOKEN` | for self-coding | classic token with `repo` scope, so J-Rock can push its own fixes |
| `TELEGRAM_PROXY`, `SLACK_PROXY`, `TOOBIT_PROXY`, `TELEGRAM_API_URL` | no | leave empty on Railway (they're for Iran/Termux) |

Domain: Railway > Settings > Networking > Custom domain, target port `8080`. Check `https://your-domain/health`:
it shows the WebSocket state, whether keys are set and which database is in use (`db.backend`).

Without `DATABASE_URL`, attach a Volume at `/app/data` instead, or everything set from chat is lost on redeploy.
