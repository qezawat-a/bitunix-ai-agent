# Bitunix AI Agent — Target Architecture & Long-Term Development Plan

**Status:** Draft for review · **Version:** 1.0 · **Date:** 2026-12-17
**Input:** `github.com/qezawat-a/bitunix-ai-agent` (main @ `2ed82ca`) — ~13.0k LOC Python, 198 passing tests
**Audience:** engineering leadership, founding engineers, the team that will own the next two years

---

## 1. Executive summary

The product is a voice-first (chat-first) crypto-futures trading agent: a single Python process where an LLM
drives 35 generated Bitunix REST endpoints, smart trading tools, a double-entry finance ledger, alerts, scheduled
tasks and a self-extension system (skills, MCP, self-written tools). It is used from Telegram, Slack, an HTTP/WS
API (Android) and an OpenAI-compatible endpoint.

The code is well-built for its scale: the exchange layer is generated from official docs with a test that fails on
any drift, the ledger is double-entry with integer minor units, and the LLM loop degrades gracefully.

**The problem is not code quality — it is topology.** Everything is one mutable in-process object graph:

- one process, one `Agent` singleton holding REST, WS, DB, finance, tool registry, monitor loops;
- one identity space (`chat_id` strings) with no tenant notion — the first Telegram user to message the bot becomes
  the owner of everything;
- in-process mutable state for the things that must never be lost (pending confirmations with a 600 s TTL, trailing
  stops, trailing best prices, the kill switch, the in-process `RiskManager._day` / `realized_today`);
- five `asyncio` poll loops on a 5 s tick that every restart resets and that would double-fire the moment a second
  replica exists;
- a self-modifying tool registry and shell/git tools reachable from the same process that holds exchange keys.

None of these hurt at 1 user. Each one becomes a reload or a security incident at 2+ replicas, 2+ tenants, or one
bad deploy. This document proposes the **smallest architecture that removes those failure modes**, delivered in
phases, and names the trade-offs explicitly.

### 1.1 What stays true (non-negotiables)

1. The exchange is the **source of truth** for money and orders. Our state is a derived, event-sourced projection.
2. **Every mutating exchange call is idempotent and journaled** (the `clientId` mechanism already exists — we
   promote it to the core of the order path).
3. **"Never say I can't"** stays a product rule: guard rails return an adjusted plan, never a refusal.
4. **`DRY_RUN`** stays the default and the tests stay offline-first.
5. Pure-Python installability (Termux/Android) is a **supported deployment profile**, not an accident of the deps.
   We do not break it for the server profile.

### 1.2 The one-line answer

> Split the **what** (business logic) from the **how** (transport) around a versioned contract, make the order path
> a durable saga with idempotency keys, move the untrustworthy (LLM-authored code) into a worker that cannot hold
> exchange keys, and run 2–N stateless replicas behind the same contract.

---

## 2. Where the system is today

### 2.1 Container view (C4 level 1)

```
                    ┌───────────────────────────────────────────────┐
  Telegram ────┐    │           ONE PROCESS (python -m bitunix)      │
  Slack    ────┼──▶ │                                               │
  Android  ────┤    │  interfaces/  telegram · slack · http_api/ws  │
  CLI      ────┘    │       │                                        │
  OpenAI-compat ───▶│  agent/  core (tool loop) · tools · llm        │
                    │       │                                        │
                    │  engine/ trading · risk · monitor(5 loops)   │
                    │       │                                        │
                    │  exchange/ rest (rate-lim, signing) · ws     │
                    │  storage/ db (SQLite|Postgres) · finance/     │
                    │  extensions/ settings · skills · MCP · shell  │──▶ Bitunix
                    │                                               │    LLC API
                    └───────────────────────────────────────────────┘
                                      │
                                      ▼
                         SQLite file or Postgres (one DB)
```

### 2.2 Coupling hot spots found in the code

| # | Observation (evidence) | Why it bites at scale |
|---|---|---|
| C1 | `Agent.__init__` builds REST, WS, engine, DB, finance, tool registry, MCP manager, `ToolExecutor`, monitor: one object, ~15 collaborators (`agent/core.py:122-170`). Interfaces call `agent.chat(...)` directly. | No seam to put a queue, a second replica, or a test double between channel and brain. |
| C2 | State that must survive a restart lives in memory: `RiskManager.kill_switch`, `_day`, `realized_today` (`engine/risk.py:25-29`); pending confirmations are rows with a 600 s TTL but **only one process sees them**; trailing state is in a table but the loop that reads it is in-process. | A redeploy mid-trail silently stops trailing. Two replicas each fire the same alert and each trail with their own `best_price`. |
| C3 | Five poll loops (`_alerts_loop`, `_trailing_loop`, `_tasks_loop`, `_guard_loop`, `_finance_loop`) run unconditionally in `Monitor.start()`; `_alerts_loop` re-reads every alert every 5 s; `_trailing_loop` every 1 s; a new WS subscriber is registered per symbol (`engine/monitor.py:29-74`). | O(users × loop) even when idle. Cannot run N replicas (duplicate side effects). No backpressure. |
| C4 | `chat_id` is the only identity. Telegram uses `tg:<chat>`, API uses caller-supplied `chat_id`. There is no `user_id` and no `account_id`/tenant boundary; the owner is "first who messages" (`extensions/store.py`, `interfaces/telegram_bot.py:100`). | One user's `change_leverage` or `risk` setting is global. Multi-tenant is a rewrite of the data model if deferred. |
| C5 | Extensions execute arbitrary Python (`create_tool` writes a module and imports it; `run_shell`, `git_clone`, `git_commit_push` operate on the agent's own source `self`) in the **same process** that holds `BITUNIX_SECRET_KEY` and `LLM_API_KEY` in `os.environ` (`extensions/agent_tools.py:193-350`). | A prompt-injected model or a buggy generated tool can exfiltrate keys or place orders. This is the highest-severity risk in the current design. |
| C6 | `ToolExecutor.execute` runs mutating tools **concurrently** via `asyncio.gather` over `out["tool_calls"]` (`agent/core.py` tool loop); confirmation is the only gate, and it is in-process with a TTL. | Two orders in one model turn can race on the same position (e.g. open + set TP/SL), and a crash between "confirmed" and "sent" loses the intent with no record. |
| C7 | HTTP API is one bearer token for everything; the OpenAI-compatible endpoint lets **any** caller who has `API_TOKEN` drive the agent, and the same token can call `run_shell` through `/v1/tools/{name}`. | One secret compromise = full remote code execution + trading. No scopes, no per-caller rate limit, no audit attribution. |
| C8 | Config is a process-global `Settings` refreshed by mutating `os.environ` (`config.py:64`, `extensions/store.py:74`, `reload_settings`). | Two replicas disagree on settings; a chat `set` is invisible to the other replica until restart. |
| C9 | Storage is one SQLite file or one Postgres schema, accessed synchronously from async code (the pg8000 driver blocks the event loop). | The event loop stalls under DB latency; no isolation between trading data and finance ledger; no migration tooling. |

### 2.3 What is genuinely good and must not be lost

- `spec_generated.py` + `tests/test_spec_vs_docs.py`: the exchange contract is **generated from the official docs
  and pinned by a drift test**. This is the single best asset in the codebase — the new design centres on it.
- `signing.py` / `validation.py`: exact signing, byte-identical body, conditional-rule validation, error hints.
- `finance/ledger.py`: double-entry, integer minor units, reversal-not-edit, audit table. Keep the model.
- `engine/risk.py`: returns an *adjusted plan*, never a flat refusal. Keep the policy; move the state out.
- `exchange/ws.py`: correct protocol details (5 msg/s throttle, 300-channel sharding, ping/login per official demo).

---

## 3. Drivers and constraints

| Driver | Implication for the target |
|---|---|
| **D1. Safety of money** — a lost or duplicated order is unacceptable | Durable, idempotent order path; no in-memory only state on the critical path; kill switch is a persisted, observable control. |
| **D2. Untrusted LLM output** — the model chooses tool calls | Trust boundary between "brain" and "execution"; generated code never shares an address space with secrets. |
| **D3. Regulatory/reviewability** — who did what, when | Append-only journal with actor identity, correlation IDs, and a read model for audit. |
| **D4. Multi-channel, multi-tenant growth** | Channel adapters are thin; identity is (principal, account); settings/risk/positions scoped per account. |
| **D5. Cost & blast radius** — LLM and exchange calls are metered (rate limits per endpoint, 300 WS channels/conn, 5 msg/s) | Central rate limiting, quotas per principal, caching of market data, bounded fan-out. |
| **D6. Operability** — small team, mostly one language | Modular monolith first; services only where the boundary is forced by a quality attribute (trust, blast radius, independent scaling). |

### 3.1 Scale targets (to size decisions, not promises)

| Dimension | Today | Year 1 target | Year 2 horizon |
|---|---|---|---|
| Accounts (tenants) | 1 | 50–500 | 5k+ |
| Concurrent chat turns | 1–2 | 50 | 500 |
| Order writes / day | tens | 10k | 200k |
| Market data channels | ~4 | 300–1,000 | 5k (sharded) |
| Replicas | 1 | 2–4 | 10+ |
| RPO for trading state | n/a | 0 (synchronous commit before ack) | 0 |
| RTO | restart = minute | < 30 s | < 10 s |

---

## 4. Target architecture

### 4.1 Guiding pattern: modular monolith + a worker tier

We stay a **modular monolith** (one deployable, clear internal modules, a versioned internal contract) and split
out exactly two things where a quality attribute forces it:

1. **`executor` worker** — runs LLM-authored / shell / git code. It is the only place untrusted code runs, and it
   has **no** exchange or LLM secrets.
2. **`market-data` ingestor** — owns the WebSocket connections and writes normalised ticks; it is the only process
   with a public WS fan-out and it scales by shard, not by replica.

Everything else (chat, tools, risk, ledger, API) lives in the monolith and scales horizontally because it holds
no required in-memory state. This is a deliberate trade: we accept a shared database as the coordination point
(the classic modular-monolith cost) in exchange for not operating five services on day one.

> **Why not microservices now?** The bounded contexts (exchange, trading, finance, identity, extensions) are real
> but the team is small and the interfaces between them are still moving. A modular monolith with enforced module
> boundaries is reversible; a microservice split is not. The only two boundaries that are *forced* today are trust
> (D2/D5) and market-data fan-out (D6) — those we split.

### 4.2 Container view (C4 level 1) — target

```
  Telegram ─┐
  Slack    ─┼──▶  ┌───────────────────────────────────────────────────────────┐
  Android  ─┤     │  API GATEWAY (edge)  authn · scopes · rate limit · audit  │
  OpenAI   ─┘     └───────────────┬───────────────────────────┬───────────────┘
                                  │ HTTP/WS (contract v1)     │
                  ┌───────────────▼───────────────────────────▼───────────────┐
                  │                CORE MONOLITH (stateless, 2–N replicas)    │
                  │  chat-orchestrator  · tool-gateway  · risk  · ledger       │
                  │  accounts/identity  · journal/audit  · channel-adapters    │
                  └──────┬──────────────────────┬──────────────────┬──────────┘
                         │                      │                  │
             ┌───────────▼─────────┐  ┌─────────▼────────┐  ┌──────▼─────────────────┐
             │  EXECUTOR WORKER     │  │  MARKET-DATA     │  │  POSTGRES (system of   │
             │  untrusted code only │  │  INGESTOR        │  │  record) + REDIS       │
             │  (no exchange keys)  │  │  WS shards →     │  │  (cache, queues, locks)│
             └─────────────────────┘  │  event stream    │  └────────────────────────┘
                                      └────────┬─────────┘
                                               │
                                      ┌────────▼─────────┐
                                      │  Bitunix REST/WS │
                                      └──────────────────┘
```

### 4.3 Module boundaries inside the monolith

One deployable, six modules, dependency direction enforced (a module may only import downward):

```
  interfaces/         (telegram, slack, http_api, openai_compat, cli)   ← only calls application/
  application/        chat_service · tool_gateway · order_service · alert_service · schedule_service
  domain/             accounts · positions · risk_policy · ledger · market_model · confirmations
  infrastructure/     exchange (rest/ws) · repositories (postgres) · cache (redis) · bus
  extensions/         skills · mcp · custom_tools   (loaded only inside executor)
  platform/           config · logging · tracing · clock · ids · migrations
```

Rules (enforced by an import-linter rule in CI, not by convention):

- `interfaces` may not import `infrastructure` or `extensions`.
- `domain` imports nothing from `infrastructure` (ports are protocols, adapters live in `infrastructure`).
- Only `infrastructure.exchange` holds the signing secret; only `application.order_service` may call a mutating
  exchange endpoint.
- `extensions` is importable **only** by the executor worker image (a build-time check, not a runtime check).

> **Trade-off:** this is a layering refactor of ~13k LOC with tests that currently patch `agent.*` internals.
> The tests are the safety net — we keep them green phase by phase (see §7) and accept that the first phases
> are mostly "move, don't rewrite".

---

## 5. Domain model (what is a thing, and what must always be true)

### 5.1 Bounded contexts and aggregates

```
┌──────────────┐  ┌──────────────┐  ┌───────────────┐  ┌──────────────┐
│  IDENTITY    │  │  EXCHANGE    │  │  TRADING      │  │  FINANCE     │
│              │  │  (anti-      │  │               │  │  (ledger)    │
│ Principal    │  │  corruption) │  │ Position      │  │  Account     │
│ Account      │  │  MarketData  │  │ OrderIntent   │  │  Journal     │
│ ApiProfile   │  │  SymbolRules │  │ Confirmation  │  │  Budget      │
│ Role/Scope   │  │  OrderBook   │  │ Guard         │  │              │
└──────────────┘  └──────────────┘  └───────────────┘  └──────────────┘
┌──────────────┐  ┌──────────────┐  ┌───────────────┐
│  SCHEDULING  │  │  ALERTING    │  │  EXTENSIONS   │
│ Schedule     │  │ AlertRule    │  │ Skill · MCPServer
│ RunLease     │  │ Notification │  │ CustomTool    │
└──────────────┘  └──────────────┘  └───────────────┘
```

| Aggregate | Invariants (must always hold) |
|---|---|
| **Principal / Account** | Every `chat_id` maps to exactly one `principal_id`; every order, setting, position view and risk decision is scoped to an `account_id`. One principal may own many accounts; an account has exactly one API key profile. |
| **OrderIntent** | Has a **client-generated idempotency key**; is created *before* any exchange call; state machine `REQUESTED → CONFIRMED → SUBMITTED → ACKNOWLEDGED → FILLED / REJECTED / UNKNOWN`; `UNKNOWN` is a state that must be reconciled by querying the exchange by `clientId`, never retried blindly. |
| **Confirmation** | Belongs to an intent; single-use; expires; **persisted before the user is asked**, so a restart does not lose the question. |
| **Position view** | Derived from exchange events + REST reconciliation; never authoritative. A snapshot carries the exchange `positionId` and the stream that produced it. |
| **RiskPolicy** | Versioned, per account. Evaluated at intent time; every verdict (ok / adjusted plan / blocked) is stored with the policy version that produced it. |
| **Ledger** (finance) | `debits == credits` per journal; append-only; reversal not edit. **Keep as-is.** |
| **AlertRule / Schedule** | Runs are executed under a **lease** so that N replicas run a rule exactly once per period. |

### 5.2 The order path (the critical flow)

This is the flow to get right first; everything else is secondary.

```
 user / LLM / API
      │  chat message or tool call
      ▼
 [1] intent: resolve account, symbol rules, live price, risk policy
      │        → write OrderIntent (status=REQUESTED, idempotency_key)
      │        → if confirmation required: write Confirmation, return PENDING
      ▼
 [2] confirmation (explicit or policy-skipped) → status=CONFIRMED
      ▼
 [3] submit: call exchange with clientId = idempotency_key   (EXACTLY once per key)
      │        ├─ 2xx accepted  → status=ACKNOWLEDGED
      │        ├─ explicit reject (validation / balance) → REJECTED + hint (no retry)
      │        └─ timeout / 5xx → status=UNKNOWN  (do NOT resend)
      ▼
 [4] reconcile: poll order by clientId / wait for private WS order event
      │        → FILLED (fill price, qty) → append Fill event → update projection
      └─ still UNKNOWN after N reconciles → alert operator, freeze auto-retry for that key
```

Rules:

- **One writer per account.** Order submission for an account is serialised by a per-account lock
  (`SELECT … FOR UPDATE` on the account row, or Redis lock with fencing token). Concurrency inside a model turn
  is preserved for read-only tools; mutating tools are ordered.
- **Idempotency key is minted by us**, not by the LLM (`uuid7`/`ai<uuid>` today), stored with the intent; the
  exchange's `clientId` is set from it.
- **Confirmation lives outside the LLM loop.** The model can request a confirmation; the confirm endpoint is the
  only thing that moves `PENDING → CONFIRMED`, and it checks principal identity.

### 5.3 State ownership (what moves out of memory)

| State | Today | Target |
|---|---|---|
| Kill switch, realized-today, day rollover | `RiskManager` fields | `risk_state` row per account, optimistic version, rebuilt on boot; kill switch is an audited command |
| Pending confirmations | DB row, single-process visibility | DB row + `confirmed_by`, `confirmed_at`, `idempotency_key`; safe under N replicas |
| Trailing / auto-guard best price | `trailing` table read by an in-process 1 s loop | Same table, but advanced by a leased worker with `FOR UPDATE SKIP LOCKED`; updates are monotonic CAS |
| Alerts / schedules due | in-process poll | due-index in DB + leased execution (`run_lease(rule_id, period)`) |
| Settings | `os.environ` mutation | `settings` table, versioned per account, cached with TTL; env is only the bootstrap default |
| Tool registry / skills / custom tools | process memory, hot-loaded | registry is a DB row set; the core loads *descriptors*; the executor runs *code* |
| Market ticks | in `BitunixWS` dicts | Redis/stream + a query API; core reads projections |

---

## 6. Runtime and reliability

### 6.1 Process topology

| Process | Replicas | Holds | Notes |
|---|---|---|---|
| `core` (monolith) | 2–N | Postgres, Redis, exchange REST | Stateless; no required in-memory state; graceful drain on SIGTERM (stop accepting turns, finish in-flight, release leases). |
| `market-data` | 1 per WS shard (4–8) | exchange WS | Owns connections, sharding by 300-channel budget; publishes normalised ticks to Redis streams; a single elected leader owns the private channels. |
| `executor` | 1–N | **no secrets** | Runs `run_shell`, `git_*`, generated `create_tool` code, MCP local servers. Network policy: egress allowlist, no exchange host. |
| `scheduler` (inside core, leased) | 2–N | Postgres | Not a separate deployable: it is a consumer of due rules with leases, so it survives with the core. |
| `migrate` (job) | 1 | DB | Forward-only, gate on CI. |

### 6.2 Consistency

- **Strong (read-committed + row locks):** order intent → confirmation → submit, per-account. We need a single
  writer per account because the exchange has no conditional-order primitive for "close whatever is there".
- **Eventual:** projections (position view, PnL, alert evaluation, analytics). They can lag by a tick; the UI says so.
- **Audit journal:** append-only, shipped to the same DB with a monotonic sequence; never updated.

### 6.3 Failure modes and responses

| Failure | Response |
|---|---|
| Exchange REST timeout on a mutating call | Mark intent `UNKNOWN`; do **not** resend; reconcile by `clientId`; if still unknown after budget, alert + keep the account's auto-trading paused for that key. |
| Private WS disconnect | Re-login, re-subscribe, then run a REST reconciliation pass (`positions`, `pending orders`) and emit a `reconciled` event; consumers replace state wholesale. |
| Public WS disconnect | Reconnect with backoff, resubscribe per shard; ticks may have gaps → projections are marked stale until a snapshot arrives. |
| Core replica crash mid-turn | Tool calls are journalled *before* execution; on restart the turn is re-driven from the last journaled step. Confirmations survive. |
| Redis down | Core degrades to DB-backed cache; single-flight locks fall back to Postgres advisory locks. |
| LLM provider down / rate-limited | Existing auto-model failover (`llm.py`) stays; move the model-choice table to the gateway so it is shared across replicas. |
| Postgres failover | Synchronous commit with `synchronous_commit=remote_write`; RPO 0 for committed orders; app retries reads. |

### 6.4 Observability

- **Tracing:** one trace per chat turn and per order intent; `trace_id` propagated into the journal row and
  the exchange `clientId` is not the trace id but stored beside it.
- **Metrics (RED + domain):** orders by state, time-in-state, reconcile depth (`UNKNOWN` count is an **SLO**),
  WS lag, watchdog lag, LLM latency/cost per turn, tool error rate by tool.
- **Alerts that page:** any intent `UNKNOWN` > 60 s; reconcile queue non-empty for 5 min; private WS down > 30 s;
  duplicate `clientId` observed; kill switch toggled.
- **Runbooks:** "order stuck UNKNOWN", "trailing stopped", "exchange schema drift", "executor runaway".

---

## 7. Security architecture

This is the area where the current design has the most room to hurt the user.

### 7.1 Trust zones

```
  Z0  Internet / chat platforms            (untrusted input: user text, model output)
  Z1  Edge: gateway                        (authn, scopes, rate limit, size limits, audit attribution)
  Z2  Core: business logic                 (holds exchange keys; never executes model-authored code)
  Z3  Executor: untrusted code             (no secrets; egress allowlist; CPU/mem/time limits)
  Z4  Data: Postgres / Redis               (encrypted at rest; per-env credentials)
```

Hard rules:

- **The model's output is Z0 input.** Tool schemas are the only contract. Every tool call is validated at the
  gateway (type, enum, limits); `raw_request` and `run_shell` require an explicit scope.
- **Secrets never enter Z3.** The executor receives a short-lived capability token for one job (e.g. "clone this
  repo, run these tests") — not `BITUNIX_SECRET_KEY`.
- **Scopes, not a single token.** `API_TOKEN` becomes a token set:

  | Scope | Allows |
  |---|---|
  | `chat` | `/v1/chat`, `/v1/stream` read |
  | `trade` | mutating trade tools, `/v1/confirm` |
  | `finance` | finance endpoints |
  | `admin` | settings, MCP, custom tools, restart |
  | `exec` | `run_shell`, `git_*`, `create_tool` (executor) |

  The OpenAI-compatible endpoint gets `chat` only. `GET /v1/tools` respects the caller's scopes.
- **Confirmation is a security control, not a UX nicety.** It is enforced server-side, bound to the principal
  that was asked, single-use, with an expiry and an audit row. A model cannot self-confirm.
- **Kill switch is a first-class, audited, persisted command** reachable from every channel, with an out-of-band
  path (env/CLI) that does not depend on the LLM being healthy.
- **Secrets at rest:** envelope encryption with a KMS key; API keys for exchange are write-only (masked on read,
  never returned by `get_settings`).

### 7.2 Supply chain

- Pinned dependencies with hashes (`uv.lock` exists); SBOM per image; base image digest-pinned.
- CI: tests → import-linter boundary check → build → **contract tests against `docs_snapshot`** → image scan.
- The generated `spec_generated.py` is treated as a build artifact of `tools/gen_spec.py`; the docs snapshot is
  versioned and the drift test blocks merge on any field change.

---

## 8. Data architecture

### 8.1 Stores

| Store | Use | Why |
|---|---|---|
| **Postgres** | system of record: identity, intents, confirmations, journal, positions projection, ledger, settings, rules | transactional integrity, row locks, `FOR UPDATE SKIP LOCKED` for leases |
| **Redis** | market tick cache/streams, rate-limit buckets, short-TTL caches, distributed locks | low-latency fan-out; not a system of record |
| **Object storage** | docs snapshot, exports, generated tool artefacts, backups | immutable, cheap |
| **SQLite** | **local/Termux profile only** | keeps single-user, offline deployment viable |

### 8.2 Schema ownership and evolution

- One schema per bounded context (`identity`, `trading`, `finance`, `extensions`, `ops`) — not one shared
  namespace; this makes a future split mechanical.
- **Migrations:** a real migrator (Alembic or equivalent), forward-only, run as a job, checked in CI against a
  fresh DB *and* against a snapshot of the previous release (upgrade path test). The current `CREATE TABLE IF
  NOT EXISTS` bootstrap stays only for the SQLite profile.
- **Outbox / event log:** `domain_events(seq, aggregate, type, payload, occurred_at)`. Projections and
  notifications consume from it. This is what lets the LLM loop, the ledger and the UI see the same facts.
- **Retention:** market ticks are ephemeral (Redis TTL, downsampled to Postgres at 1m for history); journal and
  audit are kept per regulatory need; chat history per account with a documented retention window.

### 8.3 Multi-tenancy

- Every table that is not global carries `account_id`; every query is scoped by a repository that takes the
  account as a required argument (no default).
- Row-level security in Postgres as a belt-and-braces backstop.
- Per-account rate limits and quotas (LLM tokens/day, orders/day, WS channel budget) enforced at the gateway.

---

## 9. Architecture Decision Records (summary)

Full ADRs are in `ADR/`. The shape of each decision, and what we give up:

| ADR | Decision | Alternatives considered | Trade-off we accept |
|---|---|---|---|
| **ADR-001** | Modular monolith + 2 forced splits (executor, market-data) | Microservices now; single process forever | One shared DB is a coordination point and a blast radius; we accept it to avoid operating 5 services with a small team. Reversible: module boundaries are import-enforced. |
| **ADR-002** | Order path is a durable saga with `clientId` idempotency and an `UNKNOWN` state | Fire-and-retry; trust the LLM to retry | More states and a reconciler to build; in exchange, no duplicate orders after a crash or a timeout — the failure users actually feel. |
| **ADR-003** | Remove the LLM key from `os.environ`, preferences as data per account | Keep env-based config | A config store and cache to operate; in exchange, N replicas agree and chat-set settings work immediately. |
| **ADR-004** | Executor worker with no secrets, scoped capability tokens, egress allowlist | Run generated code in-process (today) | A second deployable and a job protocol; in exchange, a prompt-injected model cannot exfiltrate exchange keys. |
| **ADR-005** | Leased, DB-backed scheduling instead of in-process poll loops | `apscheduler` in-process; cron sidecar | Lease bookkeeping and a due-index; in exchange, N replicas run each rule once and restarts do not reset timers. |
| **ADR-006** | Postgres as system of record; Redis as cache only; SQLite kept for the local profile | Redis as primary; SQLite everywhere | Operational weight of two stores; in exchange, money state has transactions and row locks. |
| **ADR-007** | Workspace-scoped identities `(principal, account)` instead of bare `chat_id` | Keep `chat_id` and add a `user_id` column | A data-model change and a migration; in exchange, settings/risk/positions stop being global. |

---

## 10. Long-term development plan

Three tracks run in parallel: **platform** (this document), **product** (trading features), **quality** (tests,
CI, SLOs). Each phase has an exit criterion; we do not start a phase until the previous exit criterion is met.

### Phase 0 — Make it safe to change (weeks 1–4)

Goal: freeze the contract and remove the two sharpest edges without a rewrite.

- Introduce the **application layer seam**: `application/chat_service.py` and `application/tool_gateway.py`;
  interfaces call those instead of `agent.chat` / `agent.tools` directly. No behaviour change.
- **Import-linter** in CI (interfaces ↛ infrastructure; domain ↛ infrastructure).
- **Split the single bearer token** into scopes at the gateway (read vs trade vs admin vs exec); the OpenAI
  compat route becomes `chat`-only. Block `/v1/tools/{mutating}` and `/v1/tools/run_shell` without `trade`/`exec`.
- **Confirmations persisted and single-use**, bound to the requesting principal; expiry in DB, not memory.
- Move `RiskManager` state (`kill_switch`, `realized_today`, day) into a `risk_state` row, loaded on boot.
- **Exit:** all existing tests green; an import-linter rule fails the build if a boundary is crossed; an order
  placed via the API cannot be confirmed by another principal; a restart preserves the kill switch and pending
  confirmations.

### Phase 1 — Order path (weeks 4–10)

Goal: no duplicate or lost orders, ever, under crash and retry.

- `OrderIntent` aggregate + idempotency key minted server-side; `clientId = idempotency_key`.
- Serialise mutating tools per account (row lock); read-only tools stay parallel.
- **Reconciler** for `UNKNOWN` intents (query by `clientId`, apply fill/reject, escalate after budget).
- Outbox/event log + `positions` and `pnl` projections rebuilt from events; private WS events feed the projection,
  REST reconciliation on reconnect.
- **Exit:** chaos test — kill the core between submit and ack 100 times, assert exactly one exchange order per
  intent and every intent reaches a terminal or escalated state; test suite asserts `UNKNOWN` is never retried.

### Phase 2 — Multi-tenancy (weeks 8–14)

Goal: two accounts cannot see or affect each other; settings are not global.

- `principal` / `account` tables; `account_id` on every scoped row (backfill + RLS).
- Settings, risk policy, alerts, alerts' notifications, schedules, tool scopes keyed by account.
- Per-account quotas at the gateway (messages/min, LLM tokens/day, orders/day, WS channel budget).
- `chat_id` becomes a channel address resolved to `(principal, account)` at the edge.
- **Exit:** isolation test suite (cross-account reads and mutations denied); an account's `RISK_MAX_LEVERAGE`
  change is visible on every replica within one cache TTL.

### Phase 3 — Runtime topology (weeks 12–20)

Goal: 2+ replicas without duplicate side effects; restart is cheap.

- Extract `market-data` ingestor: WS sharding (300-channel budget), normalised tick stream, leader election for
  private channels; core reads projections.
- Scheduling: due-index + `run_lease` (`FOR UPDATE SKIP LOCKED`); alerts/tasks/auto-guard/trailing all leased;
  remove the five unconditional poll loops from `Monitor`.
- Graceful shutdown: drain in-flight turns, release leases, flush journal.
- Redis cache for settings, symbol rules, market snapshots.
- **Exit:** run 3 replicas for a week in staging; assert each alert/schedule/trailing action executed exactly
  once per period; kill -9 any replica at any time with no duplicate order and no lost lease beyond TTL.

### Phase 4 — Extension sandbox (weeks 16–24)

Goal: the model can still "build a tool", but that code cannot touch keys or the network except as allowed.

- `executor` service with a job protocol (`submit`, `status`, `cancel`), CPU/mem/time limits, egress allowlist,
  no exchange host, no secrets; custom tools are registered as descriptors in the core and executed in the worker.
- Capability tokens per job (short TTL, single purpose). Audit every executed job with its code hash.
- **Exit:** red-team test: prompt-inject the model into calling `run_shell`, `git_commit_push`, or a generated
  tool that curls the exchange; assert the job is refused or confined and no secret appears in worker memory.

### Phase 5 — Operability and scale hardening (weeks 20–30)

Goal: the system tells you when it is unwell before users do.

- Tracing (OpenTelemetry) across gateway → core → executor; metrics for the RED and domain sets in §6.4;
  dashboards and the four page-worthy alerts.
- Load test at 10× year-1 order rate and 500 concurrent turns; find the first bottleneck (likely Postgres
  connection pool, not Python).
- Backup/restore drill (RPO 0 / RTO < 30 s) and a documented disaster runbook.
- Cost guardrails: LLM spend per account per day, circuit breaker on provider.

### Phase 6 — Product expansion (continuous, from week 10)

These are business capabilities that the architecture above already accommodates; sequencing is a product call.

- **Strategies / automation**: a strategy is a versioned `Schedule` + `RiskPolicy` + tool bundle; paper-trade
  first (DRY_RUN per strategy), then promote. Needs the leased scheduler and the intent log from Phase 1–3.
- **Backtesting**: replay the event log + historical klines through the same `domain` rules; no new infra.
- **Portfolio & reporting**: projections over the ledger and fills; exports to object storage.
- **More venues**: each venue is an adapter behind the same exchange port; the spec-drift test pattern is
  reusable per venue. Do not generalise until a second venue is real.
- **Notifications & mobile**: the WS stream becomes a fan-out topic per account; push tokens per device.

### 10.1 Sequencing view

```
weeks  1──4──8──12──16──20──24──30
P0 safe to change   ████
P1 order path            ████████
P2 multi-tenancy              ████████
P3 runtime topology                ████████████
P4 extension sandbox                    ████████
P5 operability                               ██████████
P6 product                ░░░░░░░░░░░░░░░░░░░░░░░░░░ (continuous)
```

Dependencies: P1 needs the P0 seam; P2 needs P1's `account_id` on intents (do the column early, backfill in P1);
P3 needs P1's leases; P4 is independent after P0 and can run in parallel with P2–P3 by a second pair of hands.

### 10.2 Team shape (assumption: 4–6 engineers)

- **Trading/order-path pair** (P1 → P3): owns `domain/trading`, reconciler, exchange adapter.
- **Platform pair** (P0 → P2 → P5): owns gateway, tenancy, migrations, observability.
- **Extensions/agent pair** (P0 → P4 → P6): owns LLM loop, tool gateway, executor.
- One rotating **on-call** owner per week with the runbooks from P5.

### 10.3 What we are explicitly not doing (and why)

- **Not** splitting trading and finance into separate services yet: they share `account_id` and a transaction
  boundary for reporting; the schema separation gives us the option later.
- **Not** an event-sourced *everything* design: only the order path and audit are event-sourced; CRUD stays CRUD.
- **Not** replacing the generated exchange layer: it is the contract; we wrap it, never fork it.
- **Not** a custom LLM orchestration framework: the tool loop is ~200 lines and works; invest in the trust
  boundary, not the prompt plumbing.

---

## 11. Risks and mitigations

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Untrusted code exfiltrates keys before P4 | Medium | Critical | P0 removes `exec` from the default token and blocks `run_shell` over the API; P4 completes the sandbox. Treat as a release blocker for any public deployment. |
| Order path refactor changes fill semantics | Medium | High | Shadow mode: run the new intent path alongside the old, compare decisions, flip per account. |
| Postgres becomes the bottleneck | Low | Medium | Connection pool sizing, read replicas for projections, Redis for hot reads; measure in P5 before optimising. |
| Exchange API drift breaks the generated spec | Medium | High | The drift test already blocks merge; add a nightly live-contract check against a test account. |
| Team learns the new boundaries slowly | Medium | Medium | Import-linter makes the boundary mechanical; the ADRs explain *why*; P0 is deliberately behaviour-preserving. |
| Two stores (PG + Redis) increase ops burden | Medium | Low | Redis is cache-only and degradable; a single docker-compose profile for dev. |

---

## 12. Open questions for the team

1. **Tenancy semantics:** is one Telegram user one principal with many accounts, or is a "workspace" a thing?
   (ADR-007 assumes the former.)
2. **Who may confirm a trade?** The principal who requested it only, or any member of the account with `trade`
   scope? (Design supports both; pick one for the audit model.)
3. **Retention and residency:** how long is chat history kept, and where must trading journal data live?
4. **Venue roadmap:** is a second exchange real in the next 12 months? If yes, the exchange port deserves an
   ADR now; if no, we keep the adapter thin and do not generalise.
5. **Self-coding in production:** should `create_tool`/`git_commit_push` be enabled for hosted accounts at all,
   or only in the local/Termux profile? (This changes whether P4 is on the critical path.)

---

## Appendix A — Mapping the current code to the target modules

| Today | Target module | Action |
|---|---|---|
| `exchange/spec_generated.py`, `endpoints_generated.py`, `rest.py`, `ws.py`, `signing.py`, `validation.py`, `errors.py`, `rate_limit.py`, `symbols.py` | `infrastructure/exchange` (REST/WS adapter) + `domain/market_model` (symbol rules) | Keep; move under the port interface. Rate limiter becomes per-account + central. |
| `engine/trading.py` | `application/order_service` + `domain/position` | Split: orchestration (saga) vs pure computation (rounding, sizing). |
| `engine/risk.py` | `domain/risk_policy` + `risk_state` row | Policy stays pure; state moves to DB. |
| `engine/monitor.py` (5 loops) | `application/alert_service`, `schedule_service`, `guard_service` | Loops → leased handlers; no unconditional poll. |
| `agent/core.py` tool loop | `application/chat_service` | Keep the loop; extract the tool execution seam. |
| `agent/tools.py` `ToolExecutor` | `application/tool_gateway` | Keep confirmation logic; add scopes, per-account serialisation, outbox. |
| `agent/llm.py` | `infrastructure/llm` | Keep; move model-choice table to shared config. |
| `finance/*` | `domain/ledger` + `application/finance_service` | Keep model; repository per account. |
| `extensions/*` | executor worker | Move out of the core image; descriptors stay. |
| `interfaces/*` | `interfaces/*` (gateway adapters) | Thin: authn, resolve `(principal, account)`, call application. |
| `storage/db.py`, `storage/backend.py` | `infrastructure/repositories` + migrations | Replace ad-hoc `CREATE TABLE IF NOT EXISTS` with a migrator (SQLite bootstrap stays). |
| `config.py`, `extensions/store.py` | `platform/config` + `settings` table | Env is bootstrap only; settings are versioned rows. |

## Appendix B — Definition of done for the architecture

- [ ] An order survives `kill -9` at any point between request and fill with no duplicate and no loss.
- [ ] Two accounts cannot read or mutate each other's state through any channel or API path.
- [ ] The LLM (including a prompt-injected one) cannot reach a secret or an unauthorised tool.
- [ ] Restarting any replica during a trailing stop or a scheduled task changes nothing observable.
- [ ] Adding a second exchange is an adapter + spec test, not a change to the domain.
- [ ] A new engineer can run the full stack locally with one command and read one ADR per module.
