"""Execute refresh workflow steps with controlled disk and fetch results."""

import os
import runpy
import subprocess
import sys
from datetime import datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import patch

import pytest
import yaml

from core import quota_budget


def refresh_steps():
    workflow = yaml.load(
        Path('.github/workflows/daily-cache-refresh.yml').read_text(encoding='utf-8'),
        Loader=yaml.BaseLoader,
    )
    return workflow['jobs']['refresh']['steps']


def test_admrule_refresh_uses_published_history():
    steps = refresh_steps()
    checkout = next(step['with'] for step in steps
                    if step.get('with', {}).get('repository') == 'legalize-kr/admrule-kr')
    assert checkout['fetch-depth'] == '0'
    fetch = next(step for step in steps if step.get('id') == 'fetch_admrules')
    assert f'--published-repo "$GITHUB_WORKSPACE/{checkout["path"]}"' in fetch['run']


@pytest.mark.parametrize('cache_exists,available,expected', [
    (False, 20_000_000_000, 1),
    (False, 24_999_999_999, 1),
    (False, 25_000_000_000, 0),
    (True, 999_999_999, 1),
    (True, 1_000_000_000, 0),
    (True, 20_000_000_000, 0),
])
def test_preflight_checks_cache_filesystem(tmp_path, cache_exists, available, expected):
    steps = refresh_steps()
    names = [step.get('name') for step in steps]
    assert names.index('Disk preflight') < names.index('Link persistent cache')
    step = steps[names.index('Disk preflight')]
    cache = tmp_path / 'new parent' / 'persistent cache'
    if cache_exists:
        cache.mkdir(parents=True)
    df = tmp_path / 'df'
    df.write_text(
        '#!/bin/bash\n'
        '[[ "${@: -1}" == "$EXPECTED_DISK_PATH" ]] || exit 2\n'
        'if [[ "$*" == *"--output=avail"* ]]; then\n'
        f'  printf "Avail\\n{available}\\n"\n'
        'fi\n',
        encoding='utf-8',
    )
    df.chmod(0o755)
    result = subprocess.run(
        ['bash', '-eo', 'pipefail', '-c', step['run']],
        cwd=tmp_path,
        env={**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}',
             'LEGALIZE_CACHE_DIR': str(cache),
             'EXPECTED_DISK_PATH': str(cache if cache_exists else tmp_path)},
        capture_output=True, text=True,
    )
    assert result.returncode == expected
    assert cache.exists() == cache_exists
    if expected:
        assert '::error::Insufficient disk' in result.stdout
        assert str(available) in result.stdout
        assert str(1_000_000_000 if cache_exists else 25_000_000_000) in result.stdout


@pytest.mark.parametrize('outcome', ['success', 'skipped', 'cancelled', 'failure'])
@pytest.mark.parametrize('fetch', ['laws', 'precedents', 'admrules', 'ordinances'])
def test_report_only_marks_actual_fetch_failures(tmp_path, outcome, fetch):
    step = next(step for step in refresh_steps()
                if step.get('name') == 'Report cache fetch failures')
    script = step['run']
    for name in ('laws', 'precedents', 'admrules', 'ordinances'):
        script = script.replace(
            '${{ steps.fetch_' + name + '.outcome }}',
            outcome if name == fetch else 'success',
        )
    summary = tmp_path / 'summary.md'
    result = subprocess.run(
        ['bash', '-eo', 'pipefail', '-c', script], cwd=tmp_path,
        env={**os.environ, 'GITHUB_STEP_SUMMARY': str(summary)},
        capture_output=True, text=True,
    )
    assert result.returncode == (1 if outcome == 'failure' else 0)
    assert result.stdout.count('::error::') == (1 if outcome == 'failure' else 0)
    report = summary.read_text(encoding='utf-8')
    for name in ('laws', 'precedents', 'admrules', 'ordinances'):
        assert f'- {name}: {outcome if name == fetch else "success"}' in report
    assert 'before continue-on-error' in report


@pytest.mark.parametrize("corpus", ["laws", "precedents", "admrules", "ordinances"])
def test_fetch_cli_signals_exhaustion_before_any_requests(tmp_path, monkeypatch, corpus):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(quota_budget, "ensure_headroom", partial(quota_budget.ensure_headroom, daily_budget=100))
    monkeypatch.setattr(quota_budget, "today_key", lambda: "2027-01-01")
    monkeypatch.setattr(quota_budget, "time", lambda: datetime(2027, 1, 1, 16, 11, tzinfo=ZoneInfo('Asia/Seoul')).timestamp())
    quota_budget.record_requests(70, corpus="earlier")
    module = f"{corpus}.fetch_cache"
    monkeypatch.setattr(sys, "argv", [module])
    monkeypatch.delitem(sys.modules, module, raising=False)
    with (
        patch("requests.get", side_effect=AssertionError("unexpected request")) as get,
        pytest.raises(RuntimeError, match="used=70 expected=1 budget=100"),
    ):
        runpy.run_module(module, run_name="__main__")
    get.assert_not_called()
    assert output.read_text() == f"quota_reset={int(datetime(2027, 1, 2, tzinfo=ZoneInfo('Asia/Seoul')).timestamp())}\n"


@pytest.mark.parametrize("remaining", [0, 1, 14400, 28115, 28800])
def test_quota_wait_uses_the_same_deadline_in_both_steps(remaining):
    steps = [s for s in refresh_steps() if "RESET_AT" in s.get("env", {})]
    assert len(steps) == 2
    elapsed = 0
    for step in steps:
        assert step["if"] == step["env"]["RESET_AT"]
        for name in ("laws", "admrules", "precedents", "ordinances"):
            assert f"steps.fetch_{name}.outputs.quota_reset" in step["if"]
        result = subprocess.run(
            ["bash", "-e", "-c", 'function date() { echo "$NOW"; }\n'
             'function sleep() { echo "slept $1"; }\n' + step["run"]],
            env={**os.environ, "NOW": str(1000 + elapsed), "RESET_AT": str(1000 + remaining)},
            check=True, capture_output=True, text=True,
        )
        for line in result.stdout.splitlines():
            if line.startswith("slept "):
                seconds = int(line.split()[1])
                assert 0 < seconds <= 4 * 3600
                elapsed += seconds
    assert elapsed == remaining


@pytest.mark.parametrize("corpus", ["laws", "precedents", "admrules", "ordinances"])
@pytest.mark.parametrize("retry,other_error", [("success", False), ("success", True), ("failure", False),
                                               ("skipped", False), ("cancelled", False)])
def test_only_a_successful_retry_clears_its_own_failure(tmp_path, corpus, retry, other_error):
    steps = refresh_steps()
    by_id = {s["id"]: s for s in steps if "id" in s}
    first = by_id[f"fetch_{corpus}"]
    resumed = by_id[f"retry_{corpus}"]
    assert resumed["if"] == "${{ steps.fetch_" + corpus + ".outputs.quota_reset }}"
    for key in ("run", "env", "working-directory", "continue-on-error"):
        assert first[key] == resumed[key]
    assert steps.index(first) < steps.index(resumed) < next(
        i for i, s in enumerate(steps) if s.get("name") == "File-count regression gate"
    )
    report = next(s for s in steps if s.get("name") == "Report cache fetch failures")
    assert report["env"]["RETRY_" + corpus.upper()] == "${{ steps.retry_" + corpus + ".outcome }}"
    script = report["run"]
    for name in ("laws", "precedents", "admrules", "ordinances"):
        other = "precedents" if corpus == "laws" else "laws"
        failed = name == corpus or (name == other and other_error)
        script = script.replace("${{ steps.fetch_" + name + ".outcome }}", "failure" if failed else "success")
    summary = tmp_path / "summary"
    result = subprocess.run(
        ["bash", "-e", "-c", script], capture_output=True, text=True, check=False,
        env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary), "RETRY_" + corpus.upper(): retry},
    )
    assert result.returncode == int(retry != "success" or other_error)
    assert f"- {corpus}: {retry}" in summary.read_text().split("Fetch outcomes after quota reset:")[1]


def test_failed_collection_cannot_advance_the_file_count_baseline():
    steps = refresh_steps()
    names = [s.get("name") for s in steps]
    report = names.index("Report cache fetch failures")
    gate = names.index("File-count regression gate")
    save = names.index("Save the verified cache baseline")
    assert max(i for i, step in enumerate(steps) if step.get("id", "").startswith("retry_")) < gate < report < save
    assert "--check-only" in steps[gate]["run"] and ".cache-baseline.json" in steps[save]["run"]
    assert "if" not in steps[save] and "continue-on-error" not in steps[report]
