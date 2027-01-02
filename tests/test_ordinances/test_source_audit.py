"""Live inventory checks must not turn a source discrepancy into a new issuance."""

import hashlib
import subprocess
from types import SimpleNamespace

import pytest
import requests
import responses

from ordinances import api_client, cache, fetch_cache, source_audit, update
from tests.test_ordinances.test_update import _prepare_update


def _row(identity, serial, number, *, amendment=False):
    return {
        "자치법규ID": identity, "자치법규일련번호": serial, "공포번호": number,
        "지자체기관명": "대구광역시교육청", "자치법규종류": "조례",
        "제개정구분명": "타법개정" if amendment else "일부개정",
        "공포일자": "20261030" if amendment else "20250410",
        "시행일자": "20270101" if amendment else "20250410",
    }


def _xml(row):
    fields = "".join(f"<{k}>{v}</{k}>" for k, v in row.items())
    return f"<자치법규>{fields}<조문단위><조문내용>제1조 본문</조문내용></조문단위></자치법규>".encode()


def test_daily_checks_published_and_unlisted_details_without_writing_them(tmp_path, monkeypatch, caplog):
    repo = _prepare_update(tmp_path, monkeypatch)
    monkeypatch.setattr(update.deferred_revisions, "load_entries", dict)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(update, "_date_range", lambda days: "20261214~20261228")
    monkeypatch.setattr(source_audit, "scheduled_rechecks", lambda ids: set())
    current = [_row("215840", "2180599", "06533"), _row("218082", "2028413", "01456")]
    future = _row("215840", "2204605", "06534", amendment=True)
    history = [*current, future]

    def inventory(*args, history=False, **kwargs):
        return [*current, future] if history else current

    monkeypatch.setattr(update, "fetch_all_current", inventory)
    for row in history:
        identity, serial = row["자치법규ID"], row["자치법규일련번호"]
        day = "2026-10-30" if row is future else "2025-04-10"
        subprocess.run([
            "git", "-C", str(repo), "commit", "--allow-empty", "-m",
            f"test\n\n자치법규ID: {identity}\n자치법규일련번호: {serial}",
            "--date", f"{day}T12:00:00+09:00",
        ], check=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    cache.put_detail("2204605", _xml(future), historical=True)
    first = _xml(dict(future, 공포번호="06531"))
    second = _xml(_row("218082", "2204917", "06531", amendment=True))
    attempts = []
    recorded = []

    def request(url, params, *, on_attempt, **kwargs):
        on_attempt()
        key = params.get("MST") or params["ID"]
        attempts.append(key)
        return SimpleNamespace(content={"215840": first, "218082": second, "2204605": first, "2204917": second}[key])

    monkeypatch.setattr(api_client, "_request", request)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, **kw: recorded.append(count))
    stats = update.run(repo=repo, commit=True, check_source=True)
    assert stats["source_mismatches"] == stats["source_unlisted"] == 1
    assert stats["source_incomplete"] == stats["missing"] == stats["review"] == stats["committed"] == 0
    assert stats["covered"] == stats["required"] == 3
    assert {"215840", "218082", "2204917"} <= set(attempts)
    assert sum(recorded) == len(attempts)
    report = summary.read_text()
    for text in (report, caplog.text):
        for value in ("2204605", "공포번호", "06534", "06531", "218082", "current_MST=2028413", "2204917",
                      hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest()):
            assert value in text
    assert cache.get_detail("2204605", historical=True) == _xml(future)
    assert not cache.get_detail("2204917", historical=True)
    assert not cache.get_detail("218082")
    assert head == subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])


def test_rolling_id_can_return_a_listed_history_entry_and_an_amendment_can_require_mst(monkeypatch, caplog):
    current = _row("11", "101", "123")
    old = _row("11", "100", "122")
    future = _row("11", "102", "124", amendment=True)
    other = dict(_row("12", "110", "222"), 지자체기관명="다른 기관")
    regular = dict(_row("13", "120", "333"), 지자체기관명="다른 기관", 자치법규명="가·나")
    ignored = dict(_row("14", "130", "444"), 자치법규종류="기타")
    rows = [current, current, other, regular, ignored]
    listed = {r["자치법규일련번호"]: r for r in [*rows, old, future]}
    calls = []

    def lookup(identity, *, mst, **kwargs):
        calls.append((identity, mst))
        if mst:
            return _xml(dict(future, 시행일자="20270201"))
        return _xml(old if identity == "11" else dict(regular, 공포번호="00333", 자치법규명="가ㆍ나"))

    monkeypatch.setattr(source_audit, "scheduled_rechecks", lambda ids: set(ids) & {"13", "14"})
    monkeypatch.setattr(api_client, "live_detail", lookup)
    stats = source_audit.audit(
        rows, listed, since="20261214", workers=2, required=set(listed) - {"130"}, committed=set(listed), reserve=0,
    )
    assert sorted(calls) == [("11", ""), ("11", "102"), ("13", "")]
    assert stats["source_mismatches"] == 1
    assert "시행일자" in caplog.text and "20270201" in caplog.text
    assert stats["source_unlisted"] == stats["source_incomplete"] == 0


@pytest.mark.parametrize("title,mismatches", [
    ("예시\n조례", 0), ("예시 조례", 1), ("다른\n조례", 1),
    ("예시\n조례<추가>문구</추가>", 1), ("예시\n조례</자치법규명><자치법규명>다른 조례", 1),
])
def test_source_audit_checks_the_original_title_before_joining_lines(monkeypatch, title, mismatches):
    row = _row("11", "102", "123") | {"자치법규명": "예시조례"}
    fields = "".join(f"<{k}>{v}</{k}>" for k, v in (row | {"자치법규명": title}).items())
    raw = f"<LawService><자치법규기본정보>{fields}</자치법규기본정보></LawService>".encode()
    monkeypatch.setattr(api_client, "live_detail", lambda *args, **kwargs: raw)
    stats = source_audit.audit([], {"102": row}, since="20261214", workers=1,
                               required={"102"}, committed=set(), reserve=0)
    assert stats["source_mismatches"] == mismatches
    assert stats["source_msts"] == 1 and not stats["source_incomplete"]


@pytest.mark.parametrize("scenario", [
    "articles", "addenda", "only_mst", "unstable", "unavailable", "invalid_cache", "format", "unpublished",
])
def test_check_same_issuance_against_prior_xml(tmp_path, monkeypatch, caplog, scenario):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "history")
    monkeypatch.setattr(source_audit, "scheduled_rechecks", set)
    row = _row("11", "102", "406")
    old = _xml(row).decode().replace("본문", "720명").replace(
        "</자치법규>", "<부칙><부칙내용>원문</부칙내용></부칙></자치법규>",
    ).encode()
    new = old.replace(b"720", b"748")
    if scenario == "addenda":
        new = old.replace("원문".encode(), "정정".encode())
    if scenario == "format":
        new = old.replace(b"><", b">\n<")
    if scenario == "invalid_cache":
        old = old[:-20]
    cache.put_detail("102", old, historical=True)
    calls = []

    def lookup(identity, *, mst, **kwargs):
        calls.append((identity, mst))
        if scenario == "unavailable" and mst:
            raise requests.Timeout("unconfirmed")
        return old if scenario == "unstable" and mst else new

    monkeypatch.setattr(api_client, "live_detail", lookup)
    current = [] if scenario == "only_mst" else [row]
    committed = set() if scenario == "unpublished" else {"102"}
    stats = source_audit.audit(current, {"102": row}, since="20261214", workers=1,
                               required={"102"}, committed=committed, reserve=0)
    confirmed = scenario in {"articles", "addenda", "only_mst"}
    assert stats["source_mismatches"] == int(confirmed)
    assert stats["source_incomplete"] == int(scenario in {"unstable", "unavailable", "invalid_cache"})
    assert calls == ([("11", "")] if current else []) + (
        [("11", "102")] if confirmed or scenario in {"unstable", "unavailable"} else []
    )
    if confirmed:
        assert "cached_changes=" + ("addenda" if scenario == "addenda" else "articles") in caplog.text
        assert all(hashlib.sha256(raw).hexdigest() in caplog.text for raw in (old, new))
    assert "720명" not in caplog.text and "748명" not in caplog.text
    assert cache.get_detail("102", historical=True) == old


def test_rotation_covers_all_published_versions_and_new_filings_but_not_the_initial_backlog(monkeypatch):
    current = _row("11", "102", "124")
    old = _row("11", "101", "123")
    archived = _row("11", "100", "122")
    new = _row("12", "110", "222")
    repealed = dict(_row("13", "120", "333"), 제개정구분명="폐지")
    listed = {r["자치법규일련번호"]: r for r in (current, old, archived, new, repealed)}
    calls = []

    def lookup(identity, *, mst, **kwargs):
        calls.append((identity, mst))
        return _xml(listed[mst] if mst else current)

    monkeypatch.setattr(source_audit, "scheduled_rechecks", lambda ids: set(ids) & {"11", "13"})
    monkeypatch.setattr(api_client, "live_detail", lookup)
    stats = source_audit.audit(
        [current, new], listed, since="20261214", workers=2,
        required={"101", "102", "110", "120"}, committed={"101", "102", "120"}, reserve=1,
    )
    assert sorted(calls) == [("11", ""), ("11", "101"), ("12", "110"), ("13", "120")]
    assert stats["source_ids"] == 1 and stats["source_msts"] == 3
    assert stats["source_unlisted"] == stats["source_mismatches"] == stats["source_incomplete"] == 0


@pytest.mark.parametrize("recovered", [True, False])
@responses.activate
def test_listed_mst_retries_404_and_counts_each_attempt(recovered, monkeypatch, caplog):
    row = _row("21", "201", "123")
    url = f"{api_client.LAW_API_BASE}/lawService.do"
    responses.add(responses.GET, url, status=404)
    if recovered:
        responses.add(responses.GET, url, body=_xml(row))
    attempts = []
    monkeypatch.setattr(api_client, "MAX_RETRIES", 1)
    monkeypatch.setattr(api_client, "BACKOFF_BASE_SECONDS", 0)
    monkeypatch.setattr(api_client, "LAW_API_KEY", "audit-test-id")
    monkeypatch.setattr(fetch_cache, "record_requests", lambda count, **kw: attempts.append(count))
    monkeypatch.setattr(source_audit, "scheduled_rechecks", set)

    stats = source_audit.audit([], {"201": row}, since="20261214", workers=1,
                               required={"201"}, committed={"201"}, reserve=0)

    assert sum(attempts) == len(responses.calls) == 2
    assert all("MST=201" in call.request.url for call in responses.calls)
    assert stats["source_msts"] == 1
    assert stats["source_incomplete"] == int(not recovered)
    assert stats["source_unlisted"] == stats["source_mismatches"] == 0
    assert "audit-test-id" not in caplog.text
    if not recovered:
        assert "ID=21 MST=201 HTTPError status=404" in caplog.text


def test_cross_repeal_checks_siblings_and_ignores_unknown_effective_year(monkeypatch):
    current = _row("21", "201", "123")
    repeal = dict(_row("22", "202", "124", amendment=True), 제개정구분명="타법폐지")
    unknown = dict(_row("23", "203", "125", amendment=True), 지자체기관명="다른 기관", 시행일자="99990101")
    listed = {r["자치법규일련번호"]: r for r in (current, repeal, unknown)}
    calls = []

    def lookup(identity, *, mst, **kwargs):
        calls.append((identity, mst))
        return _xml(listed[mst] if mst else current)

    monkeypatch.setattr(source_audit, "scheduled_rechecks", lambda ids: set())
    monkeypatch.setattr(api_client, "live_detail", lookup)
    source_audit.audit([current, unknown], listed, since="20261214", workers=1,
                       required=set(listed), committed=set(listed), reserve=0)
    assert calls == [("21", ""), ("22", "202")]


def test_audit_escapes_untrusted_detail_and_preserves_summary(tmp_path, monkeypatch, caplog):
    summary = tmp_path / "summary.md"
    summary.write_text("Existing evidence\n")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    row = _row("21", "201", "123")
    untrusted = _xml(dict(row, 자치법규명="&lt;/pre&gt;&#10;::error::x"))
    monkeypatch.setattr(source_audit, "scheduled_rechecks", set)
    monkeypatch.setattr(api_client, "live_detail", lambda *args, **kwargs: untrusted)
    source_audit.audit([row], {"201": row}, since="20261214", workers=1,
                       required={"201"}, committed={"201"}, reserve=0)
    assert summary.read_text().startswith("Existing evidence\n")
    assert "&lt;/pre&gt;" in summary.read_text()
    assert "\n::error::" not in caplog.text


@pytest.mark.parametrize("result", ["malformed", "wrong_id", "no_result", "http", "unstable", "missing_serial"])
def test_failed_or_unconfirmed_probes_never_confirm_an_unlisted_issuance(result, monkeypatch, caplog):
    row = _row("21", "201", "123")
    unseen = _row("21", "202", "124")

    def request(url, params, **kwargs):
        if "ID" in params:
            raw = _xml(dict(unseen, 자치법규일련번호="") if result == "missing_serial" else unseen)
        elif result == "http":
            raise requests.HTTPError("private query")
        elif result == "malformed":
            raw = b"<xml"
        elif result == "no_result":
            raw = "<Law>일치하는 자치법규가 없습니다</Law>".encode()
        elif result == "wrong_id":
            raw = _xml(dict(unseen, 자치법규ID="22"))
        else:
            raw = _xml(dict(unseen, 공포번호="125"))
        return SimpleNamespace(content=raw)

    monkeypatch.setattr(source_audit, "scheduled_rechecks", set)
    monkeypatch.setattr(api_client, "_request", request)
    stats = source_audit.audit(
        [row], {"201": row}, since="20261214", workers=1, required=set(), committed=set(), reserve=0,
    )
    assert stats["source_unlisted"] == stats["source_mismatches"] == 0
    assert stats["source_incomplete"] == 1
    assert "ID=21" in caplog.text and "private query" not in caplog.text


def test_audit_reserves_quota_for_publication_and_reports_a_skipped_probe(monkeypatch, capsys):
    row = _row("21", "201", "123")

    def reject(*, expected_requests, corpus):
        assert expected_requests == 7 and corpus == "ordinances"
        raise RuntimeError("quota")

    monkeypatch.setattr(source_audit, "scheduled_rechecks", set)
    monkeypatch.setattr(source_audit, "ensure_headroom", reject)
    monkeypatch.setattr(api_client, "live_detail", lambda *args, **kwargs: pytest.fail("must not probe"))
    stats = source_audit.audit(
        [row], {"201": row}, since="20261214", workers=1, required=set(), committed=set(), reserve=5,
    )
    assert stats["source_ids"] == 0 and stats["source_incomplete"] == 1
    assert "::warning" in capsys.readouterr().out


def test_partial_inventory_cannot_be_used_to_infer_unlisted_issuances():
    with pytest.raises(ValueError, match="unfiltered"):
        update.run(commit=True, check_source=True, limit=1)
