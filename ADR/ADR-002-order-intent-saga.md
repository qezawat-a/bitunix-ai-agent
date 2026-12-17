# ADR-002 — The order path is a durable saga with a client idempotency key

**Status:** Proposed · 2026-12-17

## Context
Mutating tools run concurrently inside one model turn (`asyncio.gather` over `tool_calls`), confirmation is an
in-process gate with a 600 s TTL, and a network error after a submit has no durable record of whether the
exchange accepted the order. The REST client already mints `clientId` for `place_order` (`exchange/rest.py`)
but nothing ties it to a persisted intent.

## Decision
Every mutating exchange call passes through an `OrderIntent` aggregate created **before** the call:

`REQUESTED → CONFIRMED → SUBMITTED → ACKNOWLEDGED → FILLED | REJECTED | UNKNOWN`

- The idempotency key is minted server-side and used as the exchange `clientId`.
- A timeout / 5xx after submit moves the intent to `UNKNOWN`; it is **never** re-sent. A reconciler queries the
  order by `clientId` and resolves it, escalating after a budget.
- Mutating tools are serialised per account (row lock); read-only tools remain parallel.
- Confirmation is a persisted, single-use row bound to the requesting principal; a model cannot self-confirm.

## Consequences
**Easier:** exactly-once submission across crashes and retries; an auditable answer to "what did we intend and
what happened"; a UI can show pending/unknown states honestly.
**Harder:** a state machine and a reconciler to build and operate; an `UNKNOWN` state that must be surfaced
rather than hidden. Accepted, because duplicate orders are the failure users actually feel.
**Rejected:** fire-and-retry (duplicates); trusting the LLM to retry (it cannot know whether the exchange
accepted); in-memory intent (lost on restart).
