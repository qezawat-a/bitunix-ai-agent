## What
<!-- One-sentence behavior change. -->

## Why
<!-- Link an issue/ADR and describe the user or operational need. -->

## How
<!-- Key design choices and relevant call sites. -->

## Risk and trust boundaries
<!-- Money / exchange / auth / ledger / storage / extensions / network / CI / none.
Path-based CI automatically requires two independent reviews for critical areas.
Optional risk:high/risk:hotfix labels may increase but cannot decrease the requirement. -->

## Tests and evidence
<!-- Commands/results; regression that fails before the fix; timeout/duplicate/
rollback/cancellation cases; real PostgreSQL where applicable. No credentials. -->

## Deployment notes
<!-- Env vars, migrations, feature flags, runtime compatibility, readiness/alerts. -->

## Rollback
<!-- Safe revert procedure and data/schema implications. -->

## Author checklist
- [ ] Focused change; <=400 handwritten changed lines or exception explained.
- [ ] Self-reviewed against `code-review-quick-checklist.md`.
- [ ] Offline tests, scoped lint, formatting and typing pass.
- [ ] Bug fix includes a regression test; contract tests are preserved.
- [ ] No real secrets in source, logs, fixtures or tool output.
- [ ] ADR/compatibility notes updated for architectural/dependency changes.
- [ ] Required independent reviewers requested; author/bots do not count.

## Reviewer summary
<!-- Overall impression, strengths, highest-severity issues, remaining risks.
Use 🔴 blocker / 🟡 suggestion / 💭 nit with location, why and a concrete suggestion. -->
