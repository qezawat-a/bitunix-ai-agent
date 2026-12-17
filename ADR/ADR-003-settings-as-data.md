# ADR-003 — Settings and risk state are data, not environment variables

**Status:** Proposed · 2026-12-17

## Context
`Settings` is a process-global dataclass populated from `os.environ`; chat `set` commands write to a DB table
and then mutate `os.environ` (`extensions/store.py`, `config.py`). `RiskManager` keeps the kill switch, the day
and realised PnL in memory (`engine/risk.py`). With more than one replica, replicas disagree; a restart loses
the kill switch and resets the daily loss counter.

## Decision
- Environment variables are **bootstrap defaults only**.
- Settings are versioned rows per account in Postgres, cached in Redis with a short TTL; a write bumps the
  version so every replica sees it within one TTL.
- `risk_state` (`kill_switch`, `realized_today`, `day`) is a row per account, loaded on boot, mutated through
  audited commands, and rebuilt from the journal if lost.
- Secrets stay in the same store but are write-only: masked on read, never returned by `get_settings`.

## Consequences
**Easier:** replicas agree; chat-set settings take effect everywhere without restart; the kill switch survives
deploys; risk state can be audited per account.
**Harder:** a settings store, cache invalidation and a migration path from `os.environ`; every read that used
`settings.foo` now needs an account-scoped accessor.
**Rejected:** keeping env as the source of truth (divergence across replicas); a config service (premature).
