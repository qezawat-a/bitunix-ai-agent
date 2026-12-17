# ADR-001 — Modular monolith with two forced splits

**Status:** Proposed · 2026-12-17

## Context
The system is one asyncio process where one `Agent` object owns the exchange client, database, finance ledger,
tool registry and monitor loops (`agent/core.py`, `agent/__main__.py`). Business logic, transport and untrusted
code share an address space. Two quality attributes are already violated by this: the LLM can run unspecified
code next to the exchange keys (trust), and market-data fan-out plus the five poll loops do not tolerate a
second replica (scale).

## Decision
Keep a **modular monolith** for chat, tools, risk, ledger and API, with enforced module boundaries (an
import-linter rule in CI). Split out exactly two processes where a quality attribute forces it:

1. `executor` — runs LLM-authored and shell code; holds no secrets.
2. `market-data` — owns exchange WebSocket connections and publishes normalised ticks; scales by shard.

## Consequences
**Easier:** one deployable to reason about, one transaction boundary, one language; the two forced splits are
the parts that are genuinely hostile to co-location.
**Harder:** the shared database is the coordination point and the blast radius; the module boundaries are a
convention that only the linter enforces. Reversible: if a module later needs independent scaling, its schema is
already a separate namespace and its dependency direction already points inward.
**Rejected:** microservices now (the interfaces are still moving; the team is small); single process forever
(the trust and fan-out problems cannot be fixed in-process).
