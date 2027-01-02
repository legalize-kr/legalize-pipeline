"""Tests for ordinances/update.py."""

import hashlib

import pytest

from ordinances import update


@pytest.fixture(autouse=True)
def isolate_reviewed_source_defects(monkeypatch):
    monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {})


def test_run_fetches_then_imports(tmp_path, monkeypatch):
    class Counter:
        def snapshot(self):
            return (1, 2, 0)

    calls = []
    monkeypatch.setattr(
        update,
        "fetch_all_current",
        lambda types, **kwargs: calls.append(("fetch", types, kwargs))
        or [{"자치법규ID": "1", "자치법규일련번호": "current", "자치법규명": "현재 조례", "공포일자": "20260101"}],
    )
    monkeypatch.setattr(
        update,
        "fetch_history_for_entries",
        lambda entries, types: calls.append(("history", entries, types))
        or [
            {"자치법규ID": "1", "자치법규일련번호": "old", "자치법규명": "이전 조례", "공포일자": "20200101"},
            {"자치법규ID": "1", "자치법규일련번호": "current", "자치법규명": "현재 조례", "공포일자": "20260101"},
        ],
    )
    monkeypatch.setattr(update, "fetch_details", lambda entries, workers, limit=None, refresh_cached=False, **kwargs: calls.append(("details", entries, workers, limit, refresh_cached)) or Counter())
    monkeypatch.setattr(update, "_committed_metadata", lambda repo, **kw: (set(), set()))
    monkeypatch.setattr(
        update,
        "import_from_cache",
        lambda repo, limit, commit, serials, skip_dedup: calls.append(("import", repo, limit, commit, serials, skip_dedup))
        or {"written": 4, "committed": 5, "skipped": 6, "errors": 7},
    )

    monkeypatch.setattr(update, "_date_range", lambda days: "20260101~20260115")
    stats = update.run(repo=tmp_path, limit=10, workers=2, commit=True, types=["조례"], org="11", sborg="110")

    assert stats == {
        "cached": 1,
        "fetched": 2,
        "fetch_errors": 0,
        "deferred": 0,
        "written": 4,
        "committed": 5,
        "skipped": 6,
        "errors": 7,
        "missing": 2,
    }
    assert calls[0] == ("fetch", ["조례"], {"org": "11", "sborg": "110", "max_entries": 10, "date_range": "20260101~20260115"})
    assert calls[2][0] == "details"
    assert [entry["자치법규일련번호"] for entry in calls[2][1]] == ["old", "current"]
    assert calls[2][4] is True
    assert calls[3] == ("import", tmp_path, None, True, ["old", "current"], False)


def test_run_imports_only_uncommitted_serials_for_existing_identity(tmp_path, monkeypatch):
    repo = _prepare_update(tmp_path, monkeypatch)

    class Counter:
        def snapshot(self):
            return (2, 0, 0)

    imported = []
    monkeypatch.setattr(
        update,
        "fetch_all_current",
        lambda types, **kwargs: [
            {"자치법규ID": "1", "자치법규일련번호": "old-missing", "자치법규명": "이전 조례", "공포일자": "20200101"},
            {"자치법규ID": "1", "자치법규일련번호": "new", "자치법규명": "현재 조례", "공포일자": "20260102"},
        ],
    )
    monkeypatch.setattr(update, "fetch_details", lambda entries, workers, limit=None, refresh_cached=False, **kwargs: Counter())
    monkeypatch.setattr(update, "_committed_metadata", lambda repo, **kw: ({"already"}, {"1": ("2025-12-31", 1)}))
    monkeypatch.setattr(
        update,
        "import_from_cache",
        lambda repo, limit, commit, serials, skip_dedup, defer_empty: imported.extend(serials)
        or {"written": 1, "committed": 1, "skipped": 0, "errors": 0},
    )
    monkeypatch.setattr(update, "_date_range", lambda days: "20260101~20260115")

    update.run(repo=repo, commit=True)

    assert imported == ["new"]


def test_committed_metadata_reads_git_history_once(tmp_path, monkeypatch):
    from ordinances import git_engine
    (tmp_path / ".git").mkdir()
    calls = []

    class Result:
        returncode = 0
        stdout = "2026-01-02\n자치법규ID: 1\n자치법규일련번호: 10\n\x002026-01-03\n자치법규ID: 2\n자치법규일련번호: 20\n"

    monkeypatch.setattr(
        git_engine.subprocess,
        "run",
        lambda *args, **kwargs: calls.append((args, kwargs)) or Result(),
    )

    serials, identities = update._committed_metadata(tmp_path)

    assert serials == {"10", "20"}
    assert identities == {"1": ("2026-01-02", 10), "2": ("2026-01-03", 20)}
    assert len(calls) == 1


def _prepare_update(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace
    from ordinances import api_client, cache, checkpoint, fetch_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    for key, value in [("user.name", "Test"), ("user.email", "test@example.invalid")]:
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-m", "initial"], check=True, capture_output=True)
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "cache/history")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr(fetch_cache, "record_requests", lambda *args, **kwargs: None)
    monkeypatch.setattr(fetch_cache, "append_failure", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_client, "_request", lambda url, params, **kwargs: SimpleNamespace(content=cache.get_detail(params["MST"], historical=True)))
    cache.put_detail("12345", SAMPLE_XML.encode(), historical=True)
    entry = {"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20261011"}
    monkeypatch.setattr(update, "fetch_all_current", lambda *args, **kwargs: [entry])
    monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args, **kwargs: [entry])
    monkeypatch.setattr(update, "_date_range", lambda days: "20261001~20261011")
    return repo


def test_update_imports_revision_present_only_on_archive_branch(tmp_path, monkeypatch):
    import subprocess
    from ordinances.import_ordinances import import_from_cache

    repo = _prepare_update(tmp_path, monkeypatch)
    subprocess.run(["git", "-C", str(repo), "switch", "-c", "archive"], check=True)
    assert import_from_cache(repo, commit=True, serials=["12345"])["committed"] == 1
    subprocess.run(["git", "-C", str(repo), "switch", "main"], check=True)
    stats = update.run(repo=repo, commit=True)
    assert stats["committed"] == 1
    assert len(list(repo.rglob("본문.md"))) == 1
    assert "12345" in update._committed_metadata(repo)[0]
    assert update.run(repo=repo, commit=True)["committed"] == 0


def test_daily_coverage_includes_history_only_and_late_revisions(tmp_path, monkeypatch):
    from ordinances import cache, fetch_cache
    from ordinances.import_ordinances import import_from_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert import_from_cache(repo, commit=True, serials=["12345"])["committed"] == 1
    previous = next(repo.rglob("본문.md"))
    history = []
    for identity, serial, date, kind in [
        ("2000111", "12345", "20210930", "일부개정"),
        ("2000111", "12346", "20260901", "일부개정"),
        ("2000111", "12347", "20261011", "폐지"),
        ("2000112", "12348", "20261010", "폐지"),
        ("2000113", "12349", "20261009", "일괄개정"),
        ("2000114", "12350", "20261010", "일부개정"),
        ("2000115", "12351", "20260801", "제정"),
    ]:
        name = f"서울특별시 테스트 {identity} 조례"
        history.append({"자치법규ID": identity, "자치법규일련번호": serial, "자치법규종류": "조례",
                        "자치법규명": name, "공포일자": date, "제개정구분명": kind})
        raw = (SAMPLE_XML.replace("2000111", identity).replace("12345", serial)
               .replace("서울특별시 테스트 조례", name).replace("일부개정", kind)
               .replace("20210930", date))
        cache.put_detail(serial, raw.encode(), historical=True)

    def search(*, nw, date_range, page, **kwargs):
        rows = history[:-1] + [history[0]] if nw == "2" else history[-2:]
        if date_range:
            rows = [row for row in rows if row["공포일자"] >= "20261001"]
        return {"page": page, "totalCnt": len(rows), "ordinances": rows}

    monkeypatch.setattr(update, "fetch_all_current", fetch_cache.fetch_all_current)
    monkeypatch.setattr(fetch_cache, "search_ordinances", search)
    # An incomplete title lookup must not control which serials are required.
    monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args: history[-2:-1])
    stats = update.run(repo=repo, commit=True, workers=1)
    assert stats["committed"] == 6
    assert stats["covered"] == stats["required"] == stats["listed"] == 7
    assert "| Confirmed in HEAD | 7 |" in summary.read_text()
    assert stats["missing"] == stats["errors"] == 0
    assert update._committed_metadata(repo)[0] == {r["자치법규일련번호"] for r in history}
    assert not previous.exists()
    assert len(list(repo.rglob("본문.md"))) == 3
    assert update.run(repo=repo, commit=True, workers=1)["committed"] == 0


def test_late_history_only_filing_is_not_absorbed_into_initial_backlog(tmp_path, monkeypatch):
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    rows = [{"자치법규ID": "2000112", "자치법규일련번호": "12340", "공포일자": "20180102"}]
    monkeypatch.setattr(update, "fetch_all_current", lambda *a, history, **kw: rows if history else [])
    assert update.run(repo=repo, commit=True)["archived"] == 1

    rows.append({"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20210930"})
    cache.put_detail("12345", SAMPLE_XML.replace("일부개정", "일괄개정").encode(), historical=True)
    stats = update.run(repo=repo, commit=True)
    assert stats["archived"] == 1
    assert stats["recent"] == stats["missing"] == 0
    assert stats["committed"] == 1
    assert update._committed_metadata(repo)[0] == {"12345"}


def test_first_inventory_covers_the_scheduled_period_and_reports_absent_text(tmp_path, monkeypatch):
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    row = {"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20260505",
           "제개정구분명": "일괄개정", "자치법규종류": "조례"}
    raw = SAMPLE_XML.split("<조문단위>")[0].replace("20210930", "20260505").replace("일부개정", "일괄개정")
    cache.detail_path("12345", historical=True).unlink()
    cache.put_detail("12345", (raw + "</자치법규>").encode(), historical=True)
    monkeypatch.setattr(update, "fetch_all_current", lambda *a, history, **kw: [row] if history else [])
    stats = update.run(repo=repo, commit=True)
    assert stats["recent"] == stats["archived"] == 0
    assert stats["committed"] == stats["metadata_only"] == 1
    assert "parsing-failed" in next(repo.rglob("본문.md")).read_text()


@pytest.mark.parametrize(("body", "articles", "addenda"), [
    (None, 1, 0),
    (
        (
            "<조문><조><조문여부>N</조문여부><조내용>제1장 총칙</조내용></조>"
            "<조><조문여부>Y</조문여부><조문번호>000100</조문번호><조내용>제1조 본문</조내용></조>"
            "<조><조문여부>Y</조문여부><조내용> </조내용></조></조문>"
            "<부칙단위><부칙내용>공포한 날부터 시행한다.</부칙내용></부칙단위>"
        ),
        1, 1,
    ),
    ("<부칙><부칙내용>가</부칙내용><부칙내용> </부칙내용><부칙내용>나</부칙내용></부칙>", 0, 2),
])
def test_recovered_ordinance_text_is_flagged_without_republishing_the_serial(
    tmp_path, monkeypatch, caplog, body, articles, addenda,
):
    from types import SimpleNamespace

    from ordinances import api_client, cache, fetch_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    row = {"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20210930",
           "제개정구분명": "일부개정", "자치법규종류": "조례"}
    monkeypatch.setattr(update, "fetch_all_current", lambda *a, **kw: [row])
    empty = (SAMPLE_XML.split("<조문단위>")[0] + "</자치법규>").encode()
    cache.detail_path("12345", historical=True).unlink()
    cache.put_detail("2000111", empty)
    cache.seed_history_from_current()
    assert update.run(repo=repo, commit=True)["metadata_only"] == 1
    target = next(repo.rglob("본문.md"))
    before = target.read_bytes()
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert update.run(repo=repo, commit=True)["recovered_text"] == 0
    previous = summary.read_text()
    assert "Ordinance text recovery candidates" not in previous
    monkeypatch.setattr(fetch_cache, "scheduled_rechecks", lambda serials: set())
    assert fetch_cache.missing_detail_entries([row], rotate_no_results=True) == []
    monkeypatch.setattr(fetch_cache, "scheduled_rechecks", set)
    due = fetch_cache.missing_detail_entries([row], rotate_no_results=True)
    assert due == [row]
    raw = SAMPLE_XML.encode() if body is None else empty.replace(
        "</자치법규>".encode(), (body + "</자치법규>").encode(),
    )
    digest = hashlib.sha256(raw).hexdigest()
    evidence = f"MST=12345 xml_sha256={digest} articles={articles} addenda={addenda}"
    monkeypatch.setattr(api_client, "_request", lambda *a, **kw: SimpleNamespace(content=raw))
    result = fetch_cache.fetch_details(due, workers=1)
    assert result.snapshot() == (0, 1, 0)
    assert result.snapshot_all()["recovered_text"] == 1
    assert evidence in caplog.text
    assert cache.get_detail("12345", historical=True) == cache.get_detail("2000111") == raw
    assert [p.read_bytes() for p in (cache.CACHE_DIR / "superseded/12345").glob("*.xml")] == [empty]
    assert fetch_cache.missing_detail_entries([row], rotate_no_results=True) == []
    caplog.clear()
    caplog.set_level("INFO", logger=update.__name__)
    stats = update.run(repo=repo, commit=True)
    assert stats["published_without_text"] == stats["review"] == stats["recovered_text"] == 1
    assert caplog.text.count(evidence) == 1
    report = summary.read_text()
    assert report.startswith(previous)
    assert "Published without text, articles or addenda now available" in report
    assert report.count(f"| 12345 | {digest} | {articles} | {addenda} |") == 1
    assert hashlib.sha256(empty).hexdigest() not in report
    assert stats["committed"] == stats["missing"] == 0
    assert target.read_bytes() == before


def test_recovery_evidence_is_logged_in_serial_order_without_actions(monkeypatch, caplog):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    caplog.set_level("INFO", logger=update.__name__)
    update._report_text_recoveries({"23456": ("b" * 64, 1, 2), "12345": ("a" * 64, 3, 0)})
    assert caplog.messages == [
        f"Ordinance text recovery candidate MST=12345 xml_sha256={'a' * 64} articles=3 addenda=0",
        f"Ordinance text recovery candidate MST=23456 xml_sha256={'b' * 64} articles=1 addenda=2",
    ]


def test_late_older_revision_for_known_id_remains_visible_until_rebuilt(tmp_path, monkeypatch):
    from ordinances.import_ordinances import import_from_cache

    repo = _prepare_update(tmp_path, monkeypatch)
    assert import_from_cache(repo, commit=True, serials=["12345"])["committed"] == 1
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    rows = [{"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20210930"}]
    monkeypatch.setattr(update, "fetch_all_current", lambda *a, history, **kw: rows if history else rows[:1])
    assert update.run(repo=repo, commit=True)["review"] == 0

    rows.append({"자치법규ID": "2000111", "자치법규일련번호": "12344", "공포일자": "20200101"})
    for _ in range(2):
        stats = update.run(repo=repo, commit=True)
        assert stats["review"] == 1
        assert stats["committed"] == stats["errors"] == 0
        assert "12344" in summary.read_text()


def test_issued_serial_with_changed_promulgation_date_is_reported(tmp_path, monkeypatch):
    from ordinances.import_ordinances import import_from_cache

    repo = _prepare_update(tmp_path, monkeypatch)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert import_from_cache(repo, commit=True, serials=["12345"])["committed"] == 1
    current = next(repo.rglob("본문.md"))
    before = current.read_bytes()
    rows = [{"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20211121"}]
    monkeypatch.setattr(update, "fetch_all_current", lambda *a, **kw: rows)

    stats = update.run(repo=repo, commit=True)
    assert stats["covered"] == stats["source_changes"] == 1
    assert stats["committed"] == stats["fetched"] == 0
    assert "12345" in summary.read_text()
    assert current.read_bytes() == before


def test_same_day_replacement_is_reported_and_cannot_erase_published_text(tmp_path, monkeypatch):
    from ordinances.import_ordinances import import_from_cache

    repo = _prepare_update(tmp_path, monkeypatch)
    assert import_from_cache(repo, commit=True, serials=["12345"])["committed"] == 1
    current = next(repo.rglob("본문.md"))
    before = current.read_bytes()
    rows = [{"자치법규ID": "2000111", "자치법규일련번호": "12346", "공포일자": "20210930"}]
    monkeypatch.setattr(update, "fetch_all_current", lambda *a, **kw: rows)
    stats = update.run(repo=repo, commit=True)
    assert stats["replacements"] == stats["current_review"] == 1
    assert stats["committed"] == stats["fetched"] == 0
    assert current.read_bytes() == before


def test_reference_flag_change_between_list_requests_keeps_one_issuance(tmp_path, monkeypatch):
    repo = _prepare_update(tmp_path, monkeypatch)
    row = {"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20210930"}
    monkeypatch.setattr(update, "fetch_all_current", lambda *a, history, **kw: [
        row | {"참조데이터구분": "1" if history else "0"}
    ])
    stats = update.run(repo=repo, commit=True)
    assert stats["listed"] == stats["required"] == stats["covered"] == stats["committed"] == 1
    assert stats["errors"] == stats["missing"] == 0


@pytest.mark.parametrize("change", [
    {"자치법규ID": "2000112"}, {"공포일자": "20261001"}, {"참조데이터구분": "1", "제개정구분명": "폐지"},
])
def test_conflicting_serial_aborts_before_fetch(tmp_path, monkeypatch, change):
    monkeypatch.setattr("core.inventory.time.sleep", lambda _: None)
    repo = _prepare_update(tmp_path, monkeypatch)
    row = {"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20210930"}
    monkeypatch.setattr(update, "fetch_all_current", lambda *a, history, **kw: [row | change] if history else [row])
    with pytest.raises(RuntimeError, match="Conflicting.*12345"):
        update.run(repo=repo, commit=True)
    assert not list(repo.rglob("본문.md"))


def test_daily_coverage_checks_previously_committed_serials_too(tmp_path, monkeypatch):
    repo = _prepare_update(tmp_path, monkeypatch)
    snapshots = iter([({"12345"}, {"2000111": ("2026-10-11", 12345)}), (set(), {})])
    monkeypatch.setattr(update, "_committed_metadata", lambda repo, **kw: next(snapshots))
    stats = update.run(repo=repo, commit=True)
    assert stats["fetched"] == stats["committed"] == 0
    assert stats["required"] == stats["missing"] == 1


def test_cli_rejects_parse_error_and_recovers_on_next_run(tmp_path, monkeypatch):
    import sys
    import pytest
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.put_detail("12345", b"<broken", historical=True)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="fetch_errors=1"):
        update.main()
    assert not list(repo.rglob("본문.md"))
    cache.put_detail("12345", SAMPLE_XML.encode(), historical=True)
    update.main()
    assert len(list(repo.rglob("본문.md"))) == 1
    assert update.run(repo=repo, commit=True)["committed"] == 0


def test_cli_rejects_uncommitted_selected_revision(tmp_path, monkeypatch):
    import sys
    import pytest
    from ordinances import import_ordinances

    repo = _prepare_update(tmp_path, monkeypatch)
    monkeypatch.setattr(import_ordinances, "commit_ordinance", lambda *args, **kwargs: False)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="missing=1"):
        update.main()


def test_update_allows_confirmed_source_absence(tmp_path, monkeypatch):
    from ordinances import cache, fetch_cache

    def confirmed_absence(*args, **kwargs):
        raise fetch_cache.NoResultError("no ordinance detail")

    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", confirmed_absence)

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.detail_path("12345", historical=True).unlink()
    cache.add_no_result_serial("12345")
    stats = update.run(repo=repo, commit=True)
    assert stats["fetch_errors"] == stats["errors"] == 0
    assert stats["missing"] == 0
    assert stats["unavailable"] == 1


def test_previous_source_absence_does_not_hide_a_missing_restored_commit(tmp_path, monkeypatch):
    import sys
    from ordinances import cache, import_ordinances

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.add_no_result_serial("12345")
    monkeypatch.setattr(import_ordinances, "commit_ordinance", lambda *args, **kwargs: False)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])

    with pytest.raises(SystemExit, match="missing=1"):
        update.main()


def test_partial_import_recovers_without_reimporting_successful_revisions(tmp_path, monkeypatch):
    import sys
    import pytest
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    entries = [
        {"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20261011"},
        {"자치법규ID": "2000112", "자치법규일련번호": "12346", "공포일자": "20261011"},
    ]
    monkeypatch.setattr(update, "fetch_all_current", lambda *args, **kwargs: entries)
    monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args, **kwargs: entries)
    fixed_xml = SAMPLE_XML.replace("2000111", "2000112").replace("12345", "12346")
    cache.put_detail("12346", fixed_xml.encode(), historical=True)
    from ordinances import import_ordinances
    write = import_ordinances.atomic_write_text

    def fail_second_write(path, text):
        if "자치법규ID: '2000112'" in text:
            raise OSError("temporary write failure")
        write(path, text)

    monkeypatch.setattr(import_ordinances, "atomic_write_text", fail_second_write)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="errors=1, missing=1"):
        update.main()
    assert update._committed_metadata(repo)[0] == {"12345"}
    monkeypatch.setattr(import_ordinances, "atomic_write_text", write)
    stats = update.run(repo=repo, commit=True)
    assert stats["committed"] == 1
    assert stats["missing"] == stats["errors"] == 0
    assert update._committed_metadata(repo)[0] == {"12345", "12346"}
    assert update.run(repo=repo, commit=True)["committed"] == 0


def test_import_cli_fails_on_malformed_cache(tmp_path, monkeypatch):
    import sys
    import pytest
    from ordinances import cache, import_ordinances

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.put_detail("12345", b"<broken", historical=True)
    monkeypatch.setattr(sys, "argv", ["ordinances.import_ordinances", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="errors=1"):
        import_ordinances.main()


def test_coverage_accepts_repeal_commit_without_current_document(tmp_path, monkeypatch):
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.put_detail("12345", SAMPLE_XML.replace("일부개정", "폐지").encode(), historical=True)
    stats = update.run(repo=repo, commit=True)
    assert stats["committed"] == 1
    assert stats["missing"] == stats["errors"] == 0
    assert not list(repo.rglob("본문.md"))
    assert update._committed_metadata(repo)[0] == {"12345"}


def test_cli_rejects_fetch_failure_before_publish(tmp_path, monkeypatch):
    import sys
    import pytest
    from core.counter import Counter
    from ordinances import cache

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.detail_path("12345", historical=True).unlink()
    counter = Counter()
    counter.inc("errors")
    monkeypatch.setattr(update, "fetch_details", lambda *args, **kwargs: counter)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo)])
    with pytest.raises(SystemExit, match="fetch_errors=1"):
        update.main()
    assert not list(repo.rglob("본문.md"))


def test_retry_of_older_revision_does_not_overwrite_newer_revision(tmp_path, monkeypatch):
    import sys
    import pytest
    from ordinances import cache
    from ordinances.import_ordinances import import_from_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    newer = SAMPLE_XML.replace("12345", "12346").replace("20210930", "20261011")
    cache.put_detail("12346", newer.encode(), historical=True)
    assert import_from_cache(repo, commit=True, serials=["12346"])["committed"] == 1
    current = next(repo.rglob("본문.md"))
    before = current.read_bytes()
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="errors=1"):
        update.main()
    assert current.read_bytes() == before


def test_daily_backfill_cannot_resurrect_repealed_ordinance(tmp_path, monkeypatch):
    import subprocess
    from ordinances import cache
    from ordinances.import_ordinances import import_from_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    repeal = SAMPLE_XML.replace("12345", "12346").replace("일부개정", "폐지")
    cache.put_detail("12346", repeal.encode(), historical=True)
    assert import_from_cache(repo, commit=True, serials=["12346"])["committed"] == 1
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    stats = update.run(repo=repo, commit=True)
    assert stats["errors"] == stats["missing"] == 1
    assert not list(repo.rglob("본문.md"))
    assert head == subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])

    cache.put_detail("12347", SAMPLE_XML.replace("12345", "12347").encode(), historical=True)
    assert import_from_cache(repo, commit=True, serials=["12347"])["committed"] == 1
    assert "12347" in next(repo.rglob("본문.md")).read_text()


def test_reimport_of_committed_old_revision_leaves_latest_tree_unchanged(tmp_path, monkeypatch):
    from ordinances import cache
    from ordinances.import_ordinances import import_from_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    newer = SAMPLE_XML.replace("12345", "12346").replace("20210930", "20261011")
    cache.put_detail("12346", newer.encode(), historical=True)
    assert import_from_cache(repo, commit=True, serials=["12345", "12346"])["committed"] == 2
    current = next(repo.rglob("본문.md"))
    before = current.read_bytes()
    stats = import_from_cache(repo, commit=True, serials=["12345"])
    assert stats["written"] == stats["committed"] == 0
    assert stats["skipped"] == 1
    assert current.read_bytes() == before


def test_incremental_import_preserves_existing_identity_at_colliding_path(tmp_path, monkeypatch):
    from ordinances import cache
    from ordinances.import_ordinances import import_from_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    assert import_from_cache(repo, commit=True, serials=["12345"])["committed"] == 1
    original = next(repo.rglob("본문.md"))
    before = original.read_bytes()
    other = SAMPLE_XML.replace("2000111", "2000112").replace("12345", "12346")
    cache.put_detail("12346", other.encode(), historical=True)
    assert import_from_cache(repo, commit=True, serials=["12346"])["committed"] == 1
    assert original.read_bytes() == before
    assert len(list(repo.rglob("본문.md"))) == 2


def test_update_recovers_revision_from_negative_cache(tmp_path, monkeypatch):
    from ordinances import cache, fetch_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.detail_path("12345", historical=True).unlink()
    cache.add_no_result_serial("12345")
    requests = []

    def recovered_detail(ordinance_id, *, mst, on_request_attempt):
        requests.append(mst)
        on_request_attempt()
        raw = SAMPLE_XML.encode()
        cache.put_detail(mst, raw, historical=True)
        return raw

    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", recovered_detail)
    stats = update.run(repo=repo, commit=True)
    assert requests == ["12345"]
    assert stats["fetched"] == stats["committed"] == 1
    assert stats["errors"] == stats["fetch_errors"] == stats["missing"] == 0
    assert "12345" in update._committed_metadata(repo)[0]


def test_cli_preserves_duplicate_article_numbers(tmp_path, monkeypatch):
    import sys
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    duplicate = '<조><조문번호>000100</조문번호><조문여부>Y</조문여부><조내용>제1조제1항의 담당자</조내용></조>'
    cache.put_detail("12345", SAMPLE_XML.replace('</자치법규>', duplicate + '</자치법규>').encode(), historical=True)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    update.main()
    assert "duplicate ordinance article 1" in next(repo.rglob("본문.md")).read_text()
    assert "12345" in update._committed_metadata(repo)[0]


def test_cli_preserves_repeated_article_heading(tmp_path, monkeypatch):
    import sys
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    malformed = SAMPLE_XML.replace("제1조(목적)", "제1조 제1조\n2(목적)")
    cache.put_detail("12345", malformed.encode(), historical=True)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    update.main()
    assert "제1조 제1조\n2(목적)" in next(repo.rglob("본문.md")).read_text()
    assert "12345" in update._committed_metadata(repo)[0]
