"""Tests for precedents/fetch_cache.py."""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import precedents.cache as prec_cache
import precedents.fetch_cache as fetch_cache_mod
from core.counter import Counter


@pytest.fixture(autouse=True)
def patch_prec_cache_dir(tmp_path: Path, monkeypatch):
    prec_dir = tmp_path / "precedent"
    prec_dir.mkdir(parents=True)
    monkeypatch.setattr(prec_cache, "PREC_CACHE_DIR", prec_dir)
    monkeypatch.setattr(fetch_cache_mod, "PREC_CACHE_DIR", prec_dir)
    monkeypatch.setattr(fetch_cache_mod, "_IDS_PATH", prec_dir / "precedent_ids.json")
    monkeypatch.setattr(fetch_cache_mod, "record_requests", lambda *args, **kwargs: None)
    monkeypatch.setattr(fetch_cache_mod, "ensure_headroom", lambda *args, **kwargs: None)


def _make_search_result(ids: list[str], total: int, page: int = 1) -> dict:
    return {
        "totalCnt": total,
        "page": page,
        "precedents": [{"판례일련번호": pid} for pid in ids],
    }


def test_fetch_all_ids_pagination(tmp_path: Path):
    """A short final page is complete when all reported IDs were returned."""
    page1 = _make_search_result(["1", "2", "3"], total=3)

    with patch("precedents.fetch_cache.search_precedents", return_value=page1):
        ids = fetch_cache_mod.fetch_all_ids()

    assert set(ids) == {"1", "2", "3"}


def test_fetch_all_ids_saves_file(tmp_path: Path):
    """fetch_all_ids writes precedent_ids.json with collected_at and ids."""
    page1 = _make_search_result(["111", "222"], total=2)

    with patch("precedents.fetch_cache.search_precedents", return_value=page1):
        fetch_cache_mod.fetch_all_ids()

    ids_path = fetch_cache_mod._IDS_PATH
    assert ids_path.exists()
    data = json.loads(ids_path.read_text(encoding="utf-8"))
    assert set(data["ids"]) == {"111", "222"}
    assert data["total"] == 2
    assert "collected_at" in data


@pytest.mark.parametrize("last", [
    _make_search_result([], 2, 2), _make_search_result(["1"], 2, 2),
    _make_search_result(["2"], 3, 2), _make_search_result(["2"], 2, 1),
    _make_search_result([""], 2, 2),
])
def test_partial_or_inconsistent_list_cannot_replace_inventory(last):
    fetch_cache_mod._IDS_PATH.write_text("previous")
    pages = [_make_search_result(["1"], 2), last]
    with patch("precedents.fetch_cache.search_precedents", side_effect=pages):
        with pytest.raises(RuntimeError, match="precedent"):
            fetch_cache_mod.fetch_all_ids(display=1)
    assert fetch_cache_mod._IDS_PATH.read_text() == "previous"


def test_fetch_detail_task_skip_cached(tmp_path: Path):
    """_fetch_detail_task increments cached counter when already cached."""
    prec_cache.put_detail("123456", b"<prec/>")
    counter = Counter()

    with patch("precedents.fetch_cache.get_precedent_detail") as mock_api:
        fetch_cache_mod._fetch_detail_task("123456", counter)

    mock_api.assert_not_called()
    c, f, e = counter.snapshot()
    assert c == 1
    assert f == 0


def test_fetch_detail_task_fetches_new(tmp_path: Path):
    """_fetch_detail_task increments fetched counter for new IDs."""
    counter = Counter()

    with patch("precedents.fetch_cache.get_precedent_detail", return_value=b"<prec/>"):
        fetch_cache_mod._fetch_detail_task("999999", counter)

    c, f, e = counter.snapshot()
    assert f == 1
    assert c == 0


def test_fetch_detail_task_error_counted(tmp_path: Path):
    """_fetch_detail_task increments errors counter on exception."""
    counter = Counter()

    with patch("precedents.fetch_cache.get_precedent_detail", side_effect=RuntimeError("fail")):
        fetch_cache_mod._fetch_detail_task("bad_id", counter)

    c, f, e = counter.snapshot()
    assert e == 1


def test_fetch_detail_task_skips_known_no_result(tmp_path: Path):
    """IDs in the negative cache set are skipped without calling the API."""
    counter = Counter()
    no_result = {"888"}

    with patch("precedents.fetch_cache.get_precedent_detail") as mock_api:
        fetch_cache_mod._fetch_detail_task("888", counter, no_result)

    mock_api.assert_not_called()
    assert counter.snapshot_all()["no_result"] == 1


def test_fetch_detail_task_records_no_result(tmp_path: Path):
    """NoResultError from the API persists the ID to the negative cache."""
    from precedents.api_client import NoResultError
    counter = Counter()
    no_result: set[str] = set()

    with patch(
        "precedents.fetch_cache.get_precedent_detail",
        side_effect=NoResultError("777", "no match"),
    ):
        fetch_cache_mod._fetch_detail_task("777", counter, no_result)

    assert "777" in no_result
    assert prec_cache.load_no_result_ids() == {"777"}
    assert counter.snapshot_all()["no_result"] == 1
    c, f, e = counter.snapshot()
    assert e == 0  # no_result is not an error


def test_main_exits_when_detail_fetch_has_errors(monkeypatch):
    fetch_cache_mod._IDS_PATH.write_text(
        json.dumps({"ids": ["bad"], "total": 1}, ensure_ascii=False),
        encoding="utf-8",
    )

    monkeypatch.setattr(sys, "argv", ["precedents.fetch_cache", "--skip-list", "--workers", "1"])
    monkeypatch.setattr(
        fetch_cache_mod,
        "_fetch_detail_task",
        lambda prec_id, counter, no_result_ids=None, **_kwargs: counter.inc("errors"),
    )

    with pytest.raises(SystemExit, match="precedent detail fetch failed: errors=1"):
        fetch_cache_mod.main()


def test_fetch_detail_task_refresh_bypasses_cache():
    prec_cache.put_detail("123", b"<old/>")
    counter = Counter()

    with patch("precedents.fetch_cache.get_precedent_detail", return_value=b"<new/>") as mock_api:
        fetch_cache_mod._fetch_detail_task("123", counter, refresh=True)

    mock_api.assert_called_once_with("123", refresh=True)
    snap = counter.snapshot_all()
    assert snap["fetched"] == 1
    assert snap["api_requests"] == 1
    assert snap.get("cached", 0) == 0


def test_fetch_detail_task_recheck_no_result_restores_and_keeps_missing():
    from precedents.api_client import NoResultError

    counter = Counter()
    no_result = {"777", "888"}
    restored: set[str] = set()
    prec_cache.add_no_result_id("777")
    prec_cache.add_no_result_id("888")

    def api_stub(prec_id, *, refresh=False):
        assert refresh is True
        if prec_id == "777":
            return b"<PrecService/>"
        raise NoResultError(prec_id, "still missing")

    with patch("precedents.fetch_cache.get_precedent_detail", side_effect=api_stub):
        fetch_cache_mod._fetch_detail_task(
            "777", counter, no_result, recheck_no_result=True, restored_ids=restored
        )
        fetch_cache_mod._fetch_detail_task(
            "888", counter, no_result, recheck_no_result=True, restored_ids=restored
        )

    assert restored == {"777"}
    snap = counter.snapshot_all()
    assert snap["fetched"] == 1
    assert snap["restored"] == 1
    assert snap["no_result"] == 1
    assert snap["api_requests"] == 2
    assert prec_cache.load_no_result_ids() == {"777", "888"}


def test_main_refresh_and_recheck_budget_and_clear(monkeypatch):
    from precedents.api_client import NoResultError

    fetch_cache_mod._IDS_PATH.write_text(
        json.dumps({"ids": ["101", "102", "103"], "total": 3}, ensure_ascii=False),
        encoding="utf-8",
    )
    prec_cache.put_detail("101", b"<PrecService/>")
    prec_cache.add_no_result_id("102")
    prec_cache.add_no_result_id("103")

    budgets = []
    recorded = []
    calls = []

    monkeypatch.setattr(fetch_cache_mod, "ensure_headroom", lambda **kw: budgets.append(kw["expected_requests"]))
    monkeypatch.setattr(fetch_cache_mod, "record_requests", lambda count, **kw: recorded.append(count))

    def api_stub(prec_id, *, refresh=False):
        calls.append((prec_id, refresh))
        if prec_id == "103":
            raise NoResultError(prec_id, "missing")
        return b"<PrecService/>"

    monkeypatch.setattr(fetch_cache_mod, "get_precedent_detail", api_stub)
    monkeypatch.setattr(
        sys,
        "argv",
        ["precedents.fetch_cache", "--skip-list", "--refresh", "--recheck-no-result", "--workers", "2"],
    )

    fetch_cache_mod.main()

    assert budgets == [3]
    assert recorded == [3]
    assert sorted(calls) == [("101", True), ("102", True), ("103", True)]
    assert prec_cache.load_no_result_ids() == {"103"}
