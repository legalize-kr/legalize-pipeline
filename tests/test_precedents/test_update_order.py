"""Tests for deterministic precedent update ordering."""

import subprocess
import sys
from pathlib import Path

import pytest

import precedents.update as update_mod


def _valid_prec_xml(serial: str, case_no: str = "2024다1") -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<PrecService>
  <판례정보일련번호>{serial}</판례정보일련번호>
  <사건명>테스트</사건명>
  <사건번호>{case_no}</사건번호>
  <선고일자>20240101</선고일자>
  <법원명>대법원</법원명>
  <법원종류코드>400201</법원종류코드>
  <사건종류명>민사</사건종류명>
  <판례내용>본문</판례내용>
</PrecService>
""".encode("utf-8")


def test_collect_recent_ids_sorts_by_date_and_serial(monkeypatch):
    responses = {
        1: {
            "totalCnt": 3,
            "precedents": [
                {"판례일련번호": "30", "선고일자": "20240102"},
                {"판례일련번호": "9", "선고일자": "20240101"},
                {"판례일련번호": "20", "선고일자": "20240101"},
            ],
        },
    }

    def search_stub(*, query, page, display, sort, date_range):
        return responses[page]

    monkeypatch.setattr(update_mod, "search_precedents", search_stub)

    recent = update_mod._collect_recent_ids(days=1)

    assert [item["판례일련번호"] for item in recent] == ["20", "9", "30"]


def test_collect_id_window_ids_uses_overlap_and_probe_horizon(monkeypatch, tmp_path):
    monkeypatch.setattr(update_mod, "_max_committed_precedent_id", lambda output_dir: 100)

    candidates = update_mod._collect_id_window_ids(
        tmp_path,
        overlap=2,
        probe_horizon=3,
    )

    assert [item["판례일련번호"] for item in candidates] == [
        "98",
        "99",
        "100",
        "101",
        "102",
        "103",
    ]
    assert {item["_source"] for item in candidates} == {"id_window"}


def test_max_committed_precedent_id_reads_frontmatter_without_git(tmp_path):
    first = tmp_path / "민사" / "first.md"
    second = tmp_path / "형사" / "second.md"
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    first.write_text("---\n판례일련번호: '100'\n---\n", encoding="utf-8")
    second.write_text("---\n판례일련번호: '200'\n---\n", encoding="utf-8")

    assert update_mod._max_committed_precedent_id(tmp_path) == 200


def test_collect_id_window_ids_rejects_negative_window(tmp_path):
    with pytest.raises(ValueError):
        update_mod._collect_id_window_ids(tmp_path, overlap=-1, probe_horizon=0)


def test_merge_candidates_dedupes_and_preserves_sources():
    merged = update_mod._merge_candidates(
        [{"판례일련번호": "100", "선고일자": "20240101", "_source": "date"}],
        [
            {"판례일련번호": "99", "_source": "id_window"},
            {"판례일련번호": "100", "_source": "id_window"},
        ],
    )

    by_id = {item["판례일련번호"]: item for item in merged}
    assert set(by_id) == {"99", "100"}
    assert by_id["100"]["_source"] == "date,id_window"


def test_resolve_output_path_adds_serial_suffix_for_existing_different_serial(tmp_path):
    existing = tmp_path / "민사" / "대법원" / "대법원_2024-01-01_2024다1.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("---\n판례일련번호: '100'\n---\n", encoding="utf-8")

    resolved = update_mod._resolve_output_path(
        "민사/대법원/대법원_2024-01-01_2024다1.md",
        {"판례정보일련번호": "200"},
        tmp_path,
    )

    assert resolved == "민사/대법원/대법원_2024-01-01_2024다1_200.md"


def test_run_uses_id_window_without_persisting_probe_no_result(monkeypatch, tmp_path):
    added_no_result: list[str] = []
    committed: list[tuple[str, bool]] = []

    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(
        update_mod,
        "_collect_id_window_ids",
        lambda output_dir, *, overlap, probe_horizon: [
            {"판례일련번호": "101", "_source": "id_window"},
            {"판례일련번호": "102", "_source": "id_window"},
        ],
    )
    monkeypatch.setattr(update_mod.cache, "load_no_result_ids", lambda: set())
    monkeypatch.setattr(
        update_mod.cache,
        "add_no_result_id",
        lambda prec_id: added_no_result.append(prec_id),
    )

    def detail_stub(prec_id, *, refresh=False):
        assert refresh is False
        if prec_id == "101":
            return _valid_prec_xml("101")
        raise update_mod.NoResultError(prec_id, "missing")

    def commit_stub(path, parsed, *, cwd, skip_dedup=False, stale_paths=()):
        committed.append((path, skip_dedup))
        return "abc123"

    monkeypatch.setattr(update_mod, "get_precedent_detail", detail_stub)
    monkeypatch.setattr(update_mod, "commit_precedent", commit_stub)

    stats = update_mod.run(
        days=180,
        output_dir=tmp_path,
        id_overlap=1,
        id_probe_horizon=1,
    )

    assert stats["found"] == 2
    assert stats["date_found"] == 0
    assert stats["id_window_found"] == 2
    assert stats["committed"] == 1
    assert stats["no_result"] == 1
    assert added_no_result == []
    assert committed == [("민사/대법원/대법원_2024-01-01_2024다1.md", True)]


def test_run_records_date_search_no_result(monkeypatch, tmp_path):
    added_no_result: list[str] = []

    monkeypatch.setattr(
        update_mod,
        "_collect_recent_ids",
        lambda days: [{"판례일련번호": "101", "선고일자": "20240101", "_source": "date"}],
    )
    monkeypatch.setattr(update_mod, "_collect_id_window_ids", lambda *args, **kwargs: [])
    monkeypatch.setattr(update_mod.cache, "load_no_result_ids", lambda: set())
    monkeypatch.setattr(
        update_mod.cache,
        "add_no_result_id",
        lambda prec_id: added_no_result.append(prec_id),
    )

    def detail_stub(prec_id, *, refresh=False):
        raise update_mod.NoResultError(prec_id, "missing")

    monkeypatch.setattr(update_mod, "get_precedent_detail", detail_stub)

    stats = update_mod.run(days=180, output_dir=tmp_path)

    assert stats["no_result"] == 1
    assert added_no_result == ["101"]


def test_run_refreshes_recent_candidates_and_allows_update_commits(monkeypatch, tmp_path):
    calls: list[tuple[str, bool]] = []
    committed: list[bool] = []

    monkeypatch.setattr(
        update_mod,
        "_collect_recent_ids",
        lambda days: [{"판례일련번호": "101", "선고일자": "20240101", "_source": "date"}],
    )
    monkeypatch.setattr(update_mod, "_collect_id_window_ids", lambda *args, **kwargs: [])
    monkeypatch.setattr(update_mod.cache, "load_no_result_ids", lambda: set())

    def detail_stub(prec_id, *, refresh=False):
        calls.append((prec_id, refresh))
        return _valid_prec_xml("101")

    def commit_stub(path, parsed, *, cwd, skip_dedup=False, stale_paths=()):
        committed.append(skip_dedup)
        return "abc123"

    monkeypatch.setattr(update_mod, "get_precedent_detail", detail_stub)
    monkeypatch.setattr(update_mod, "commit_precedent", commit_stub)

    stats = update_mod.run(days=180, output_dir=tmp_path, refresh_recent=True)

    assert stats["committed"] == 1
    assert calls == [("101", True)]
    assert committed == [True]


def test_daily_inventory_recovers_an_old_low_serial_and_checks_head(tmp_path, monkeypatch):
    from precedents import fetch_cache

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in [("user.name", "Test"), ("user.email", "test@example.invalid")]:
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    (repo / "current.md").write_text("---\n판례일련번호: '630347'\n---\n")
    (repo / "README.md").write_text("Example\n---\n판례일련번호: 602115\n---\n")
    subprocess.run(["git", "-C", str(repo), "add", "current.md", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "initial"], check=True)
    directory = tmp_path / "precedent"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", directory)
    monkeypatch.setattr(fetch_cache, "PREC_CACHE_DIR", directory)
    monkeypatch.setattr(fetch_cache, "_IDS_PATH", directory / "precedent_ids.json")
    monkeypatch.setattr(fetch_cache, "search_precedents", lambda **kwargs: {
        "page": 1, "totalCnt": 3,
        "precedents": [{"판례일련번호": s} for s in ("630347", "602115", "602117")],
    })
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    update_mod.cache.add_no_result_id("602115")
    update_mod.cache.add_no_result_id("602117")
    update_mod.cache.put_detail("602115", _valid_prec_xml("602115").replace(b"20240101", b"19920121"))
    update_mod.cache.put_detail("630346", _valid_prec_xml("630346"))
    update_mod.cache.put_detail("630347", _valid_prec_xml("630347"))
    # The date and high-ID windows cannot reach this recovered decision.
    stats = update_mod.run(output_dir=repo, check_full_list=True)
    assert stats["committed"] == 1
    assert stats["missing"] == stats["errors"] == 0
    assert stats["unavailable"] == 1
    assert stats["restored"] == 1
    assert update_mod.cache.load_no_result_ids() == {"602117"}
    assert "| Confirmed in HEAD | 2 |" in summary.read_text()
    assert set(update_mod._iter_repo_serials(repo)) == {602115, 630347}
    recovered = next((repo / "민사").rglob("*.md"))
    assert "\n선고일자: 1992-01-21\n" in recovered.read_text()
    assert update_mod.run(output_dir=repo, check_full_list=True)["committed"] == 0


def test_daily_id_probe_cannot_replace_a_published_decision_from_stale_xml(tmp_path, monkeypatch):
    serial = "618473"
    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(update_mod, "_iter_repo_serials", lambda output_dir: [int(serial)])
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: [serial])
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod, "_collect_id_window_ids", lambda *a, **kw: [
        {"판례일련번호": serial, "_source": "id_window"},
    ])
    monkeypatch.setattr(update_mod, "commit_precedent", lambda *args, **kw: "unexpected")
    stale = _valid_prec_xml(serial)
    update_mod.cache.put_detail(serial, stale)
    parsed = update_mod.parse_precedent_xml(stale)
    update_mod.reset_path_registry()
    path = tmp_path / update_mod.get_precedent_path(parsed)
    path.parent.mkdir(parents=True)
    path.write_text(update_mod.precedent_to_markdown(parsed).replace("본문", "정정된 본문"))
    before = path.read_bytes()
    stats = update_mod.run(output_dir=tmp_path, check_full_list=True, refresh_recent=True)
    assert stats["covered"] == 1
    assert stats["committed"] == stats["missing"] == stats["errors"] == 0
    assert path.read_bytes() == before


def test_daily_rechecks_a_rotating_slice_of_older_no_matches(tmp_path, monkeypatch):
    ids = [str(i) for i in range(1000, 1031)]
    calls = []
    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(update_mod.cache, "load_no_result_ids", lambda: set(ids))
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: ids)
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod, "record_requests", lambda *args, **kwargs: None)
    monkeypatch.setattr(update_mod, "commit_precedent", lambda *args, **kwargs: "published")

    def detail(serial, *, refresh):
        assert refresh
        calls.append(serial)
        return _valid_prec_xml(serial)

    monkeypatch.setattr(update_mod, "get_precedent_detail", detail)
    stats = update_mod.run(output_dir=tmp_path, check_full_list=True, refresh_recent=True)
    assert len(calls) == stats["committed"] == stats["retried"] == stats["covered"] == 1
    assert stats["unavailable"] == 30
    assert stats["errors"] == stats["missing"] == 0


def test_daily_recovers_legacy_no_match_xml_during_rotation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from precedents import api_client

    bucket = update_mod.datetime.now(update_mod._KST).toordinal() % 31
    serial = str(3100 + bucket)
    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    update_mod.cache.add_no_result_id(serial)
    update_mod.cache.put_detail(serial, "<Law>일치하는 판례가 없습니다.</Law>".encode())
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: [serial])
    monkeypatch.setattr(update_mod, "record_requests", lambda *args, **kwargs: None)
    monkeypatch.setattr(update_mod, "commit_precedent", lambda *args, **kwargs: "published")
    monkeypatch.setattr(api_client, "_request", lambda url, params: SimpleNamespace(content=_valid_prec_xml(params["ID"])))
    stats = update_mod.run(output_dir=tmp_path, check_full_list=True, refresh_recent=True)
    assert stats["retried"] == stats["committed"] == stats["covered"] == 1
    assert stats["unavailable"] == stats["missing"] == stats["errors"] == 0
    assert update_mod.cache.get_detail(serial) == _valid_prec_xml(serial)


@pytest.mark.parametrize("response", ["restored", "no_match", "wrong_id"])
def test_recheck_published_negative_cache_without_republishing_history(tmp_path, monkeypatch, response):
    from types import SimpleNamespace

    from precedents import api_client

    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: ["101", "102"])
    monkeypatch.setattr(update_mod, "scheduled_rechecks", lambda ids: set())
    monkeypatch.setattr(update_mod, "record_requests", lambda *a, **kw: None)
    monkeypatch.setattr(update_mod, "commit_precedent", lambda *a, **kw: pytest.fail("unexpected publish"))
    published = tmp_path / "published.md"
    published.write_text("---\n판례일련번호: '101'\n---\n정정된 본문")
    before = published.read_bytes()
    for serial in ("101", "102"):
        update_mod.cache.add_no_result_id(serial)
    stale = _valid_prec_xml("101").replace("본문".encode(), b"stale")
    update_mod.cache.put_detail("101", stale)
    calls = []

    def request(url, params):
        calls.append(params["ID"])
        raw = {"restored": _valid_prec_xml("101"), "wrong_id": _valid_prec_xml("103"),
               "no_match": "<Law>일치하는 판례가 없습니다.</Law>".encode()}[response]
        return SimpleNamespace(content=raw)

    monkeypatch.setattr(api_client, "_request", request)
    stats = update_mod.run(output_dir=tmp_path, check_full_list=True, refresh_recent=True)
    assert calls == ["101"]
    assert stats["covered"] == stats["retried"] == 1
    assert stats["committed"] == stats["missing"] == 0
    assert stats["errors"] == int(response == "wrong_id")
    assert stats["restored"] == int(response == "restored")
    assert published.read_bytes() == before
    if response == "restored":
        assert update_mod.cache.get_detail("101") == _valid_prec_xml("101")
        assert update_mod.cache.load_no_result_ids() == {"102"}
        update_mod.run(output_dir=tmp_path, check_full_list=True, refresh_recent=True)
        assert calls == ["101"]
    else:
        assert update_mod.cache.get_detail("101") == stale
        assert update_mod.cache.load_no_result_ids() == {"101", "102"}


def test_manual_retry_bypasses_old_no_matches_without_widening_the_window(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from precedents import api_client

    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: ["101", "102", "103"])
    monkeypatch.setattr(update_mod, "scheduled_rechecks", lambda ids: set())
    monkeypatch.setattr(update_mod, "commit_precedent", lambda *args, **kwargs: "published")
    calls = []
    budgets = []
    monkeypatch.setattr(update_mod, "ensure_headroom", lambda **kw: budgets.append(kw["expected_requests"]))
    monkeypatch.setattr(update_mod, "record_requests", lambda *a, **kw: None)

    def request(url, params):
        calls.append(params["ID"])
        return SimpleNamespace(content=_valid_prec_xml(params["ID"], case_no="2024다" + params["ID"]))

    monkeypatch.setattr(api_client, "_request", request)
    for serial in ("101", "102", "103"):
        update_mod.cache.add_no_result_id(serial)
    update_mod.cache.put_detail("102", "<Law>일치하는 판례가 없습니다.</Law>".encode())
    monkeypatch.setattr(sys, "argv", [
        "precedents.update", "--output-dir", str(tmp_path), "--check-full-list",
        "--refresh-recent", "--retry-ids", "102, 101,102",
    ])
    update_mod.main()
    update_mod.main()
    assert sorted(calls) == ["101", "102"]
    assert budgets == [2, 0]
    assert update_mod.cache.load_no_result_ids() == {"103"}
    assert set(update_mod._iter_repo_serials(tmp_path)) == {101, 102}


def test_explicit_retry_cannot_succeed_on_another_no_match(tmp_path, monkeypatch):
    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: ["101"])
    monkeypatch.setattr(update_mod, "record_requests", lambda *a, **kw: None)
    update_mod.cache.add_no_result_id("101")

    def unavailable(serial, *, refresh):
        assert refresh
        raise update_mod.NoResultError(serial, "no match")

    monkeypatch.setattr(update_mod, "get_precedent_detail", unavailable)
    monkeypatch.setattr(sys, "argv", [
        "precedents.update", "--output-dir", str(tmp_path), "--check-full-list", "--retry-ids", "101",
    ])
    with pytest.raises(SystemExit, match="missing=1"):
        update_mod.main()
    assert update_mod.cache.load_no_result_ids() == {"101"}


def test_explicit_retry_rejects_unlisted_ids_before_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: ["101"])
    with pytest.raises(ValueError, match="full precedent inventory"):
        update_mod.run(output_dir=tmp_path, requested_ids={"101"})
    with pytest.raises(ValueError, match="absent from the listing.*102"):
        update_mod.run(output_dir=tmp_path, check_full_list=True, requested_ids={"101", "102"})
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("ids", ["101,,102", "101,abc", "101;echo"])
def test_explicit_retry_rejects_invalid_input(monkeypatch, ids):
    monkeypatch.setattr(sys, "argv", ["precedents.update", "--check-full-list", "--retry-ids", ids])
    with pytest.raises(SystemExit) as error:
        update_mod.main()
    assert error.value.code == 2


@pytest.mark.parametrize("response", ["uncommitted", "wrong_serial"])
def test_daily_cli_rejects_a_listed_decision_missing_from_head(tmp_path, monkeypatch, response):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "initial"], check=True)
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: ["101"])
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    update_mod.cache.put_detail("101", _valid_prec_xml("102" if response == "wrong_serial" else "101"))
    monkeypatch.setattr(update_mod, "commit_precedent", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["precedents.update", "--output-dir", str(tmp_path), "--check-full-list"])
    with pytest.raises(SystemExit, match="missing=1"):
        update_mod.main()
    assert bool(list(tmp_path.rglob("*.md"))) == (response == "uncommitted")


@pytest.mark.parametrize("date_line", ["선고일자: 2024-01-01", "선고일자: '2024-01-01'"])
def test_refresh_skips_date_quoting_only_changes(tmp_path, monkeypatch, date_line):
    raw = _valid_prec_xml("101")
    parsed = update_mod.parse_precedent_xml(raw)
    update_mod.reset_path_registry()
    path = tmp_path / update_mod.get_precedent_path(parsed)
    path.parent.mkdir(parents=True)
    previous = update_mod.precedent_to_markdown(parsed)
    previous = "\n".join(date_line if line.startswith("선고일자: ") else line for line in previous.split("\n"))
    path.write_text(previous)
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [{"판례일련번호": "101"}])
    monkeypatch.setattr(update_mod.cache, "load_no_result_ids", lambda: set())
    monkeypatch.setattr(update_mod, "get_precedent_detail", lambda *args, **kwargs: raw)
    monkeypatch.setattr(update_mod, "commit_precedent", lambda *args, **kwargs: pytest.fail("format-only commit"))
    assert update_mod.run(output_dir=tmp_path, refresh_recent=True)["committed"] == 0
    assert path.read_text() == previous


def test_import_dedup_uses_exact_serial_on_current_branch(tmp_path):
    from precedents.git_engine import commit_precedent

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("commit", "--allow-empty", "-m", "published", "-m", "판례일련번호: 1230")
    git("switch", "-c", "archive")
    git("commit", "--allow-empty", "-m", "archived", "-m", "판례일련번호: 123")
    git("switch", "main")
    (tmp_path / "case.md").write_text("decision")
    parsed = {"판례정보일련번호": "123", "선고일자": "20240101"}
    assert commit_precedent("case.md", parsed, cwd=tmp_path)
    assert commit_precedent("case.md", parsed, cwd=tmp_path) is None


def test_default_lookback_days_is_730(monkeypatch):
    import inspect

    assert inspect.signature(update_mod.run).parameters["days"].default == 730
    captured = {}

    def run_stub(**kwargs):
        captured.update(kwargs)
        return {
            "found": 0,
            "date_found": 0,
            "id_window_found": 0,
            "committed": 0,
            "no_result": 0,
            "errors": 0,
        }

    monkeypatch.setattr(update_mod, "run", run_stub)
    monkeypatch.setattr(sys, "argv", ["precedents.update"])
    update_mod.main()
    assert captured["days"] == 730


def test_collect_recent_ids_paginates_with_display_500(monkeypatch):
    seen_calls = []
    pages = {
        1: {
            "totalCnt": 3,
            "precedents": [
                {"판례일련번호": "30", "선고일자": "20240102"},
                {"판례일련번호": "20", "선고일자": "20240101"},
            ],
        },
        2: {
            "totalCnt": 3,
            "precedents": [
                {"판례일련번호": "9", "선고일자": "20240101"},
            ],
        },
    }

    def search_stub(*, query, page, display, sort, date_range):
        seen_calls.append((page, display))
        return pages[page]

    monkeypatch.setattr(update_mod, "search_precedents", search_stub)
    recent = update_mod._collect_recent_ids(days=730)
    assert seen_calls == [(1, 500), (2, 500)]
    assert [item["판례일련번호"] for item in recent] == ["20", "9", "30"]

    with pytest.raises(ValueError, match="non-negative"):
        update_mod._collect_recent_ids(days=-1)


def test_refresh_all_and_recheck_no_result_require_full_list(tmp_path):
    with pytest.raises(ValueError, match="Full refresh requires"):
        update_mod.run(output_dir=tmp_path, refresh_all=True)
    with pytest.raises(ValueError, match="Rechecking all unavailable IDs requires"):
        update_mod.run(output_dir=tmp_path, recheck_no_result=True)


def test_refresh_all_refreshes_published_without_polling_legacy_no_match(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from precedents import api_client

    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: ["101", "102"])
    monkeypatch.setattr(update_mod, "scheduled_rechecks", lambda ids: set())
    budgets = []
    monkeypatch.setattr(update_mod, "ensure_headroom", lambda **kw: budgets.append(kw["expected_requests"]))
    monkeypatch.setattr(update_mod, "record_requests", lambda *a, **kw: None)

    old_xml = _valid_prec_xml("101")
    new_xml = old_xml.replace("본문".encode(), "정정본문".encode())
    update_mod.cache.put_detail("101", old_xml)
    parsed = update_mod.parse_precedent_xml(old_xml)
    update_mod.reset_path_registry()
    published = tmp_path / update_mod.get_precedent_path(parsed)
    published.parent.mkdir(parents=True)
    published.write_text(update_mod.precedent_to_markdown(parsed), encoding="utf-8")

    update_mod.cache.add_no_result_id("102")
    update_mod.cache.put_detail("102", "<Law>일치하는 판례가 없습니다.</Law>".encode())

    api_calls = []
    committed = []

    def request_stub(url, params):
        api_calls.append(params["ID"])
        return SimpleNamespace(content=new_xml)

    def commit_stub(path, parsed_doc, *, cwd, skip_dedup=False, stale_paths=()):
        committed.append(parsed_doc["판례정보일련번호"])
        return "newsha"

    monkeypatch.setattr(api_client, "_request", request_stub)
    monkeypatch.setattr(update_mod, "commit_precedent", commit_stub)

    stats = update_mod.run(
        output_dir=tmp_path,
        check_full_list=True,
        refresh_recent=True,
        refresh_all=True,
        recheck_no_result=False,
        workers=2,
    )

    assert budgets == [1]
    assert api_calls == ["101"]
    assert committed == ["101"]
    assert stats["committed"] == 1
    assert stats["covered"] == 1
    assert stats["unavailable"] == 1
    assert stats["missing"] == 0
    assert "정정본문" in published.read_text(encoding="utf-8")


def test_recheck_no_result_checks_all_unavailable_and_clears_recovered(tmp_path, monkeypatch):
    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: ["101", "102", "103"])
    monkeypatch.setattr(update_mod, "scheduled_rechecks", lambda ids: set())
    monkeypatch.setattr(update_mod, "record_requests", lambda *a, **kw: None)
    monkeypatch.setattr(update_mod, "commit_precedent", lambda *a, **kw: "sha")

    for serial in ("101", "102", "103"):
        update_mod.cache.add_no_result_id(serial)

    calls = []

    def detail_stub(prec_id, *, refresh=False):
        calls.append((prec_id, refresh))
        if prec_id == "101":
            return _valid_prec_xml("101")
        raise update_mod.NoResultError(prec_id, "missing")

    monkeypatch.setattr(update_mod, "get_precedent_detail", detail_stub)

    stats = update_mod.run(
        output_dir=tmp_path,
        check_full_list=True,
        recheck_no_result=True,
        workers=3,
    )

    assert sorted(calls) == [("101", True), ("102", True), ("103", True)]
    assert stats["committed"] == 1
    assert stats["restored"] == 1
    assert stats["unavailable"] == 2
    assert stats["missing"] == 0
    assert update_mod.cache.load_no_result_ids() == {"102", "103"}


def test_concurrent_fetch_preserves_deterministic_commit_order(tmp_path, monkeypatch):
    import time

    candidates = [
        {"판례일련번호": "30", "선고일자": "20240102", "_source": "date"},
        {"판례일련번호": "20", "선고일자": "20240101", "_source": "date"},
        {"판례일련번호": "10", "선고일자": "20240102", "_source": "date"},
        {"판례일련번호": "9", "선고일자": "20240101", "_source": "date"},
    ]
    delays = {"9": 0.08, "20": 0.05, "10": 0.02, "30": 0.0}

    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: sorted(candidates, key=update_mod._precedent_sort_key))
    monkeypatch.setattr(update_mod, "_collect_id_window_ids", lambda *a, **kw: [])
    monkeypatch.setattr(update_mod.cache, "load_no_result_ids", lambda: set())

    def detail_stub(prec_id, *, refresh=False):
        time.sleep(delays[prec_id])
        date = "20240101" if prec_id in ("9", "20") else "20240102"
        return _valid_prec_xml(prec_id, case_no=f"2024다{prec_id}").replace(b"20240101", date.encode())

    committed_order = []

    def commit_stub(path, parsed, *, cwd, skip_dedup=False, stale_paths=()):
        committed_order.append(parsed["판례정보일련번호"])
        return "sha"

    monkeypatch.setattr(update_mod, "get_precedent_detail", detail_stub)
    monkeypatch.setattr(update_mod, "commit_precedent", commit_stub)

    stats = update_mod.run(output_dir=tmp_path, workers=4)
    assert stats["committed"] == 4
    assert committed_order == ["20", "9", "10", "30"]


def test_resolve_output_path_reuses_existing_suffixed_file_and_avoids_reverse_order_dupes(tmp_path, monkeypatch):
    base_rel = "민사/대법원/대법원_2024-01-01_2024다1.md"
    suffixed_rel = "민사/대법원/대법원_2024-01-01_2024다1_1000.md"
    suffixed_abs = tmp_path / suffixed_rel
    suffixed_abs.parent.mkdir(parents=True)
    suffixed_abs.write_text("---\n판례일련번호: '1000'\n---\n", encoding="utf-8")

    # Case A: unsuffixed absent, suffixed exists for same serial -> reuse suffixed.
    assert (
        update_mod._resolve_output_path(
            base_rel,
            {"판례정보일련번호": "1000"},
            tmp_path,
        )
        == suffixed_rel
    )

    # Case B: refresh colliding pair (1000 in X.md, 2000 in X_2000.md) in reverse order.
    repo = tmp_path / "repo"
    xml_1000 = _valid_prec_xml("1000", case_no="2024다1")
    xml_2000 = _valid_prec_xml("2000", case_no="2024다1")
    p_1000 = update_mod.parse_precedent_xml(xml_1000)
    p_2000 = update_mod.parse_precedent_xml(xml_2000)
    base_path = repo / base_rel
    pair_suffixed_path = repo / "민사/대법원/대법원_2024-01-01_2024다1_2000.md"
    base_path.parent.mkdir(parents=True)
    base_path.write_text(update_mod.precedent_to_markdown(p_1000), encoding="utf-8")
    pair_suffixed_path.write_text(update_mod.precedent_to_markdown(p_2000), encoding="utf-8")

    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(
        update_mod,
        "_collect_recent_ids",
        lambda days: [
            {"판례일련번호": "2000", "선고일자": "20240101", "_source": "date"},
            {"판례일련번호": "1000", "선고일자": "20240102", "_source": "date"},
        ],
    )
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: ["1000", "2000"])
    monkeypatch.setattr(update_mod, "record_requests", lambda *a, **kw: None)
    monkeypatch.setattr(
        update_mod,
        "get_precedent_detail",
        lambda prec_id, *, refresh=False: (
            xml_1000.replace("본문".encode(), "수정1000".encode())
            if prec_id == "1000"
            else xml_2000.replace("본문".encode(), "수정2000".encode())
        ),
    )
    committed_paths = []
    monkeypatch.setattr(
        update_mod,
        "commit_precedent",
        lambda path, parsed, *, cwd, skip_dedup=False, stale_paths=(): committed_paths.append(path) or "sha",
    )

    stats = update_mod.run(
        output_dir=repo,
        check_full_list=True,
        refresh_recent=True,
        refresh_all=True,
        workers=2,
    )
    assert stats["committed"] == 2
    assert sorted(committed_paths) == [
        base_rel,
        "민사/대법원/대법원_2024-01-01_2024다1_2000.md",
    ]
    all_md = sorted(str(p.relative_to(repo)) for p in repo.rglob("*.md"))
    assert all_md == [
        base_rel,
        "민사/대법원/대법원_2024-01-01_2024다1_2000.md",
    ]
    assert "수정1000" in base_path.read_text(encoding="utf-8")
    assert "수정2000" in pair_suffixed_path.read_text(encoding="utf-8")
