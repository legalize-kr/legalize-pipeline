"""Tests for admrules/update.py and its daily publication step."""

import os
import subprocess
from pathlib import Path

import yaml

from admrules import update


def test_run_fetches_then_imports(tmp_path, monkeypatch):
    class Counter:
        def snapshot(self):
            return (1, 2, 3)

    calls = []
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: calls.append(("fetch", kwargs)) or [{"행정규칙일련번호": "1"}])
    monkeypatch.setattr(update, "fetch_details", lambda entries, workers, limit: calls.append(("details", entries, workers, limit)) or Counter())
    monkeypatch.setattr(update, "_committed_serials", lambda repo: set())
    monkeypatch.setattr(
        update,
        "import_from_cache",
        lambda repo, limit, commit, serials, skip_dedup: calls.append(("import", repo, limit, commit, serials, skip_dedup))
        or {"written": 4, "committed": 5, "skipped": 6, "errors": 7},
    )

    monkeypatch.setattr(update, "_date_range", lambda days: f"range-{days}")
    stats = update.run(repo=tmp_path, limit=10, workers=2, commit=True, knd=["1"], org="1741000")

    assert stats == {
        "cached": 1,
        "fetched": 2,
        "fetch_errors": 3,
        "written": 4,
        "committed": 5,
        "skipped": 6,
        "errors": 7,
    }
    assert calls[0] == ("fetch", {"knd_values": ["1"], "org": "1741000", "max_entries": 10, "date_range": "range-14"})
    assert calls[2] == ("import", tmp_path, None, True, ["1"], True)


def test_run_imports_only_uncommitted_current_serials(tmp_path, monkeypatch):
    class Counter:
        def snapshot(self):
            return (2, 0, 0)

    imported = []
    monkeypatch.setattr(
        update,
        "fetch_all_current",
        lambda **kwargs: [
            {"행정규칙일련번호": "1"},
            {"행정규칙일련번호": "2"},
            {"행정규칙일련번호": "2"},
        ],
    )
    monkeypatch.setattr(update, "fetch_details", lambda entries, workers, limit: Counter())
    monkeypatch.setattr(update, "_committed_serials", lambda repo: {"1"})
    monkeypatch.setattr(
        update,
        "import_from_cache",
        lambda repo, limit, commit, serials, skip_dedup: imported.extend(serials)
        or {"written": 1, "committed": 1, "skipped": 0, "errors": 0},
    )
    monkeypatch.setattr(update, "_date_range", lambda days: f"range-{days}")

    update.run(repo=tmp_path, commit=True, knd=["1"])

    assert imported == ["2"]


def test_daily_admrule_requests_share_the_same_throttle():
    workflows = Path(__file__).parents[2] / ".github/workflows"
    for name, job, step_id in [
        ("daily-admrule-update.yml", "update", "update"),
        ("daily-cache-refresh.yml", "refresh", "fetch_admrules"),
    ]:
        steps = yaml.safe_load((workflows / name).read_text())["jobs"][job]["steps"]
        step = next(step for step in steps if step.get("id") == step_id)
        assert "python -m admrules." in step["run"]
        assert step["env"]["LAW_API_REQUEST_DELAY_SECONDS"] == "0.2"


def test_daily_withheld_publication_fails_after_upload(tmp_path):
    from admrules.weekend import git

    workflow = Path(__file__).parents[2] / ".github/workflows/daily-admrule-update.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["update"]["steps"]
    upload = next(step for step in steps if step.get("id") == "review_artifact")
    withheld, push = steps[-2:]
    assert steps.index(upload) < steps.index(withheld)
    assert "steps.update.outputs.review != ''" in withheld["if"]
    assert "steps.update.outputs.review == ''" in push["if"] and "inputs.limit == ''" in push["if"]

    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "initial commit")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    summary = tmp_path / "summary.md"
    env = dict(os.environ, GITHUB_STEP_SUMMARY=str(summary), REVIEW_ARTIFACT_URL="https://example.invalid/candidate")
    result = subprocess.run(["bash", "-e", "-c", withheld["run"]], cwd=tmp_path, env=env, capture_output=True)
    assert result.returncode == 1 and b"::error" in result.stdout
    assert env["REVIEW_ARTIFACT_URL"] in summary.read_text()
    subprocess.run(["bash", "-e", "-c", push["run"]], cwd=tmp_path, env=env, check=True)
    assert "No new commits to publish" in summary.read_text()
