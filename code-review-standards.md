# Bitunix AI Agent — Code Review Standards

Version 1.1 · Bootstrap baseline: `823c79686aaa209f753ab577eb3eb16cfa3fa875`

## 1. Purpose and evidence

Keep money handling, exchange contracts, authentication and deployment reliability consistent. Reviews improve correctness, security, maintainability and developer understanding; automated tools own formatting preferences.

At the baseline, the offline suite has 198 passing tests but the only GitHub workflow builds Docker. The supplied screenshots show a finance initialization traceback (its final exception is not visible) and repeated private WebSocket login timeouts. Code inspection identified two concrete defects:

- PostgreSQL cannot execute the unhandled `INSERT OR IGNORE` statements in ledger seeding/tagging. This is consistent with, but does not conclusively prove, the screenshot's finance exception.
- `_run()` waited for `_login()` before starting its receive loop. Consequently, the acknowledgement could never be dispatched while login was waiting. Increasing the timeout alone would not fix it.

The bootstrap fixes both and adds offline lifecycle tests plus real PostgreSQL regressions. It preserves the generated exchange spec, signing algorithm, dry-run default and existing accounting representation. It does not rewrite authentication, extension isolation or ledger transaction semantics; these remain high-priority follow-up work.

## 2. Three lines of defense

1. **Author:** small change, self-review, regression tests, deployment/rollback notes.
2. **Automated CI:** offline tests, PostgreSQL integration, scoped lint/typing/formatting, secrets, runtime dependency audit and Docker smoke.
3. **Independent humans:** correctness, trust boundaries, money invariants, concurrency, operability and ADR alignment.

Get automated technical checks passing before requesting final human approval. The separate `Peer review approvals` check is expected to remain red until sufficient current-head reviews exist. Resolve change requests before merge; bots and the author do not count as approvers.

## 3. Risk-based approvals

| Risk | Examples | Independent human approvals |
|---|---|---|
| Low | Documentation and isolated test changes | 1 |
| Medium | Non-critical features/refactors | 1 |
| High | Exchange, engine/risk, ledger, storage, interfaces/auth, extensions, core/tool execution, configuration, CI/security controls, production dependencies, Docker | 2 |
| Hotfix | Emergency incident recovery | Same path-based requirement; no safety bypass |

`.github/workflows/review-policy.yml` classifies changed and renamed paths, examines collaborator/member/owner reviews and requires approvals on the current head commit. `risk:high` or `risk:hotfix` labels may raise, never lower, the requirement. Labels are optional; path classification always applies.

At least one high-risk reviewer should own the affected domain. The other must independently challenge the failure modes. If no second maintainer is available, recruit one rather than treating self-approval as a review. Emergency changes get an additional retrospective within one business day.

**Enforcement requires GitHub branch protection.** Workflow files alone do not prevent direct pushes or merges, and review-policy code itself must be protected through trusted maintainers/CODEOWNERS or a centrally managed ruleset. See `CONTRIBUTING.md` for administrator setup.

## 4. PR lifecycle and ownership

1. Open a focused branch: `feature/…`, `fix/…`, `refactor/…`, `security/…` or `hotfix/…`.
2. Author completes `.github/pull_request_template.md`: What, Why, How, Risk, Tests, deployment changes and rollback.
3. Technical checks run; reviewer studies requirements, related call sites and tests rather than only the diff.
4. Reviewer posts all substantive findings together, ordered by severity; author fixes issues or records an agreed follow-up.
5. On every push, technical checks rerun and old approvals no longer satisfy the policy.
6. Merge only when required checks pass, discussions are resolved and enough independent approvals exist. Prefer squash merge with `<type>(<scope>): <subject>`.
7. Validate the deployed service, including private WS authentication and persistence; a green image build is not readiness. Roll back on a safety regression and retain a regression test.

Aim for <=400 non-generated changed lines and one behavior change per PR. This bootstrap is an explicitly documented exception: review its CI/policy, SQL and WS portions separately. Isolate generated output from handwritten code and keep docs/spec drift checks intact. Architectural/trust-boundary changes need an ADR; dependency additions need compatibility and security justification.

| Role | Accountability |
|---|---|
| Author | Self-check, tests, readable diff, evidence, deployment and rollback notes |
| Reviewer/domain owner | Independent correctness/security review and actionable feedback |
| Tech lead | Reviewer availability, architecture decisions, disagreements, exceptions and follow-up ownership |
| CI/platform owner | Reliable checks, tool pin updates, branch rules and incident diagnostics |

## 5. Review standards

### Correctness and data safety

- Confirm behavior against requirements; test empty/malformed input, duplicates and partial failures.
- Preserve precise `Decimal`/integer minor-unit calculations; do not add float math to money-critical paths. Existing presentation floats are not proof of exact computation.
- Test new SQL against both backends. Never replace atomic conflict handling with a racy SELECT-then-INSERT.
- Require atomic multi-statement journal writes and rollbacks when changing ledger operations. Current per-statement commits are a known gap, not an endorsed pattern.
- Check idempotency, order/position sequencing and recovery after ambiguous network outcomes. Accepted orders are not necessarily filled.
- For async protocols, identify who reads acknowledgements, cancellation ownership, deadlines and task cleanup. Never wait for an event whose producer cannot run.

### Security

- Validate authorization in executable code, not just the LLM prompt. Never weaken a guard to preserve a “never refuse” product slogan.
- Keep credentials out of logs, exceptions, fixtures and tool output; assume server payloads can echo secrets.
- Examine injection, path traversal, outbound requests and command execution at every user/LLM-controlled boundary.
- New LLM-authored execution must not share privileged trading secrets; isolation/scoped tokens require a dedicated security design. Existing in-process extension execution is unresolved debt.
- Review default access, caller/account attribution, secret storage, token rotation and abuse limits on every interface change.
- A scanner failure is a blocker. Allowlist only an exact verified synthetic value at its exact path; never blanket-exempt tests or docs.

### Maintainability, performance and operations

- Prefer small responsibilities and explicit contracts over growing `Agent`'s global mutable object graph.
- Name important limits; validate network timeouts as positive and finite; expose configuration through settings.
- Keep blocking I/O off the event loop. Choose thread/async boundaries with connection ownership in mind; executor wrapping alone is not a universal fix.
- Bound loops, queues and fan-out; use jittered backoff that resets after useful recovery, not TCP connect alone.
- Persist critical state where necessary; test restart and replica behavior before promising multi-replica support.
- Expose sanitized failure counters and freshness. This patch adds private login failure totals/streaks to `ws.status()` (also visible through existing `/health`); it does not add a metrics server or redefine readiness.
- Preserve supported Python >=3.10 and Termux constraints. Pure-Python runtime support does not require native-free CI tooling.

### Testing

- Every bug fix needs a test that fails on the old behavior. Prefer offline fakes for the exchange.
- Exercise timeout, rejection, disconnect, cancellation, duplicate and restart cases—not only success.
- PostgreSQL CI must execute the real backend, not just assert translated SQL strings.
- Live tests remain opt-in (`python -m pytest -m live`) and must never run against a funded account as ordinary PR checks.
- Do not delete/weaken existing contract tests (`tests/test_spec_vs_docs.py`) or silently suppress failures.

## 6. Severity and constructive feedback

- 🔴 **Blocker:** security flaw, money/data corruption, broken contract, race/deadlock or critical unhandled failure. Must fix.
- 🟡 **Suggestion:** important validation, clarity, test or performance improvement. Fix or explicitly agree on an owned follow-up.
- 💭 **Nit:** optional polish not owned by tooling; does not block merge.

```text
🔴 Correctness: acknowledgement cannot be received
Location: bitunix_agent/exchange/ws.py, _run/_login
Why: login waits for a dispatch event before the sole receiver is started,
so even an immediate exchange response always times out.
Suggestion: start one supervised receive task before login and cancel/await
it on disconnect; add a fake-socket test delivering the ack through that task.
```

Give a specific location, failure scenario and alternative; ask if intent is unclear. Call out sound abstractions and strong tests. Do not drip-feed feedback or insist on personal style preferences.

## 7. What CI enforces today

| Check | Enforced scope |
|---|---|
| Offline tests | All non-live, non-PostgreSQL tests on Python 3.10 and 3.12, with coverage output |
| PostgreSQL integration | Actual PostgreSQL 16 seeding, repeated tags and conflict preservation in throwaway schemas |
| Lint | Repository-wide correctness rules E9/F63/F7/F82; full E4/E7/E9/F/I for new regression tests |
| Formatting | New regression test files only, avoiding unrelated mass rewrites |
| Types | Explicit baseline: config, WS, backend and money helpers; untyped-body checking is not yet enabled |
| Secrets | All tracked files in the candidate commit via checksum-pinned Gitleaks, redacted; not a full-history scan |
| Dependencies | Resolved production requirements including Slack; pip-audit fails on known vulnerabilities or scan errors |
| Docker smoke | Build, offline CLI and SQLite finance bootstrap; not a live private-WS test |
| Peer review approvals | One/two current-head independent maintainer approvals; branch protection must require this status |

No gate uses `continue-on-error`. Type scope and lint rule limits are explicit ratchets, not claims of full-codebase cleanliness. Broad runtime requirements still resolve at install time; a tested lock/constraint policy, automated tool updates and image digest pinning are follow-ups.

## 8. Rollout and improvement

**Day 1:** apply the bootstrap; run CI once on main; then enable branch protection using `CONTRIBUTING.md`; add independent collaborators/domain owners. Use PRs thereafter.

**Week 1:** a 30-minute walkthrough; review the SQL and WS regression examples; set ownership and alert thresholds for login failure streaks and stale private data. Record any migration/security debt explicitly.

**Weeks 2–4:** broaden lint/import rules and formatting in separate PRs; expand typing to trading, risk and interfaces. Add ledger fault-injection/atomicity tests, full-history secret scanning, token scope/isolation work and reproducible runtime dependency policy. Do not lower safety guards to make metrics look good.

**Monthly:** review turnaround, escaped defects, CI reliability and recurring findings. Update standards after incidents.

| Metric | Initial team target (not an existing measured baseline) |
|---|---|
| First substantive review | Within one business day |
| Reverts/escaped defects | Establish baseline, then reduce; investigate every money/security incident |
| CI failures/flaky checks on main | Near zero; quarantine only with owner, expiry and alternative coverage |
| Changed-code coverage | Aim >=70%; report total coverage now, add a diff-coverage gate separately |
| Regression test after incident | Before merging the fix |

Coverage percentage is a guide, not proof of accounting correctness. Never use comment counts or speed alone to rank reviewers.
