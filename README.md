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
- `analyze BTC on my timeframes and give me a plan` (the `ANALYSIS_INTERVALS` setting, default 1m, 5m, 15m)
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
base coin to Toobit contracts (`contractMultiplier`, on the `minTradePrecision` step, rounded by `QTY_ROUNDING`, default down), uses v2 `side` BUY/SELL +
`positionSide` LONG/SHORT (open long BUY+LONG, close long SELL+LONG, open short SELL+SHORT, close short BUY+SHORT), signs with
HMAC-SHA256 (`timestamp` + `recvWindow`, clock synced with `/api/v1/time`; v2 JSON bodies are compact and signed byte-for-byte
after the query string) and respects Toobit's rate limits (3000 weight/min, 60 orders/2 s, back-off on HTTP 429; all
settings, see below).
Toobit has no position ids, so a position is named `BTCUSDT:LONG` / `BTCUSDT:SHORT`.

What to know:
- TP/SL trigger on the **last price** by default (Toobit `CONTRACT_PRICE`); `MARK_PRICE` is available.
- Toobit TP and SL are separate orders. An existing whole-position TP or SL is amended on v2 (`algo-order/update`, which
  replaces the order: it gets a new orderId), never duplicated. Partial TP/SL (ladders) are created market-trigger only
  (trading-stop has no limit price); `modify_tpsl_order` can switch one to LIMIT afterwards.
- Attached TP/SL go on opening orders only (Toobit creates none for closing orders).
- `funding rate` is shown in percent units by default (`FUNDING_RATE_UNIT=fraction` shows Toobit's raw fraction; the raw
  value is always in `fundingRateFraction`).
- Closed-position history has no per-position funding (reported as 0); fees = open fee + close fee.
- No mark-price kline WebSocket on Toobit (REST mark klines work); kline intervals are Toobit's (no `3d`).
- USDT-margined contracts only. New Toobit endpoints are reachable at once through the `raw_request` tool.

## Behaviour settings (nothing hardcoded)

Every timeframe, indicator period, threshold, default, limit and loop interval is a setting. Set any of them in `.env`,
as a Railway variable, or from chat (`set ANALYSIS_INTERVALS=1m,5m,15m`); chat values are stored in the settings table and
apply on the next use (the ones marked *restart* need `restart`). `settings all` in chat (or the `get_settings` tool) lists
each one with its current value and default. A bad value falls back to the default with a warning.
Timeframe defaults are short on purpose (1m/5m/15m); no signal default uses 30m or slower.

### Timeframes

| Setting | Default | Controls |
|---|---|---|
| `ANALYSIS_INTERVALS` | `1m,5m,15m` | timeframes multi_timeframe_analysis analyses (comma list) |
| `DEFAULT_INTERVAL` | `5m` | timeframe technical_analysis and GET /v1/analysis use when none is given |
| `LIVE_KLINE_INTERVAL` | `1m` | candle stream live_subscribe opens for channel=kline when no interval is given |

### Technical analysis / indicators

| Setting | Default | Controls |
|---|---|---|
| `TA_CANDLES` | `200` | candles technical_analysis reads when no limit is given |
| `TA_MAX_CANDLES` | `200` | upper cap on candles per technical_analysis call |
| `TA_MIN_CANDLES` | `30` | fewest candles technical_analysis accepts |
| `TA_KLINE_TYPE` | `LAST_PRICE` | LAST_PRICE or MARK_PRICE candles for technical_analysis by default |
| `TA_EMA_FAST` | `20` | fast EMA period (also the trend filter's first EMA) |
| `TA_EMA_MID` | `50` | middle EMA period (trend filter's second EMA) |
| `TA_EMA_SLOW` | `200` | slow EMA period |
| `TA_RSI_PERIOD` | `14` | RSI period |
| `TA_MACD_FAST` | `12` | MACD fast EMA |
| `TA_MACD_SLOW` | `26` | MACD slow EMA |
| `TA_MACD_SIGNAL` | `9` | MACD signal EMA |
| `TA_BB_PERIOD` | `20` | Bollinger period |
| `TA_BB_STD` | `2` | Bollinger band width in std devs |
| `TA_ATR_PERIOD` | `14` | ATR period |
| `TA_STOCHRSI_PERIOD` | `14` | StochRSI RSI/stoch period |
| `TA_STOCHRSI_K` | `3` | StochRSI %K smoothing |
| `TA_STOCHRSI_D` | `3` | StochRSI %D smoothing |
| `TA_ADX_PERIOD` | `14` | ADX period |
| `TA_SWING_LOOKBACK` | `5` | candles each side for a swing high/low |
| `TA_SWING_COUNT` | `3` | how many recent swing highs/lows to report |

### Market snapshot / scanners / funding

| Setting | Default | Controls |
|---|---|---|
| `SNAPSHOT_DEPTH_LIMIT` | `50` | order-book levels market_snapshot fetches |
| `SNAPSHOT_IMBALANCE_LEVELS` | `20` | levels per side in market_snapshot's book imbalance |
| `SCAN_TOP` | `15` | rows scan_market returns by default |
| `SCAN_SORT_BY` | `change` | scan_market default sort: change, loss, volume, volatility, abs_change |
| `SCAN_MIN_QUOTE_VOL` | `1000000` | scan_market skips symbols with less 24h quote volume (USDT) |
| `FUNDING_SCAN_TOP` | `15` | rows per side funding_scan returns by default |
| `FUNDING_RATE_UNIT` | `percent` | get_funding_rate fundingRate unit: percent (fraction x 100) or fraction |

### Orders / engine

| Setting | Default | Controls |
|---|---|---|
| `DEFAULT_ORDER_TYPE` | `MARKET` | MARKET or LIMIT when open/close position names no order_type |
| `DEFAULT_TIME_IN_FORCE` | `GTC` | GTC, IOC, FOK or POST_ONLY for LIMIT orders that name none |
| `QTY_ROUNDING` | `down` | how sizes are rounded to the symbol step: down, up or nearest |
| `ORDER_BATCH_CHUNK` | `5` | orders per batch when an oversize order or ladder is split |
| `LADDER_COUNT` | `5` | orders ladder_orders places when no count is given |
| `BREAKEVEN_OFFSET_PCT` | `0.05` | price % beyond entry for move_stop_to_breakeven when no offset is given |
| `TP_LADDER_WAIT_TRIES` | `10` | checks for the fill before an open_position TP ladder is placed |
| `TP_LADDER_WAIT_SEC` | `1` | seconds between those checks |
| `LIQ_DEFAULT_MMR` | `0.005` | maintenance margin rate estimate_liquidation uses if no tier matches |
| `RISK_HIGH_LEVERAGE_WARN` | `25` | leverage at/above which a trade gets a high-leverage warning |
| `OVERVIEW_ORDERS_LIMIT` | `100` | open orders / TP-SL orders account_overview reads |

### Reports, tools, chat

| Setting | Default | Controls |
|---|---|---|
| `PERF_DAYS` | `30` | days performance_report covers by default |
| `PERF_PAGE_SIZE` | `100` | history positions per page in performance_report |
| `PERF_MAX_ROWS` | `1000` | most closed positions performance_report reads |
| `JOURNAL_LIMIT` | `20` | rows trade_journal returns by default |
| `LIVE_BOOK_DEPTH` | `10` | book levels live_snapshot shows |
| `LIVE_TRADES_SHOWN` | `10` | recent trades live_snapshot shows |
| `TASK_MIN_INTERVAL_SEC` | `15` | fastest a scheduled task may repeat (seconds) |
| `CONFIRM_TTL_SEC` | `600` | seconds a pending trade confirmation stays valid |
| `CHAT_HISTORY_MESSAGES` | `60` | past chat messages sent to the LLM |
| `TOOL_RESULT_MAX_CHARS` | `12000` | longest tool result kept in the chat (longer is cut) |

### Background loops

| Setting | Default | Controls |
|---|---|---|
| `ALERT_POLL_SEC` | `5` | seconds between alert checks |
| `TASKS_POLL_SEC` | `5` | seconds between scheduled-task checks |
| `AUTO_GUARD_POLL_SEC` | `5` | seconds between auto-guard checks (min AUTO_GUARD_MIN_POLL_SEC) |
| `AUTO_GUARD_MIN_POLL_SEC` | `3` | floor for AUTO_GUARD_POLL_SEC |
| `TRAIL_MIN_POLL_SEC` | `0.2` | floor for TRAIL_POLL_SEC |

### Toobit REST transport

| Setting | Default | Controls |
|---|---|---|
| `TOOBIT_LIST_LIMIT` | `1000` | page size for open-order, open plan-order and open TP/SL lists (Toobit max 1000; history lists keep Toobit's own default) |
| `TOOBIT_BATCH_SIZE` | `10` | orders per v2 batch-orders request |
| `TOOBIT_HTTP_TIMEOUT_SEC` | `15` | HTTP timeout per Toobit request (*restart*) |
| `TOOBIT_MAX_RETRIES` | `3` | retries of a read on network error / 5xx / 429 / -1003 |
| `TOOBIT_RETRY_BASE_SEC` | `0.25` | network-error back-off: base x 2^attempt seconds |
| `TOOBIT_RETRY_MAX_SEC` | `4` | cap on that back-off |
| `TOOBIT_RATE_ERROR_WAIT_SEC` | `0.5` | wait x attempt after Toobit -1003/-1015 (too many requests) |
| `TOOBIT_429_DEFAULT_WAIT_SEC` | `1` | HTTP 429 back-off when Toobit gives no reset time |
| `TOOBIT_429_MIN_WAIT_SEC` | `0.5` | shortest HTTP 429 back-off |
| `TOOBIT_429_MAX_WAIT_SEC` | `60` | longest HTTP 429 back-off |
| `TOOBIT_WEIGHT_LIMIT` | `3000` | request-weight budget per TOOBIT_WEIGHT_PERIOD_SEC (docs 3000/min) (*restart*) |
| `TOOBIT_WEIGHT_PERIOD_SEC` | `60` | window of TOOBIT_WEIGHT_LIMIT (*restart*) |
| `TOOBIT_ORDER_LIMIT` | `60` | order requests per TOOBIT_ORDER_PERIOD_SEC (docs 60/2s) (*restart*) |
| `TOOBIT_ORDER_PERIOD_SEC` | `2` | window of TOOBIT_ORDER_LIMIT (*restart*) |
| `TOOBIT_RATE_HEADROOM` | `0.9` | share of the rate limits J-Rock uses (0.9 = 10% spare) (*restart*) |
| `TOOBIT_SPEC_TTL_SEC` | `600` | seconds contract specs / trading rules are cached |
| `TOOBIT_KLINE_DEFAULT_LIMIT` | `100` | candles get_kline returns when no limit is given |
| `TOOBIT_ORDER_CLIENT_ID_PREFIX` | `ai` | prefix of generated clientOrderIds for regular orders |
| `TOOBIT_PLAN_CLIENT_ID_PREFIX` | `ap` | prefix of generated clientOrderIds for plan orders |

### Toobit WebSocket

| Setting | Default | Controls |
|---|---|---|
| `TOOBIT_WS_PING_SEC` | `15` | seconds between WebSocket pings |
| `TOOBIT_WS_RECONNECT_MIN_SEC` | `1` | first reconnect wait after a WebSocket drop |
| `TOOBIT_WS_RECONNECT_MAX_SEC` | `30` | cap of the doubling reconnect wait |
| `TOOBIT_WS_OPEN_TIMEOUT_SEC` | `15` | WebSocket connect timeout |
| `TOOBIT_WS_CLOSE_TIMEOUT_SEC` | `5` | WebSocket close timeout |
| `TOOBIT_WS_TRADE_BUFFER` | `500` | recent trades kept per symbol from the trade stream (*restart*) |
| `TOOBIT_WS_EVENT_QUEUE` | `10000` | account events buffered for notifications (*restart*) |

### Database transport (DATABASE_URL)

| Setting | Default | Controls |
|---|---|---|
| `DB_TRANSPORT` | `auto` | `auto`: TCP 5432 first, and if that fails on a Neon host (`*.neon.tech`), Neon's SQL-over-HTTP API on port 443; `tcp`: pg8000 only; `https`: Neon HTTPS only (*restart*) |
| `DB_CONNECT_TIMEOUT_SEC` | `5` | seconds `auto` waits for TCP before switching to HTTPS (*restart*) |
| `DB_TIMEOUT_SEC` | `30` | timeout per query (TCP socket) or per HTTPS request (*restart*) |
| `DB_HTTP_ENDPOINT` | (empty) | Neon SQL-over-HTTP URL; empty = `https://api.<host without its first label>/sql`, then `https://<host>/sql` (*restart*) |

Set these in `.env` or as environment variables: they are read when the database is opened, before chat settings are
loaded from it. The log says which transport is in use (`database: postgres <host> over tcp` / `over https`) and
`/health` shows it in `db.backend`; the URL and password are never logged. Only when every transport fails does J-Rock
fall back to the local SQLite file (and `/health` shows why). Use `https` on hosts whose outbound port 5432 is blocked
(Daytona and similar sandboxes, some mobile networks): it needs nothing but HTTPS on port 443.

Existing behaviour settings that were already configurable keep their names: `AUTO_GUARD`, `AUTO_GUARD_BE_ROI` (15),
`AUTO_GUARD_BE_OFFSET_ROI` (5), `AUTO_GUARD_TRAIL_ROI` (20), `AUTO_GUARD_TRAIL_CALLBACK_ROI` (10), `TRAIL_PRICE_TYPE` (LAST),
`TRAIL_POLL_SEC` (1), `GUARD_SL_STOP_TYPE` (LAST_PRICE), `CONFIRM_*`, `RISK_*`, `LLM_*`, `TOOBIT_RECV_WINDOW`,
`TOOBIT_TPSL_STOP_TYPE`, `TOOBIT_LISTENKEY_KEEPALIVE_MIN`.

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
