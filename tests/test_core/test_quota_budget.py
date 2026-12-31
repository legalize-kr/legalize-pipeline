"""Shared API usage must stay isolated during mocked requests."""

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
