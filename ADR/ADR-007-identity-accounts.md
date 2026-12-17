# ADR-007 — Identity is (principal, account), not a bare chat_id

**Status:** Proposed · 2026-12-17

## Context
`chat_id` is the only identity: Telegram uses `tg:<chat>`, the HTTP API takes a caller-supplied `chat_id`, and
"the first person who messages the bot becomes its owner" (`extensions/store.py`, `interfaces/telegram_bot.py`).
Settings, risk policy, alerts and notifications are therefore global to the deployment. `change_leverage` or a
`RISK_MAX_LEVERAGE` change affects everyone.

## Decision
- Introduce `Principal` (a person or a service) and `Account` (a trading/bookkeeping workspace that owns one API
  key profile, its positions, risk policy, ledger and settings).
- A channel address (`chat_id`) resolves at the edge to exactly one `(principal, account)`; adapters carry the
  resolved account downward.
- Every scoped table carries `account_id`; repositories require it (no default). Postgres RLS backs this up.
- Per-account quotas and rate limits are enforced at the gateway.

## Consequences
**Easier:** true multi-tenant isolation; per-account settings/risk; a team can share an account with roles;
audit can answer "which principal, on which account".
**Harder:** a data-model migration and a backfill; every existing `chat_id`-keyed query becomes account-scoped;
one extra lookup at the edge (cached).
**Rejected:** adding a nullable `user_id` column to existing tables (leaves the global defaults and the
permission model ambiguous).
