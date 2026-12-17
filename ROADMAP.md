# Bitunix AI Agent — Delivery Roadmap

Companion to `ARCHITECTURE.md`. Each phase is a set of tickets with an **exit criterion**; the next phase does
not start until the criterion is demonstrated in staging. Estimates assume 4–6 engineers.

---

## Phase 0 — Safe to change (weeks 1–4)

| ID | Ticket | Size | Exit check |
|---|---|---|---|
| P0-1 | `application/chat_service` + `application/tool_gateway` seam; interfaces call them instead of `agent.chat` / `agent.tools` | M | No behaviour change; 198 tests green |
| P0-2 | Import-linter rules in CI (`interfaces ↛ infrastructure`, `domain ↛ infrastructure`, `extensions` not importable by core) | S | Build fails on a deliberate violation |
| P0-3 | Token scopes at the gateway: `chat`, `trade`, `finance`, `admin`, `exec`; OpenAI-compat route is `chat` only; `run_shell` and mutating tools require their scope | M | A `chat`-scoped token gets 403 on `POST /v1/tools/run_shell` |
| P0-4 | Confirmations persisted, single-use, bound to the requesting principal, expiry in DB | S | A second principal cannot confirm; a restart keeps the pending question |
| P0-5 | `risk_state` row per account (kill switch, realised today, day); loaded on boot; audited toggle | S | Kill switch survives restart; daily counter does not reset on deploy |
| P0-6 | Nightly live-contract check of the generated spec against a test account | S | Drift fails the nightly job |

**Exit:** boundaries enforced by CI; the two sharpest security edges closed (no `exec` by default, no
cross-principal confirm); state that must survive a restart does.

---

## Phase 1 — Order path (weeks 4–10)

| ID | Ticket | Size | Exit check |
|---|---|---|---|
| P1-1 | `OrderIntent` aggregate + state machine + idempotency key; `clientId = key` | M | Every mutating tool goes through an intent |
| P1-2 | Per-account serialisation of mutating tools (row lock); read-only stays parallel | S | Two orders in one model turn cannot interleave on the same position |
| P1-3 | `UNKNOWN` state + reconciler (query by `clientId`, apply fill/reject, escalate) | M | No code path re-sends after an ambiguous timeout |
| P1-4 | Event outbox + `positions` / `pnl` projections rebuilt from events; private-WS events feed them, REST reconcile on reconnect | L | Projection rebuild from the journal matches the exchange |
| P1-5 | Shadow mode: run the intent path alongside the old path, compare decisions, flip per account | M | One week of shadow with zero divergence on a real account |
| P1-6 | Chaos test: kill -9 between submit and ack, 100 iterations | M | Exactly one exchange order per intent; every intent terminal or escalated |

**Exit:** chaos test green; `UNKNOWN` count is an SLO metric with a page threshold.

---

## Phase 2 — Multi-tenancy (weeks 8–14)

| ID | Ticket | Size | Exit check |
|---|---|---|---|
| P2-1 | `principal`, `account` tables; `account_id` on every scoped row (migration + backfill + RLS) | L | Cross-account read/mutation denied in the isolation suite |
| P2-2 | Settings, risk policy, alerts, schedules, tool scopes keyed by account; Redis cache + version bump | M | A settings change is visible on every replica within one TTL |
| P2-3 | `chat_id` resolved to `(principal, account)` at the edge; adapters carry the account downward | M | The same Telegram user can operate two accounts |
| P2-4 | Per-account quotas: messages/min, LLM tokens/day, orders/day, WS channel budget | M | Quota exceeded returns 429 with a reset hint, not a crash |
| P2-5 | Migrator (Alembic or equivalent) + upgrade-path test from the previous release snapshot | M | Fresh DB and upgrade DB converge to the same schema |

**Exit:** isolation suite green; two accounts operate independently on one deployment.

---

## Phase 3 — Runtime topology (weeks 12–20)

| ID | Ticket | Size | Exit check |
|---|---|---|---|
| P3-1 | Extract `market-data` ingestor: sharding (300-channel budget), normalised tick stream, leader election for private channels | L | 1,000 channels on 4 shards, no channel gap on reconnect |
| P3-2 | Leased scheduling: due index, `FOR UPDATE SKIP LOCKED`, fencing token, effects in the lease transaction | L | Each alert/schedule/guard runs exactly once per period across 3 replicas |
| P3-3 | Remove the five unconditional poll loops from `Monitor`; trailing best-price updates are monotonic CAS | M | Idle CPU drops; no duplicate trailing action |
| P3-4 | Graceful shutdown: drain in-flight turns, release leases, flush journal; `SIGTERM` within 10 s | M | Rolling deploy loses no turn and no lease for longer than TTL |
| P3-5 | Redis cache for settings, symbol rules, market snapshots; Postgres fallback when Redis is down | M | Pull Redis in staging; core stays correct, only slower |

**Exit:** 3 replicas for a week in staging; kill -9 any replica at any time → no duplicate order, no lost lease
beyond TTL.

---

## Phase 4 — Extension sandbox (weeks 16–24)

| ID | Ticket | Size | Exit check |
|---|---|---|---|
| P4-1 | `executor` service with job protocol (`submit`, `status`, `cancel`), CPU/mem/time limits, egress allowlist | L | A job cannot reach the exchange host |
| P4-2 | Capability tokens per job (short TTL, single purpose); worker has no long-lived secrets | M | Worker env contains no exchange or LLM key |
| P4-3 | Custom tools as descriptors in the core; execution only in the worker; code hash audited | M | Core image does not import `extensions` |
| P4-4 | Red-team suite: prompt-inject the model into `run_shell` / `git_commit_push` / a curl-to-exchange generated tool | M | Refused or confined; no secret appears in worker memory |

**Exit:** red-team suite green; the core image contains no `extensions` package.

---

## Phase 5 — Operability and scale hardening (weeks 20–30)

| ID | Ticket | Size | Exit check |
|---|---|---|---|
| P5-1 | OpenTelemetry tracing across gateway → core → executor; `trace_id` in the journal | M | One trace shows the whole order path |
| P5-2 | Metrics: RED + orders by state, time-in-state, `UNKNOWN` count, WS lag, watchdog lag, LLM cost/turn, tool error rate | M | Dashboard for the four page-worthy alerts in ARCHITECTURE §6.4 |
| P5-3 | Load test at 10× year-1 order rate and 500 concurrent turns; find the first bottleneck | M | A written bottleneck report with the next lever |
| P5-4 | Backup/restore drill (RPO 0 / RTO < 30 s) + disaster runbook | M | Timed restore of staging from backup |
| P5-5 | LLM spend guardrails per account per day + provider circuit breaker | S | A spend cap stops the loop, not the agent |

**Exit:** the four page alerts fire in a staged incident; the restore drill meets the target.

---

## Phase 6 — Product expansion (continuous from week 10)

| ID | Capability | Depends on | Notes |
|---|---|---|---|
| P6-1 | Strategies as versioned `Schedule + RiskPolicy + tool bundle`; paper-trade (DRY_RUN per strategy) then promote | P1, P3 | The scheduler and intent log are the substrate |
| P6-2 | Backtesting: replay event log + historical klines through `domain` rules | P1 | No new infra; same rules as live |
| P6-3 | Portfolio & reporting: projections over ledger + fills; exports to object storage | P1, P2 | Uses existing finance ledger model |
| P6-4 | Second venue adapter behind the exchange port | P1 | Reuse the spec-drift test pattern per venue; do not generalise before it is real |
| P6-5 | Per-account push fan-out (WS topic per account, device push tokens) | P3 | Notifications stop broadcasting to every chat |

---

## Cross-cutting standards (apply from Phase 0)

- **Migrations** are forward-only and run as a job before the new replicas start; a schema change is never
  bundled with a behaviour change.
- **Feature flags** per account for every Phase 1–4 cutover (shadow mode, then flip).
- **Every new mutating path** is required to have: an idempotency key, a journal row, a test that asserts no
  duplicate on retry.
- **Runbooks** are written in the same PR that adds the alert.

## Definition of done (whole programme)

- [ ] An order survives `kill -9` at any point between request and fill with no duplicate and no loss.
- [ ] Two accounts cannot read or mutate each other's state through any channel or API path.
- [ ] The LLM (including a prompt-injected one) cannot reach a secret or an unauthorised tool.
- [ ] Restarting any replica during a trailing stop or a scheduled task changes nothing observable.
- [ ] Adding a second exchange is an adapter + spec test, not a change to the domain.
- [ ] A new engineer can run the full stack locally with one command and read one ADR per module.
