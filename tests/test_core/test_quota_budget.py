"""Shared API usage must stay isolated during mocked requests."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from core import quota_budget


def test_default_budget_uses_only_the_test_ledger(tmp_path):
    assert quota_budget.STATE_FILE.is_relative_to(tmp_path)
    assert quota_budget.used_today() == 0

    quota_budget.record_requests(7, corpus="admrules")
    assert quota_budget.load()[quota_budget.today_key()] == {"admrules": 7}
    assert quota_budget.used_today(path=quota_budget.STATE_FILE) == 7
    with pytest.raises(RuntimeError, match="quota guardrail"):
        quota_budget.ensure_headroom(expected_requests=1, corpus="admrules", daily_budget=10)
    quota_budget.ensure_headroom(expected_requests=1, corpus="admrules", daily_budget=10, path=tmp_path / "other.json")


@pytest.mark.parametrize("corpus,used,needed", [
    ("ordinances", 209161, 1796),
    ("precedents", 209515, 51033),
    ("admrules", 210000, 1),
])
def test_cache_step_exposes_reset_only_for_a_recoverable_budget_failure(
    tmp_path, monkeypatch, corpus, used, needed,
):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(quota_budget, "today_key", lambda: "2027-01-01")
    midnight = int(datetime(2027, 1, 2, tzinfo=ZoneInfo("Asia/Seoul")).timestamp())
    monkeypatch.setattr(quota_budget, "time", lambda: midnight - 8 * 3600)
    quota_budget.record_requests(used, corpus="earlier")

    def fetch():
        quota_budget.ensure_headroom(expected_requests=needed, corpus=corpus, daily_budget=300000)

    with pytest.raises(RuntimeError, match=f"used={used} expected={needed}"):
        quota_budget.run_cache_step(fetch)
    assert output.read_text() == f"quota_reset={midnight}\n"
    assert quota_budget.used_today() == used
    monkeypatch.setattr(quota_budget, "today_key", lambda: "2027-01-02")
    quota_budget.run_cache_step(fetch)
    assert quota_budget.used_today() == 0
    assert quota_budget.load()["2027-01-01"] == {"earlier": used}


@pytest.mark.parametrize("needed,remaining", [(1, 8 * 3600 + 1), (71, 60), (None, 60)])
def test_cache_step_does_not_defer_unrelated_or_unrecoverable_failures(tmp_path, monkeypatch, needed, remaining):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(quota_budget, "today_key", lambda: "2027-01-01")
    midnight = int(datetime(2027, 1, 2, tzinfo=ZoneInfo("Asia/Seoul")).timestamp())
    monkeypatch.setattr(quota_budget, "time", lambda: midnight - remaining)
    quota_budget.record_requests(70, corpus="earlier")

    def fetch():
        if needed is None:
            raise RuntimeError("quota guardrail mentioned in another error")
        quota_budget.ensure_headroom(expected_requests=needed, corpus="ordinances", daily_budget=100)

    with pytest.raises(RuntimeError, match="quota guardrail"):
        quota_budget.run_cache_step(fetch)
    assert not output.exists()


@pytest.mark.parametrize("bad", [b"{", b"null", b"[]", b'{"2027-01-02":{"laws":-100}}'])
def test_unreadable_quota_ledger_cannot_reset_the_day(monkeypatch, bad):
    path = quota_budget.STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bad)
    monkeypatch.setattr(quota_budget, "today_key", lambda: "2027-01-02")
    with pytest.raises(RuntimeError, match="quota"):
        quota_budget.record_attempt("laws")
    assert path.read_bytes() == bad
