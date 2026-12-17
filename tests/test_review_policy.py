"""Run the actual approval-policy script against offline GitHub API responses."""

import io
import json
import textwrap
import urllib.request
from pathlib import Path

import pytest

POLICY = Path(__file__).resolve().parents[1] / ".github/workflows/review-policy.yml"


def review(login="reviewer-one", state="APPROVED", commit="head", user_type="User", association="COLLABORATOR"):
    return {
        "user": {"login": login, "type": user_type},
        "state": state,
        "commit_id": commit,
        "author_association": association,
    }


def run_policy(monkeypatch, tmp_path, files, reviews, labels=(), changed_files=None):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 9}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "qezawat-a/bitunix-ai-agent")
    monkeypatch.setenv("GH_TOKEN", "offline-test-only")
    pr = {
        "state": "open",
        "base": {"ref": "main"},
        "head": {"sha": "head"},
        "user": {"login": "author"},
        "changed_files": len(files) if changed_files is None else changed_files,
        "labels": [{"name": label} for label in labels],
    }

    def urlopen(request, timeout):
        path = request.full_url
        if "/files?" in path:
            payload = files
        elif "/reviews?" in path:
            payload = reviews
        else:
            payload = pr
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    source = POLICY.read_text().split("python3 - <<'PY'\n", 1)[1].rsplit("          PY", 1)[0]
    exec(compile(textwrap.dedent(source), str(POLICY), "exec"), {})


@pytest.mark.parametrize(
    "filename,count,passes",
    [
        ("README.md", 0, False),
        ("README.md", 1, True),
        ("bitunix_agent/exchange/ws.py", 1, False),
        ("bitunix_agent/exchange/ws.py", 2, True),
        (".github/workflows/review-policy.yml", 1, False),
        ("requirements.txt", 1, False),
        ("bitunix_agent/finance/ledger.py", 2, True),
    ],
)
def test_risk_paths_require_independent_reviews(monkeypatch, tmp_path, filename, count, passes):
    approvals = [review(login=f"reviewer-{i}") for i in range(count)]
    if passes:
        run_policy(monkeypatch, tmp_path, [{"filename": filename}], approvals)
    else:
        with pytest.raises(SystemExit) as error:
            run_policy(monkeypatch, tmp_path, [{"filename": filename}], approvals)
        assert error.value.code == 1


@pytest.mark.parametrize(
    "reviews",
    [
        [review(login="author")],
        [review(user_type="Bot")],
        [review(association="CONTRIBUTOR")],
        [review(commit="old-head")],
        [review(), review(state="CHANGES_REQUESTED")],
        [review(), review(state="DISMISSED")],
    ],
)
def test_invalid_or_revoked_approvals_cannot_merge(monkeypatch, tmp_path, reviews):
    with pytest.raises(SystemExit) as error:
        run_policy(monkeypatch, tmp_path, [{"filename": "README.md"}], reviews)
    assert error.value.code == 1


def test_comment_does_not_revoke_valid_approval(monkeypatch, tmp_path):
    run_policy(monkeypatch, tmp_path, [{"filename": "README.md"}], [review(), review(state="COMMENTED")])


def test_duplicate_review_does_not_count_twice(monkeypatch, tmp_path):
    with pytest.raises(SystemExit):
        run_policy(monkeypatch, tmp_path, [{"filename": "bitunix_agent/exchange/ws.py"}], [review(), review()])


def test_renamed_critical_path_cannot_downgrade_risk(monkeypatch, tmp_path):
    files = [{"filename": "misc.py", "previous_filename": "bitunix_agent/exchange/ws.py"}]
    with pytest.raises(SystemExit):
        run_policy(monkeypatch, tmp_path, files, [review()])


def test_high_label_can_only_raise_requirement(monkeypatch, tmp_path):
    with pytest.raises(SystemExit):
        run_policy(monkeypatch, tmp_path, [{"filename": "README.md"}], [review()], labels=["risk:high"])


def test_incomplete_file_list_is_fail_closed(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="Incomplete file list"):
        run_policy(monkeypatch, tmp_path, [{"filename": "README.md"}], [review()], changed_files=2)
