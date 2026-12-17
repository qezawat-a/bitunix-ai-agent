"""Scoring model for the Bitunix AI Agent testing-tool evaluation (reproducible)."""

WEIGHTS = {
    "fit": 0.30,        # fit to this codebase's actual risks (async, LLM loop, exchange signing)
    "evidence": 0.20,   # strength of independent evidence (adoption, maintained, testable now)
    "integration": 0.15,
    "security": 0.15,
    "cost": 0.10,
    "ops": 0.10,
}

# 1-10 scores, with rationale kept in the report
TOOLS = {
    "pytest-asyncio": dict(fit=10, evidence=9, integration=10, security=9, cost=10, ops=9,
        note="Already in requirements-dev; 45 async tests depend on it. Baseline."),
    "pytest-cov / coverage.py": dict(fit=9, evidence=9, integration=10, security=9, cost=10, ops=9,
        note="Measured 70.5% line coverage (3,960/5,614 stmts). Zero config."),
    "mutmut": dict(fit=9, evidence=7, integration=6, security=8, cost=9, ops=6,
        note="Only viable Python mutation tool that installs cleanly; needs a runner shim for this repo."),
    "Hypothesis": dict(fit=9, evidence=9, integration=8, security=9, cost=10, ops=8,
        note="Money math (to_cents, rounding), signing, validation are pure functions — ideal targets."),
    "Schemathesis": dict(fit=6, evidence=8, integration=5, security=8, cost=8, ops=7,
        note="Good for the 24-route HTTP API, but needs an OpenAPI spec that does not exist yet."),
    "Ruff": dict(fit=8, evidence=10, integration=10, security=8, cost=10, ops=10,
        note="Found 4 real defects (unused imports/vars) in one run; 19 functions over complexity 10."),
    "mypy": dict(fit=8, evidence=10, integration=8, security=8, cost=10, ops=9,
        note="No type-check config today; code has type hints in hot paths (risk.py, money.py)."),
    "import-linter": dict(fit=9, evidence=7, integration=7, security=8, cost=10, ops=8,
        note="ARCHITECTURE.md Phase 0 explicitly asks for it; today only __main__ imports interfaces."),
    "pip-audit": dict(fit=9, evidence=9, integration=10, security=10, cost=10, ops=10,
        note="Ran clean on requirements.txt (0 known vulns); environment has 3 Starlette advisories."),
    "Dependabot": dict(fit=9, evidence=10, integration=10, security=9, cost=10, ops=10,
        note="Free on GitHub; repo has no dependency update automation today."),
    "Semgrep OSS": dict(fit=8, evidence=8, integration=8, security=9, cost=10, ops=8,
        note="Custom rules for create_subprocess_shell / os.environ secrets / bare except in the LLM path."),
    "Bandit": dict(fit=6, evidence=7, integration=9, security=7, cost=10, ops=9,
        note="Python-native, low setup; weaker on async/LLM-specific patterns than Semgrep."),
    "Locust": dict(fit=7, evidence=8, integration=6, security=8, cost=9, ops=7,
        note="ARCHITECTURE Phase 5 needs 500 concurrent turns; no load test exists today."),
    "k6": dict(fit=6, evidence=9, integration=5, security=8, cost=8, ops=7,
        note="Strong tool but JS-based and another runtime for a pure-Python team."),
    "Sentry": dict(fit=8, evidence=10, integration=9, security=8, cost=5, ops=10,
        note="Best-in-class error tracking; paid at team scale (~$26/dev/mo)."),
    "OpenTelemetry": dict(fit=9, evidence=9, integration=7, security=8, cost=9, ops=7,
        note="ARCHITECTURE §6.4 names it; needed for trace_id in journal + RED metrics."),
    "pytest-xdist": dict(fit=8, evidence=9, integration=10, security=9, cost=10, ops=9,
        note="198 tests in 7.2s today — low urgency, but useful once mutation/API tests grow."),
    "testcontainers": dict(fit=6, evidence=8, integration=5, security=8, cost=8, ops=6,
        note="Postgres path is real (pg8000) but only lightly tested; no Docker in CI today."),
}

def weighted(scores):
    return round(sum(scores[k] * WEIGHTS[k] for k in WEIGHTS), 2)

if __name__ == "__main__":
    rows = [(name, weighted(s)) for name, s in TOOLS.items()]
    for name, s in sorted(rows, key=lambda x: -x[1]):
        print(f"{s:5.2f}  {name}")
