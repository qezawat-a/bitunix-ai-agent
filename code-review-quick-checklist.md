# Code Review Quick Checklist

Use alongside `code-review-standards.md` and `.github/pull_request_template.md`.

## Author pre-flight

- [ ] One logical change; aim <=400 handwritten changed lines or explain the exception.
- [ ] Explain What/Why/How, affected risk areas, tests, deployment and rollback.
- [ ] Self-review call sites and failure paths, not just the diff.
- [ ] Run `python -m pytest`, `python -m ruff check .` and `python -m mypy` after installing `requirements-dev.txt`.
- [ ] Run stricter lint/format checks on the new regression tests as specified in CI.
- [ ] Bug fixes include regressions that fail before the fix; do not weaken existing tests.
- [ ] No real credentials in source, fixtures, logs or tool output.
- [ ] Architecture/dependency/trust-boundary changes include ADR/compatibility notes.

## 🔴 Blockers — resolve before merge

- [ ] Behavior matches requirements; invalid, empty, duplicate and partial-failure cases are safe.
- [ ] Money remains precise; journal invariants and atomicity are preserved.
- [ ] New SQL executes on SQLite and real PostgreSQL; conflict handling is atomic.
- [ ] Async event producers can run while consumers wait; cancellation leaves no leaked tasks.
- [ ] Order writes are authorized, guarded and recoverable after ambiguous outcomes.
- [ ] User/LLM input cannot cross SQL, shell, file or network trust boundaries unchecked.
- [ ] No leaked secrets or unsafe exception/payload logging.
- [ ] No new privileged in-process LLM-code execution or weakened authentication.
- [ ] Critical state/retry behavior is safe through disconnects and restarts.
- [ ] Tests and required technical checks pass on the final head commit.

## 🟡 Suggestions — fix or agree an owned follow-up

- [ ] Names/contracts clarify intent; avoid growing global mutable state.
- [ ] Blocking I/O has a deliberate ownership/concurrency boundary.
- [ ] Timeouts are positive, finite and configurable; retries are bounded with jitter.
- [ ] Failure counters, freshness, alerts and readiness expectations are documented.
- [ ] Dependencies preserve Python 3.10 and supported runtime profiles.
- [ ] Docs/ADRs and deployment/rollback instructions match the implementation.

## 💭 Nits — optional

- [ ] Only flag polish not already handled by tooling; explain value rather than preference.

## Approval / merge

- [ ] Low/medium risk: at least one independent maintainer approval.
- [ ] High-risk paths (exchange/engine/ledger/storage/auth/extensions/core/config/CI/production dependencies): at least two.
- [ ] Approvals are on the current head; bots and the author do not count.
- [ ] Changes requested are resolved; a hotfix does not bypass the path-based requirement.
- [ ] Required checks are enforced by GitHub branch protection, not merely present in YAML.
- [ ] Production verification checks readiness/persistence, not only Docker build success.

Every review comment: **severity + location + why + concrete suggestion**. Include praise where earned.
