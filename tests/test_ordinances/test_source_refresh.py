"""First publication must use a fresh response rather than an older valid cache."""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from ordinances import api_client, cache, checkpoint, deferred_revisions, fetch_cache, update
from ordinances.converter import parse_ordinance_xml, xml_to_markdown

FIXTURE = Path(__file__).parents[1] / "fixtures/ordinances/upstream-2178831.xml"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args]).strip()


def prepare(tmp_path, monkeypatch):
    fresh = FIXTURE.read_bytes()
    # Simulate the valid earlier payload that omitted the published annotations.
    stale = fresh.replace("<개정 2026.10.14.>".encode(), b"")
    stale = stale.replace("3.<삭제 2026.10.14.>".encode(), b"")
    stale = stale.replace("다음 각 호의 사항을 논의".encode(), "다  음 각 호의 사항을 논의".encode())
    assert stale != fresh
    parse_ordinance_xml(stale)
    relative, previous = xml_to_markdown(stale.replace(b"2178831", b"2138081"))
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in [("user.name", "Test"), ("user.email", "test@example.invalid")]:
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    target = repo / relative
    target.parent.mkdir(parents=True)
    target.write_text(previous)
    git(repo, "add", relative)
    git(repo, "commit", "-q", "-m", "Previous publication\n\n자치법규ID: 2263618\n자치법규일련번호: 2138081")
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "cache/history")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr(fetch_cache, "record_requests", lambda *args, **kwargs: None)
    monkeypatch.setattr(fetch_cache, "append_failure", lambda *args, **kwargs: None)
    monkeypatch.setattr(deferred_revisions, "load_entries", lambda: {})
    cache.put_detail("2178831", stale, historical=True)
    rows = [parse_ordinance_xml(fresh)["metadata"]]
    monkeypatch.setattr(update, "fetch_all_current", lambda *args, **kwargs: rows)
    monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args, **kwargs: rows)
    monkeypatch.setattr(update, "_date_range", lambda days: "20261003~20261017")
    requests_seen = []
    response = {"kind": "success"}

    def request(url, params, **kwargs):
        requests_seen.append(params["MST"])
        if response["kind"] == "error":
            raise RuntimeError("temporary upstream outage")
        if response["kind"] == "404":
            missing = requests.Response()
            missing.status_code = 404
            raise requests.HTTPError("404 Not Found", response=missing)
        if response["kind"] == "no_result":
            return SimpleNamespace(content="<Law>일치하는 자치법규가 없습니다.</Law>".encode())
        if response["kind"] == "wrong_id":
            return SimpleNamespace(content=fresh.replace(b"2263618", b"9999999"))
        if response["kind"] == "missing_id":
            return SimpleNamespace(content=fresh.replace("<자치법규ID>2263618</자치법규ID>".encode(), b""))
        if response["kind"] == "wrong_mst":
            return SimpleNamespace(content=fresh.replace(b"2178831", b"9999999"))
        if response["kind"] == "malformed":
            return SimpleNamespace(content=b"<broken")
        return SimpleNamespace(content=fresh)

    monkeypatch.setattr(api_client, "_request", request)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--workers", "1", "--commit"])
    return repo, target, fresh, stale, response, requests_seen


def test_first_publication_refreshes_valid_cache_and_preserves_source_annotations(tmp_path, monkeypatch):
    repo, target, fresh, stale, response, requests_seen = prepare(tmp_path, monkeypatch)

    update.main()

    assert requests_seen == ["2178831"]
    assert cache.get_detail("2178831", historical=True) == fresh
    assert target.read_text() == xml_to_markdown(fresh)[1]
    assert target.read_text().count("<개정 2026.10.14.>") == 10
    assert "3.<삭제 2026.10.14.>" in target.read_text()
    assert {"2138081", "2178831"} <= update._committed_metadata(repo)[0]
    head = git(repo, "rev-parse", "HEAD")
    requests_seen.clear()
    update.main()
    assert requests_seen == []
    assert git(repo, "rev-parse", "HEAD") == head


def test_cache_refresh_checks_both_identifiers_for_the_same_serial(tmp_path, monkeypatch):
    _, _, fresh, _, response, requests_seen = prepare(tmp_path, monkeypatch)
    row = parse_ordinance_xml(fresh)["metadata"]
    stale = fresh.replace(b"2263618", b"9999999")
    cache.put_detail("2178831", stale, historical=True)

    assert fetch_cache.missing_detail_entries([row]) == [row]
    response["kind"] = "wrong_id"
    assert fetch_cache.fetch_details([row], workers=1).snapshot() == (0, 0, 1)
    assert cache.get_detail("2178831", historical=True) == stale
    response["kind"] = "success"
    assert fetch_cache.fetch_details([row], workers=1).snapshot() == (0, 1, 0)
    assert requests_seen == ["2178831", "2178831"]
    assert cache.get_detail("2178831", historical=True) == fresh
    assert fetch_cache.missing_detail_entries([row]) == []


@pytest.mark.parametrize("change", ["date", "kind"])
def test_cache_refresh_preserves_corrected_issuance_for_same_id_and_serial(tmp_path, monkeypatch, change):
    _, _, fresh, _, _, requests_seen = prepare(tmp_path, monkeypatch)
    row = parse_ordinance_xml(fresh)["metadata"]
    row["제개정구분명"] = row["제개정구분"]
    old = (fresh.replace(b"20261014", b"20261013") if change == "date"
           else fresh.replace(row["제개정구분"].encode(), "폐지".encode()))
    assert old != fresh
    cache.put_detail("2178831", old, historical=True)
    cache.put_detail("2263618", old)
    assert fetch_cache.missing_detail_entries([row]) == [row]
    assert fetch_cache.fetch_details([row], workers=1).snapshot() == (0, 1, 0)
    assert requests_seen == ["2178831"]
    assert cache.get_detail("2178831", historical=True) == fresh
    assert cache.get_detail("2263618") == fresh
    assert old in [path.read_bytes() for path in (cache.CACHE_DIR / "superseded/2178831").glob("*.xml")]
    assert fetch_cache.missing_detail_entries([row]) == []


@pytest.mark.parametrize("has_cache", [True, False])
def test_cache_refresh_keeps_previous_xml_until_the_list_and_detail_agree(tmp_path, monkeypatch, has_cache):
    _, _, fresh, old, _, requests_seen = prepare(tmp_path, monkeypatch)
    if not has_cache:
        cache.detail_path("2178831", historical=True).unlink()
    row = parse_ordinance_xml(fresh)["metadata"]
    row["제개정구분명"] = "폐지"
    assert fetch_cache.fetch_details([row], workers=1).snapshot() == (0, 0, 1)
    assert requests_seen == ["2178831"]
    assert cache.get_detail("2178831", historical=True) == (old if has_cache else None)


def test_full_history_retries_old_no_matches_and_clears_only_recoveries(tmp_path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    _, _, fresh, _, _, _ = prepare(tmp_path, monkeypatch)
    cache.detail_path("2178831", historical=True).unlink()
    serial = 3100 + datetime.now(ZoneInfo("Asia/Seoul")).toordinal() % 31
    rows = []
    for value in (serial, serial + 1, serial + 31):
        row = parse_ordinance_xml(fresh)["metadata"]
        row.update(자치법규일련번호=str(value), 제개정구분명=row["제개정구분"])
        rows.append(row)
        cache.add_no_result_serial(str(value))

    requested = []
    restored = fresh.replace(b"2178831", str(serial).encode())

    def request(url, params, **kw):
        requested.append(params["MST"])
        raw = restored if params["MST"] == str(serial) else "<Law>일치하는 자치법규가 없습니다.</Law>".encode()
        return SimpleNamespace(content=raw)

    monkeypatch.setattr(cache, "HISTORY_LIST_PATH", tmp_path / "history.json")
    monkeypatch.setattr(api_client, "_request", request)
    monkeypatch.setattr(fetch_cache, "fetch_all_current", lambda *a, **kw: rows)
    monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--history", "--workers", "1",
                                    "--max-new-details", "2", "--skip-quota-check"])
    fetch_cache.main()
    assert requested == [str(serial), str(serial + 31)]
    assert cache.get_detail(str(serial), historical=True) == restored
    assert cache.load_no_result_serials() == {str(serial + 1), str(serial + 31)}
    assert len((cache.CACHE_DIR / "_no_result_serials.txt").read_text().splitlines()) == 2


def test_publication_compares_trimmed_source_dates_without_rewriting_xml(tmp_path, monkeypatch):
    _, _, fresh, _, _, _ = prepare(tmp_path, monkeypatch)
    row = parse_ordinance_xml(fresh)["metadata"]
    row["공포일자"] = "2000011"
    row["제개정구분명"] = row["제개정구분"]
    padded = fresh.replace(b"20261014", b"2000011 ")
    monkeypatch.setattr(api_client, "_request", lambda *a, **kw: SimpleNamespace(content=padded))

    assert fetch_cache.fetch_details([row], workers=1, refresh_cached=True).snapshot() == (0, 1, 0)
    assert cache.get_detail("2178831", historical=True) == padded
    assert fetch_cache.missing_detail_entries([row]) == []


def test_refresh_cannot_replace_existing_text_with_empty_xml(tmp_path, monkeypatch):
    from tests.test_ordinances.test_converter import SAMPLE_XML

    prepare(tmp_path, monkeypatch)
    raw = SAMPLE_XML.encode()
    empty = (SAMPLE_XML.split("<조문단위>")[0] + "</자치법규>").encode()
    row = parse_ordinance_xml(raw)["metadata"]
    row["제개정구분명"] = row["제개정구분"]
    cache.put_detail("12345", raw, historical=True)
    monkeypatch.setattr(api_client, "_request", lambda *a, **kw: SimpleNamespace(content=empty))
    assert fetch_cache.fetch_details([row], workers=1, refresh_cached=True).snapshot() == (0, 0, 1)
    assert cache.get_detail("12345", historical=True) == raw


@pytest.mark.parametrize("kind,extra", [("폐지", ""), ("일부개정", "<부칙><부칙내용>부칙</부칙내용></부칙>")])
def test_empty_text_rotation_excludes_repeals_and_addenda(tmp_path, monkeypatch, kind, extra):
    from tests.test_ordinances.test_converter import SAMPLE_XML

    prepare(tmp_path, monkeypatch)
    raw = (SAMPLE_XML.split("<조문단위>")[0].replace("일부개정", kind) + extra + "</자치법규>").encode()
    row = parse_ordinance_xml(raw)["metadata"]
    row["제개정구분명"] = kind
    cache.put_detail("12345", raw, historical=True)
    monkeypatch.setattr(fetch_cache, "scheduled_rechecks", set)
    assert fetch_cache.missing_detail_entries([row], rotate_no_results=True) == []


@pytest.mark.parametrize("field,value", [("공포일자", "20261016"), ("제개정구분명", "폐지")])
def test_daily_list_and_detail_must_agree_before_cache_or_publication(tmp_path, monkeypatch, field, value):
    repo, target, fresh, stale, response, requests_seen = prepare(tmp_path, monkeypatch)
    before = target.read_bytes()
    row = parse_ordinance_xml(fresh)["metadata"]
    row["제개정구분명"] = row["제개정구분"]
    row[field] = value
    monkeypatch.setattr(update, "fetch_all_current", lambda *a, **kw: [row])
    with pytest.raises(SystemExit, match="fetch_errors=1"):
        update.main()
    assert cache.get_detail("2178831", historical=True) == stale
    assert target.read_bytes() == before


def test_daily_http_404_without_any_cache_is_not_a_confirmed_absence(tmp_path, monkeypatch):
    repo, target, fresh, stale, response, requests_seen = prepare(tmp_path, monkeypatch)
    cache.detail_path("2178831", historical=True).unlink()
    row = parse_ordinance_xml(fresh)["metadata"]
    row["제개정구분명"] = row["제개정구분"]
    monkeypatch.setattr(update, "fetch_all_current", lambda *a, **kw: [row])
    response["kind"] = "404"
    with pytest.raises(SystemExit, match="missing=1, fetch_errors=1"):
        update.main()
    assert cache.load_no_result_serials() == set()
    response["kind"] = "success"
    update.main()
    assert "2178831" in update._committed_metadata(repo)[0]


@pytest.mark.parametrize("failure", ["error", "404", "no_result", "wrong_id", "missing_id", "wrong_mst", "malformed"])
def test_failed_refresh_preserves_previous_publication_and_retries(tmp_path, monkeypatch, failure):
    repo, target, fresh, stale, response, requests_seen = prepare(tmp_path, monkeypatch)
    head = git(repo, "rev-parse", "HEAD")
    previous = target.read_bytes()
    response["kind"] = failure

    with pytest.raises(SystemExit, match="fetch_errors=1"):
        update.main()

    assert git(repo, "rev-parse", "HEAD") == head
    assert target.read_bytes() == previous
    assert cache.get_detail("2178831", historical=True) == stale
    assert cache.load_no_result_serials() == set()
    response["kind"] = "success"
    requests_seen.clear()
    update.main()
    assert requests_seen == ["2178831"]
    assert target.read_text() == xml_to_markdown(fresh)[1]
    assert "2178831" in update._committed_metadata(repo)[0]
