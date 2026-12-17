# Contributing and review-system rollout

Read [review standards](code-review-standards.md) and the [quick checklist](code-review-quick-checklist.md). The actual PR template and checks live under `.github/`.

## Apply this bootstrap

The patch is based on main commit `823c79686aaa209f753ab577eb3eb16cfa3fa875`. Use a clean working tree and keep your existing changes committed or safely stashed. Do not use `git reset --hard` or force an incompatible patch.

```bash
git switch main
git pull --ff-only origin main
git status --short
# Continue only if the working tree is clean.
git apply --check /path/to/bitunix-code-review.patch
git apply /path/to/bitunix-code-review.patch
python -m pip install -r requirements-dev.txt
python -m pytest
python -m ruff check .
python -m mypy
git diff --check
git diff --stat
git add .
git commit -m "fix(quality): establish reviews and repair database and websocket bootstrap"
git push origin main
```

This first direct push bootstraps the mechanism; once protection is enabled, all subsequent changes go through reviewed PRs. If main has changed and `git apply --check` fails, regenerate/rebase the patch against that commit rather than using `--reject`. To undo a committed bootstrap, use `git revert <bootstrap-commit>` through the normal review process; no database migration or data wipe is part of this patch.

## Local verification

CI uses Python 3.10 and 3.12. The default test selection excludes live exchange tests; PostgreSQL tests skip unless a disposable `TEST_DATABASE_URL` is provided.

```bash
python -m pytest -m "not live and not postgres" --cov --cov-report=term-missing
python -m ruff check .
python -m ruff check --select E4,E7,E9,F,I tests/test_sql_ignore.py tests/test_ws_login.py tests/test_postgres_ledger.py tests/test_review_policy.py
python -m ruff format --check tests/test_sql_ignore.py tests/test_ws_login.py tests/test_postgres_ledger.py tests/test_review_policy.py
python -m mypy
```

For real PostgreSQL integration, create a disposable database with a test-only account and set `TEST_DATABASE_URL`, then run `python -m pytest -m postgres`. Tests create/drop only their uniquely named schemas, but must never be pointed at a production database. Ordinary tests do not require trading, Telegram, LLM or GitHub credentials. To explicitly run real public exchange tests, use `python -m pytest -m live` outside normal CI.

## Production change notes

- `INSERT OR IGNORE` is translated to PostgreSQL `ON CONFLICT DO NOTHING`, including trailing-semicolon handling. SQLite behavior stays unchanged. No seed rows or ledger data are deleted.
- Private WS starts one supervised receiver before waiting for login, rejects unacknowledged authentication, awaits task cleanup and uses increasing jittered backoff after failed logins.
- `WS_LOGIN_TIMEOUT_S=10` is a positive finite deadline; invalid values fall back with a warning. Existing instances pick up new values via settings reload. It is not a workaround for bad API permissions/signatures.
- The configured Bitunix proxy is now passed to WS as well as REST. `websockets>=15` is required for the supported proxy API.
- `/health` already includes `ws.status()`. Private status now adds `login_failures_total`, `consecutive_login_failures` and sanitized `last_login_error`. These are per-process counters, not a Prometheus exporter. Existing `ok: true` is still liveness, not proof that private trading data is ready.
- Confirm `ws.private.logged_in` and data freshness after deployment. A sustained failure streak of five raises error-level logging; wire your own monitoring/alerts before enabling live trading.

## GitHub administrator step (not expressible in a git patch)

A git diff cannot change remote branch protection, repository merge settings, collaborator access, labels or training schedules. After the first main CI run succeeds, an administrator must enable:

1. Pull requests and at least one independent approval; dismiss stale approvals and require conversations resolved.
2. All eight required status contexts below, including the dynamic one/two-review policy.
3. Up-to-date branches, linear history, no force pushes/deletions and enforcement for administrators.
4. Trusted domain ownership for `.github/`, the review-policy workflow, auth, trading and ledger code. Configure real reviewers in CODEOWNERS when available—do not insert fictitious teams. The author cannot approve their own PR.

The following commands are optional **administrator-run configuration**, not part of the patch application. They require an authenticated GitHub CLI with repository administration rights. They are intended as a initial policy for this repository; if you already have protection/restriction rules, inspect and merge them instead of overwriting them blindly.

```bash
# Read existing protection first. A 404 may mean no existing rule (or missing access).
gh api repos/qezawat-a/bitunix-ai-agent/branches/main/protection

# Use squash merge as the repository default.
gh api --method PATCH repos/qezawat-a/bitunix-ai-agent \
  -F allow_squash_merge=true -F allow_merge_commit=false -F allow_rebase_merge=false

# Enable protection only after bootstrap CI is installed and green.
gh api --method PUT repos/qezawat-a/bitunix-ai-agent/branches/main/protection --input - <<'JSON'
{
  "required_status_checks": {
    "strict": true,
    "contexts": [
      "Offline tests (3.10)",
      "Offline tests (3.12)",
      "Quality checks",
      "PostgreSQL integration",
      "Secret scan",
      "Dependency audit",
      "Docker smoke",
      "Peer review approvals"
    ]
  },
  "enforce_admins": true,
  "required_pull_request_reviews": {
    "dismiss_stale_reviews": true,
    "require_code_owner_reviews": false,
    "required_approving_review_count": 1
  },
  "restrictions": null,
  "required_linear_history": true,
  "allow_force_pushes": false,
  "allow_deletions": false,
  "required_conversation_resolution": true
}
JSON
```

The workflow increases approvals to two for critical paths. Enable required code-owner review after assigning actual independent owners; otherwise a PR that modifies its own workflow could weaken the gate. A centrally managed GitHub ruleset is preferable when available. Private-repository protection features may depend on your GitHub plan. If you are currently the only maintainer, the review system intentionally cannot treat self-approval as an independent review.

Optional `risk:low`, `risk:medium`, `risk:high` and `risk:hotfix` labels can be created in GitHub. Critical paths are classified without labels, so missing labels do not bypass review requirements.

## Team adoption

- Owner/tech lead: arrange a 30-minute walkthrough in the first week, name domain reviewers and verify a sample PR cannot merge without approvals/checks.
- Platform owner: inspect the first CI run, connect the private-WS failure fields to monitoring and take ownership of tool/image updates.
- Monthly: review escaped defects, turnaround and flaky checks; adjust the documented targets and ownership.
- Next cleanup PRs: expand lint/typing/formatting, establish changed-line coverage, audit full git history for secrets and address ledger atomicity, token scopes and extension sandboxing. None of those architectural changes is silently implemented by this bootstrap.
