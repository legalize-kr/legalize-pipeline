"""Workflow coverage for ordinance history cache and daily updates."""

from pathlib import Path

import yaml


def test_cache_workflows_preserve_all_pending_runs():
    paths = (
        ".github/workflows/daily-laws-update.yml",
        ".github/workflows/daily-precedent-update.yml",
        ".github/workflows/daily-admrule-update.yml",
        ".github/workflows/daily-ordinance-update.yml",
        ".github/workflows/daily-cache-refresh.yml",
    )
    for path in paths:
        workflow = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        assert workflow["concurrency"]["group"] == "workspace-cache"
        assert workflow["concurrency"]["cancel-in-progress"] == "false"
        assert workflow["concurrency"]["queue"] == "max"
        assert workflow["env"]["LAW_API_DAILY_BUDGET"] == "300000"


def test_daily_cache_refresh_resumes_bounded_ordinance_history_backfill():
    text = Path(".github/workflows/daily-cache-refresh.yml").read_text(encoding="utf-8")

    assert "LEGALIZE_CACHE_DIR: ${{ secrets.LEGALIZE_CACHE_DIR }}" in text
    assert text.index("Link persistent cache") < text.index("Fetch ordinances cache")
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert int(workflow["jobs"]["refresh"]["timeout-minutes"]) == 600 + 8 * 60
    assert workflow["env"]["LAW_API_DAILY_BUDGET"] == "300000"
    assert workflow["env"]["ORDINANCE_MAX_NEW_DETAILS"] == (
        "${{ inputs.ordinance_max_new_details || '20000' }}"
    )
    ordinance_input = workflow["on"]["workflow_dispatch"]["inputs"][
        "ordinance_max_new_details"
    ]
    assert ordinance_input["default"] == "20000"
    assert workflow["on"]["workflow_dispatch"]["inputs"]["refresh_precedents"]["default"] == "false"
    assert workflow["on"]["workflow_dispatch"]["inputs"]["recheck_precedent_no_result"]["default"] == "false"
    assert workflow["on"]["workflow_dispatch"]["inputs"]["precedents_only"]["default"] == "false"
    steps_by_id = {step["id"]: step for step in workflow["jobs"]["refresh"]["steps"] if "id" in step}
    for step_id in ("fetch_laws", "fetch_admrules", "fetch_ordinances"):
        assert steps_by_id[step_id]["if"] == "${{ inputs.precedents_only != true }}"
    assert "if" not in steps_by_id["fetch_precedents"]
    assert (
        'python -m ordinances.fetch_cache --history --display 500 --max-new-details "$ORDINANCE_MAX_NEW_DETAILS"'
        in text
    )
    assert "--refresh" in text
    assert "--recheck-no-result" in text
    for step_id in ("fetch_laws", "fetch_precedents", "fetch_admrules", "fetch_ordinances"):
        assert f"id: {step_id}\n        continue-on-error: true" in text
        assert f"steps.{step_id}.outcome" in text
    assert "name: Report cache fetch failures" in text
    assert 'python -m cache.baseline --cache-dir "$LEGALIZE_CACHE_DIR" --output cache-baseline.json' in text
    assert "path: ${{ env.PIPELINE_REPO }}/cache-baseline.json" in text
    gate = text.index("python -m cache.baseline")
    upload = text.index("name: Upload baseline artifact")
    report = text.index("name: Report cache fetch failures")
    assert gate < upload < report


def test_ordinance_refresh_verifies_the_full_published_history():
    workflow = yaml.load(Path(".github/workflows/daily-cache-refresh.yml").read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["refresh"]["steps"]
    checkout = next(step["with"] for step in steps
                    if step.get("with", {}).get("repository") == "legalize-kr/ordinance-kr")
    assert checkout["fetch-depth"] == "0"
    fetch = next(step for step in steps if step.get("id") == "fetch_ordinances")
    assert f'--published-repo "$GITHUB_WORKSPACE/{checkout["path"]}"' in fetch["run"]


def test_daily_ordinance_update_still_updates_validates_and_pushes():
    text = Path(".github/workflows/daily-ordinance-update.yml").read_text(encoding="utf-8")

    yaml.compose(text)
    assert "fetch-depth: 0" in text
    update = text.index("python -m ordinances.update")
    validate = text.index("python -m ordinances.validate")
    push = text.index("git push")
    assert update < validate < push
    assert '--limit "$LIMIT" --days 14 --commit\n' in text
    assert '"$ORDINANCE_KR_REPO" --days 14 --commit --check-source' in text
    assert "git log origin/main..HEAD --oneline" in text


def test_daily_precedent_update_verifies_full_list_before_push():
    text = Path(".github/workflows/daily-precedent-update.yml").read_text(encoding="utf-8")
    assert text.index("python -m precedents.update") < text.index("--check-full-list") < text.index("git push")
    assert "--refresh-recent" in text
    assert "--refresh-all" in text
    assert "--recheck-no-result" in text
    assert '--workers "$WORKERS"' in text
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert workflow["on"]["schedule"] == [{"cron": "0 2 * * 6"}]
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["days"]["default"] == "730"
    assert inputs["retry_ids"]["default"] == ""
    assert inputs["refresh_all"]["default"] == "false"
    assert inputs["recheck_no_result"]["default"] == "false"
    assert inputs["workers"]["default"] == "20"
    assert workflow["jobs"]["update"]["timeout-minutes"] == "360"
    step = next(s for s in workflow["jobs"]["update"]["steps"] if s["name"] == "Run precedent update")
    assert step["env"]["RETRY_IDS"] == "${{ inputs.retry_ids }}"
    assert step["env"]["REFRESH_ALL"] == "${{ inputs.refresh_all }}"
    assert step["env"]["RECHECK_NO_RESULT"] == "${{ inputs.recheck_no_result }}"
    assert step["env"]["WORKERS"] == "${{ inputs.workers || '20' }}"
    assert '--retry-ids "$RETRY_IDS"' in step["run"]


def test_limited_administrative_and_ordinance_probes_cannot_push():
    for dataset, condition in (
        ("admrule", "${{ inputs.limit == '' && steps.update.outputs.review == '' }}"),
        ("ordinance", "${{ inputs.limit == '' }}"),
    ):
        path = Path(f".github/workflows/daily-{dataset}-update.yml")
        workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        steps = workflow["jobs"]["update"]["steps"]
        push = next(step for step in steps if "git push" in step.get("run", ""))
        assert push["if"] == condition


def test_daily_laws_update_has_time_for_existing_backfill_and_audits():
    text = Path(".github/workflows/daily-laws-update.yml").read_text(encoding="utf-8")

    yaml.compose(text)
    assert "timeout-minutes: 360" in text
    update = text.index("python -m laws.update --days 14 --check-full-list --backfill-missing-from-cache")
    validate = text.index("python -m laws.validate")
    cache_audit = text.index("python -m laws.audit_cache_vs_repo")
    history_audit = text.index("python -m laws.audit_history_vs_git")
    push = text.index("git push")
    assert update < validate < cache_audit < history_audit < push
    assert "--fail-on-git-msts-missing-from-history" in text
