# ADR-005 — Scheduling runs under leases, not in-process poll loops

**Status:** Proposed · 2026-12-17

## Context
Five `asyncio` loops in `Monitor` (`engine/monitor.py`) poll alerts, trailing stops, scheduled tasks, auto-guard
and finance recurring items on 1–5 s ticks. They run unconditionally from `Monitor.start()`. With two replicas
each loop fires twice; a restart resets `next_run` and trailing `best_price`; idle cost grows with the number
of rules, not with activity.

## Decision
- Rules (alerts, schedules, guards, trailing) live in tables with a **due index** (`next_run_at`).
- A worker claims due rules with `SELECT … FOR UPDATE SKIP LOCKED` and holds a **lease** with a TTL and a
  fencing token; effects are written in the same transaction as the lease advance.
- Trailing/guard updates are monotonic compare-and-set on `best_price`; a stale worker's write is rejected.
- Alerts are evaluated from the market-data projection, not by re-fetching per rule on a timer.

## Consequences
**Easier:** exactly-once per period across N replicas; restarts resume from the table; no idle polling of every
rule; an operator can see a rule's lease and last run.
**Harder:** lease bookkeeping and clock discipline; a crashed worker's lease must expire before someone else
runs it (bounded staleness, acceptable for alerts, documented for trailing).
**Rejected:** an in-process scheduler (`apscheduler`) — same duplicate problem; a cron sidecar — cannot express
per-user rules with leases.
