"""Tests for ordinances/fetch_cache.py."""

import sys

import pytest
import requests

from ordinances import fetch_cache
from core.counter import Counter


def test_fetch_all_current_pages_until_total(monkeypatch):
    calls = []

    def fake_search_ordinances(page, display, org, sborg, date_range, nw, check_quota):
        calls.append((page, display, org, sborg, date_range, nw))
        return {"totalCnt": 101, "ordinances": [{"자치법규ID": str(page), "자치법규종류": "조례"}]}

    monkeypatch.setattr(fetch_cache, "search_ordinances", fake_search_ordinances)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: None)

    entries = fetch_cache.fetch_all_current(["조례"], org="6110000", display=100)
    assert entries == [{"자치법규ID": "1", "자치법규종류": "조례"}, {"자치법규ID": "2", "자치법규종류": "조례"}]
    assert calls == [(1, 100, "6110000", "", "", "1"), (2, 100, "6110000", "", "", "1")]


def test_fetch_all_current_can_request_history(monkeypatch):
    calls = []

    def fake_search_ordinances(page, display, org, sborg, date_range, nw, check_quota):
        calls.append(nw)
        return {"totalCnt": 1, "ordinances": [{"자치법규ID": "1", "자치법규종류": "조례"}]}

    monkeypatch.setattr(fetch_cache, "search_ordinances", fake_search_ordinances)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: None)

    assert fetch_cache.fetch_all_current(["조례"], history=True) == [{"자치법규ID": "1", "자치법규종류": "조례"}]
    assert calls == ["2"]


def test_fetch_all_current_can_parallelize_full_history_pages(monkeypatch):
    calls = []

    def fake_search_ordinances(page, display, org, sborg, date_range, nw, check_quota):
        calls.append(page)
        return {"totalCnt": 1001, "ordinances": [{"자치법규ID": str(page), "자치법규종류": "조례"}]}

    monkeypatch.setattr(fetch_cache, "search_ordinances", fake_search_ordinances)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: None)

    entries = fetch_cache.fetch_all_current(["조례"], display=500, history=True, list_workers=2)

    assert [entry["자치법규ID"] for entry in entries] == ["1", "2", "3"]
    assert sorted(calls) == [1, 2, 3]


def test_fetch_all_current_ignores_stale_page_checkpoint(monkeypatch):
    calls = []

    def fake_search_ordinances(page, display, org, sborg, date_range, nw, check_quota):
        calls.append(page)
        return {"totalCnt": 1, "ordinances": [{"자치법규ID": "fresh", "자치법규종류": "조례"}]}

    monkeypatch.setattr(fetch_cache.checkpoint, "is_page_processed", lambda ordinance_type, page, org, sborg: True)
    monkeypatch.setattr(fetch_cache, "search_ordinances", fake_search_ordinances)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: None)

    assert fetch_cache.fetch_all_current(["조례"]) == [{"자치법규ID": "fresh", "자치법규종류": "조례"}]
    assert calls == [1]


def test_fetch_all_current_filters_date_range(monkeypatch):
    def fake_search_ordinances(page, display, org, sborg, date_range, nw, check_quota):
        return {
            "totalCnt": 1,
            "ordinances": [
                {"자치법규ID": "old", "자치법규종류": "조례", "공포일자": "20260430"},
                {"자치법규ID": "new", "자치법규종류": "조례", "공포일자": "2026-05-01"},
            ],
        }

    monkeypatch.setattr(fetch_cache, "search_ordinances", fake_search_ordinances)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: None)

    assert fetch_cache.fetch_all_current(["조례"], date_range="20260501~20260511") == [
        {"자치법규ID": "new", "자치법규종류": "조례", "공포일자": "2026-05-01"}
    ]


@pytest.mark.parametrize("invalid", [
    {"자치법규ID": ""}, {"자치법규일련번호": ""}, {"공포일자": ""}, {"자치법규종류": "unknown"},
])
def test_complete_inventory_checks_rows_before_filtering(monkeypatch, invalid):
    monkeypatch.setattr("core.inventory.time.sleep", lambda _: None)
    row = {"자치법규ID": "12", "자치법규일련번호": "345", "공포일자": "20260101",
           "자치법규종류": "조례", "제개정구분명": "일부개정"}
    monkeypatch.setattr(fetch_cache, "record_requests", lambda *args, **kwargs: None)
    monkeypatch.setattr(fetch_cache, "search_ordinances", lambda **kwargs: {
        "page": 1, "totalCnt": 1, "ordinances": [row | invalid],
    })
    with pytest.raises(RuntimeError, match="Invalid ordinance inventory row"):
        fetch_cache.fetch_all_current(history=True, require_complete=True)


def test_fetch_history_for_entries_filters_same_identity(monkeypatch):
    calls = []

    def fake_search_ordinances(query, page, display, nw):
        calls.append((query, page, nw))
        return {
            "totalCnt": 2,
            "ordinances": [
                {
                    "자치법규ID": "same",
                    "자치법규일련번호": "old",
                    "자치법규명": "이전 조례",
                    "자치법규종류": "조례",
                },
                {
                    "자치법규ID": "other",
                    "자치법규일련번호": "other",
                    "자치법규명": "다른 조례",
                    "자치법규종류": "조례",
                },
            ],
        }

    monkeypatch.setattr(fetch_cache, "search_ordinances", fake_search_ordinances)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: None)

    history = fetch_cache.fetch_history_for_entries(
        [{"자치법규ID": "same", "자치법규명": "현재 조례", "자치법규종류": "조례"}],
        ["조례"],
    )

    assert [entry["자치법규일련번호"] for entry in history] == ["old"]
    assert calls == [("현재 조례", 1, "2")]


def test_fetch_history_for_entries_removes_smart_quotes_from_search_query(monkeypatch):
    calls = []

    def fake_search_ordinances(query, page, display, nw):
        calls.append(query)
        return {
            "totalCnt": 1,
            "ordinances": [
                {
                    "자치법규ID": "same",
                    "자치법규일련번호": "old",
                    "자치법규명": "이전 조례",
                    "자치법규종류": "조례",
                }
            ],
        }

    monkeypatch.setattr(fetch_cache, "search_ordinances", fake_search_ordinances)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: None)

    history = fetch_cache.fetch_history_for_entries(
        [{"자치법규ID": "same", "자치법규명": "일본군‘위안부’ 지원 조례", "자치법규종류": "조례"}],
        ["조례"],
    )

    assert [entry["자치법규일련번호"] for entry in history] == ["old"]
    assert calls == ["일본군위안부 지원 조례"]


def test_fetch_details_deduplicates_and_limits(monkeypatch):
    fetched = []
    recorded = []

    monkeypatch.setattr(fetch_cache.cache, "get_detail", lambda cache_key, **kwargs: None)
    def fake_get_detail(ordinance_id, mst="", on_request_attempt=None):
        on_request_attempt()
        fetched.append((ordinance_id, mst))

    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", fake_get_detail)
    monkeypatch.setattr(fetch_cache.checkpoint, "mark_detail_processed", lambda ordinance_id: None)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: recorded.append((count, corpus)))

    counter = fetch_cache.fetch_details(
        [
            {"자치법규ID": "1", "자치법규일련번호": "mst-1"},
            {"자치법규ID": "1", "자치법규일련번호": "mst-1"},
            {"자치법규ID": "2", "자치법규일련번호": "mst-2"},
        ],
        workers=1,
        limit=1,
    )
    assert fetched == [("1", "mst-1")]
    assert counter.snapshot() == (0, 1, 0)
    assert recorded == [(1, "ordinances")]


def test_fetch_details_records_detail_failures(monkeypatch):
    failures = []

    def raise_detail(ordinance_id, mst="", on_request_attempt=None):
        on_request_attempt()
        raise RuntimeError(f"boom {ordinance_id}")

    monkeypatch.setattr(fetch_cache.cache, "get_detail", lambda cache_key, **kwargs: None)
    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", raise_detail)
    monkeypatch.setattr(fetch_cache, "append_failure", lambda row: failures.append(row))

    counter = fetch_cache.fetch_details([{"자치법규ID": "bad"}], workers=1)

    assert counter.snapshot() == (0, 0, 1)
    assert failures == [{"자치법규ID": "bad", "자치법규일련번호": "", "reason": "detail_fetch_failed"}]


def test_fetch_details_records_history_404_as_no_result(monkeypatch):
    recorded = []
    no_results = []

    def raise_404(ordinance_id, mst="", on_request_attempt=None):
        on_request_attempt()
        response = requests.Response()
        response.status_code = 404
        raise requests.HTTPError("not found", response=response)

    monkeypatch.setattr(fetch_cache.cache, "get_detail", lambda cache_key, **kwargs: None)
    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", raise_404)
    monkeypatch.setattr(fetch_cache.cache, "add_no_result_serial", no_results.append)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: recorded.append((count, corpus)))

    counter = fetch_cache.fetch_details(
        [{"자치법규ID": "1", "자치법규일련번호": "missing-mst"}],
        workers=1,
    )

    assert counter.snapshot_all() == {"cached": 0, "fetched": 0, "errors": 0, "no_result": 1}
    assert no_results == ["missing-mst"]
    assert recorded == [(1, "ordinances")]


@pytest.fixture
def unexpired_http_failure(monkeypatch):
    monkeypatch.setattr(fetch_cache.detail_failure_allowlist, "load_allowlist", lambda: {
        "899529": {
            "serial": "899529",
            "reason": "upstream_http_500",
            "expected_error": "500 Server Error",
            "expires_on": "2099-01-01",
        },
    })


def test_fetch_details_accepts_allowlisted_http_error(monkeypatch, unexpired_http_failure):
    failures = []

    def raise_500(ordinance_id, mst="", on_request_attempt=None):
        on_request_attempt()
        response = requests.Response()
        response.status_code = 500
        raise requests.HTTPError("500 Server Error: Internal Server Error", response=response)

    monkeypatch.setattr(fetch_cache.cache, "get_detail", lambda cache_key, **kwargs: None)
    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", raise_500)
    monkeypatch.setattr(fetch_cache, "append_failure", lambda row: failures.append(row))
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: None)

    counter = fetch_cache.fetch_details(
        [{"자치법규ID": "2050384", "자치법규일련번호": "899529"}],
        workers=1,
    )

    assert counter.snapshot_all() == {
        "cached": 0,
        "fetched": 0,
        "errors": 0,
        "known_failures": 1,
    }
    assert failures == []


def test_cached_refresh_does_not_accept_allowlisted_fetch_failure(monkeypatch, unexpired_http_failure):
    failures = []

    def raise_500(ordinance_id, mst="", refresh=False, on_request_attempt=None):
        assert refresh is True
        on_request_attempt()
        response = requests.Response()
        response.status_code = 500
        raise requests.HTTPError("500 Server Error: Internal Server Error", response=response)

    monkeypatch.setattr(fetch_cache.cache, "get_detail", lambda cache_key, **kwargs: b"previous snapshot")
    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", raise_500)
    monkeypatch.setattr(fetch_cache, "append_failure", lambda row: failures.append(row))
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: None)

    counter = fetch_cache.fetch_details(
        [{"자치법규ID": "2050384", "자치법규일련번호": "899529"}],
        workers=1,
        refresh_cached=True,
    )

    assert counter.snapshot_all() == {"cached": 0, "fetched": 0, "errors": 1}
    assert len(failures) == 1


def test_fetch_details_records_history_no_result_xml(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_cache.cache, "CACHE_DIR", tmp_path)
    no_results = []

    def raise_no_result(ordinance_id, mst="", on_request_attempt=None):
        on_request_attempt()
        raise fetch_cache.NoResultError("no ordinance detail")

    monkeypatch.setattr(fetch_cache.cache, "get_detail", lambda cache_key, **kwargs: None)
    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", raise_no_result)
    monkeypatch.setattr(fetch_cache.cache, "add_no_result_serial", no_results.append)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, corpus: None)

    counter = fetch_cache.fetch_details(
        [{"자치법규ID": "2201906", "자치법규일련번호": "1536019"}],
        workers=1,
    )

    assert counter.snapshot_all() == {"cached": 0, "fetched": 0, "errors": 0, "no_result": 1}
    assert no_results == ["1536019"]


def test_missing_detail_entries_checks_serial_history_cache(monkeypatch):
    calls = []

    def fake_get(cache_key, **kwargs):
        calls.append((cache_key, kwargs))
        raw = "<LawService><자치법규ID>1</자치법규ID><자치법규일련번호>cached</자치법규일련번호></LawService>"
        return raw.encode() if cache_key == "cached" else None

    monkeypatch.setattr(fetch_cache.cache, "get_detail", fake_get)
    monkeypatch.setattr(fetch_cache.cache, "load_no_result_serials", lambda: set())
    entries = [
        {"자치법규ID": "1", "자치법규일련번호": "cached"},
        {"자치법규ID": "2", "자치법규일련번호": "missing"},
    ]

    assert fetch_cache.missing_detail_entries(entries) == [entries[1]]
    assert calls == [
        ("cached", {"historical": True}),
        ("missing", {"historical": True}),
    ]


def test_missing_detail_entries_skips_negative_cache(monkeypatch):
    entries = [
        {"자치법규ID": "1", "자치법규일련번호": "gone"},
        {"자치법규ID": "2", "자치법규일련번호": "missing"},
    ]
    monkeypatch.setattr(fetch_cache.cache, "load_no_result_serials", lambda: {"gone"})
    monkeypatch.setattr(fetch_cache.cache, "get_detail", lambda cache_key, **kwargs: None)

    assert fetch_cache.missing_detail_entries(entries) == [entries[1]]

    assert fetch_cache.missing_detail_entries(entries, retry_no_results=True) == entries


def test_scheduled_rechecks_share_the_batch_with_fresh_work(monkeypatch):
    entries = [{"자치법규ID": s, "자치법규일련번호": s} for s in ("1", "2", "3", "4")]
    monkeypatch.setattr(fetch_cache.cache, "load_no_result_serials", lambda: {"3", "4"})
    monkeypatch.setattr(fetch_cache, "scheduled_rechecks", lambda serials: {"3"})
    monkeypatch.setattr(fetch_cache.cache, "get_detail", lambda *a, **kw: None)

    queue = fetch_cache.missing_detail_entries(entries, rotate_no_results=True)
    assert queue == [entries[0], entries[2], entries[1]]


def test_main_exits_when_detail_fetch_has_errors(monkeypatch):
    counter = Counter()
    counter.inc("errors")

    monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--skip-quota-check"])
    monkeypatch.setattr(
        fetch_cache,
        "fetch_all_current",
        lambda types, **kwargs: [],
    )
    monkeypatch.setattr(fetch_cache, "fetch_details", lambda entries, workers, limit, check_quota, **kwargs: counter)

    with pytest.raises(SystemExit, match="ordinance detail fetch failed: errors=1"):
        fetch_cache.main()


def test_main_recovers_failed_details_after_batch(monkeypatch):
    entry = {"자치법규ID": "1", "자치법규일련번호": "mst-1"}
    failed = Counter()
    failed.inc("errors")
    recovered = Counter()
    recovered.inc("fetched")
    fetch_calls = []

    monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--skip-quota-check"])
    monkeypatch.setattr(
        fetch_cache,
        "fetch_all_current",
        lambda types, **kwargs: [entry],
    )
    monkeypatch.setattr(fetch_cache, "missing_detail_entries", lambda entries, **kwargs: list(entries))

    def fake_fetch_details(entries, workers, limit, check_quota, **kwargs):
        assert not check_quota
        fetch_calls.append(list(entries))
        if len(fetch_calls) == 1:
            kwargs["failed_entries"].extend(entries)
        return failed if len(fetch_calls) == 1 else recovered

    monkeypatch.setattr(fetch_cache, "fetch_details", fake_fetch_details)

    fetch_cache.main()

    assert fetch_calls == [[entry], [entry]]


def test_main_exits_when_recovery_pass_still_has_errors(monkeypatch):
    entry = {"자치법규ID": "1", "자치법규일련번호": "mst-1"}
    failed = Counter()
    failed.inc("errors")
    fetch_calls = []

    monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--skip-quota-check"])
    monkeypatch.setattr(
        fetch_cache,
        "fetch_all_current",
        lambda types, **kwargs: [entry],
    )
    monkeypatch.setattr(fetch_cache, "missing_detail_entries", lambda entries, **kwargs: list(entries))

    def fake_fetch_details(entries, workers, limit, check_quota, **kwargs):
        assert not check_quota
        fetch_calls.append(list(entries))
        if len(fetch_calls) == 1:
            kwargs["failed_entries"].extend(entries)
        return failed

    monkeypatch.setattr(fetch_cache, "fetch_details", fake_fetch_details)

    with pytest.raises(SystemExit, match="ordinance detail fetch failed: errors=1"):
        fetch_cache.main()

    assert fetch_calls == [[entry], [entry]]


def test_current_refresh_budgets_pages_and_only_missing_details(monkeypatch):
    budgets = []
    entry = {"자치법규ID": "1", "자치법규일련번호": "1", "자치법규종류": "조례",
             "공포일자": "20141114", "제개정구분명": "일부개정"}
    monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--display", "1"])
    monkeypatch.setattr(fetch_cache, "ensure_headroom", lambda expected_requests, corpus: budgets.append(expected_requests))
    monkeypatch.setattr(fetch_cache, "record_requests", lambda *args, **kwargs: None)
    monkeypatch.setattr(fetch_cache, "search_ordinances", lambda **kwargs: {
        "totalCnt": 2, "ordinances": [entry | {"참조데이터구분": str(kwargs["page"])}],
    })
    raw = "<LawService>" + "".join(f"<{k}>{v}</{k}>" for k, v in entry.items()) + "</LawService>"
    monkeypatch.setattr(fetch_cache.cache, "get_detail", lambda *args, **kwargs: raw.encode())
    monkeypatch.setattr(fetch_cache.cache, "load_no_result_serials", lambda: set())
    monkeypatch.setattr(fetch_cache, "fetch_details", lambda entries, **kwargs: Counter())
    fetch_cache.main()
    assert budgets == [1, 1, 0]


def test_listing_quota_failure_stops_before_remaining_pages(monkeypatch):
    calls = []
    monkeypatch.setattr(fetch_cache, "record_requests", lambda *args, **kwargs: None)
    def search(**kwargs):
        calls.append(kwargs["page"])
        return {"totalCnt": 101, "ordinances": []}
    def no_budget(**kwargs):
        raise RuntimeError("quota guardrail")
    monkeypatch.setattr(fetch_cache, "search_ordinances", search)
    monkeypatch.setattr(fetch_cache, "ensure_headroom", no_budget)
    with pytest.raises(RuntimeError, match="quota guardrail"):
        fetch_cache.fetch_all_current(check_quota=True, list_workers=2)
    assert calls == [1]
