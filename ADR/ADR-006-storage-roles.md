# ADR-006 — Postgres is the system of record; Redis is cache only; SQLite stays for the local profile

**Status:** Proposed · 2026-12-17

## Context
Storage is one SQLite file or one Postgres schema accessed synchronously from async code through a translation
layer (`storage/backend.py`). The finance ledger shares the database. Nothing separates the two access patterns
(transactional money state vs high-frequency market ticks).

## Decision
- **Postgres** is the system of record for identity, intents, confirmations, journal, projections, ledger and
  settings. Transactions and row locks are the coordination mechanism.
- **Redis** holds only derivation-shaped data: tick cache/streams, rate-limit buckets, short-TTL caches, and
  distributed locks that always have a Postgres fallback.
- **SQLite** remains the supported store for the single-user local/Termux profile; it is not a deployment target
  for multi-replica or multi-tenant.
- Schema is split into namespaces per bounded context (`identity`, `trading`, `finance`, `extensions`, `ops`).

## Consequences
**Easier:** money state gets ACID and row locks; a future service split is mechanical because the schema is
already partitioned; the local profile keeps working offline.
**Harder:** two stores to operate (Redis is degradable, so the failure mode is latency, not loss); the SQL
translation layer must be replaced by repositories and a real migrator.
**Rejected:** Redis as primary (no transactions/row locks for money); SQLite everywhere (no concurrent writers).
