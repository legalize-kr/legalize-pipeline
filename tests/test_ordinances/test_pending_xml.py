"""A missing upstream file can delay a revision, never prove a repeal or supply text."""

import hashlib
import subprocess
import sys

import pytest
import requests

from ordinances import api_client, cache, checkpoint, deferred_revisions, fetch_cache, source_errors, update

EMPTY = """<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml"><head>
<meta http-equiv="Content-Type" content="text/html; charset=UTF-8"/>
<title>Error</title><script type="text/javascript">
alert("언마샬링 중 에러 발생 : javax.xml.bind.UnmarshalException
 - with linked exception:
[org.xml.sax.SAXParseException; Premature end of file.]");
history.back();
</script></head><body></body></html>""".encode()
OLD = {"자치법규일련번호": "310", "자치법규ID": "10", "지자체기관명": "서울특별시 강북구",
       "자치법규명": "서울특별시 강북구 예시 규칙", "자치법규종류": "규칙", "공포일자": "20260701",
       "공포번호": "11", "시행일자": "20260701", "제개정구분명": "일부개정"}
NEW = OLD | {"자치법규일련번호": "311", "공포일자": "20261231", "공포번호": "12", "시행일자": "20270101"}
CONTROL = NEW | {"자치법규일련번호": "410", "자치법규ID": "20", "자치법규명": "서울특별시 강북구 대조 규칙"}


def fields(row):
    return "".join(f"<{k}>{v}</{k}>" for k, v in row.items())


def detail(row):
    return (f"<LawService>{fields(row)}<조><조문번호>1</조문번호><조문여부>Y</조문여부>"
            f"<조내용>제1조 본문 {row['공포번호']}</조내용></조></LawService>").encode()


@pytest.fixture
def upstream(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for k, v in [("user.name", "Test"), ("user.email", "test@example.invalid")]:
        subprocess.run(["git", "config", k, v], cwd=repo, check=True)
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "cache/history")
    monkeypatch.setattr(cache, "HISTORY_LIST_PATH", tmp_path / "cache/list.json")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr(fetch_cache, "append_failure", lambda row: None)
    monkeypatch.setattr(deferred_revisions, "load_entries", lambda: {})
    monkeypatch.setattr(api_client, "MAX_RETRIES", 1)
    monkeypatch.setattr(api_client._throttle, "wait", lambda: None)
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setattr(update, "_date_range", lambda days: "20261220~20270102")
    cache.put_detail("310", detail(OLD), historical=True)
    assert update.import_from_cache(repo, commit=True, serials=["310"])["committed"] == 1
    history, current = [OLD, NEW, CONTROL], [NEW, CONTROL]
    replies = {"310": detail(OLD), "311": EMPTY, "410": detail(CONTROL), "ID:10": EMPTY}
    calls = []

    def get(url, params, **kwargs):
        response = requests.Response()
        if url.endswith("/lawSearch.do"):
            rows = history if params["nw"] == "2" else current
            rows = [row for row in rows if params.get("query", "") in row["자치법규명"]]
            payload = "".join(f"<law>{fields(row)}</law>" for row in rows)
            answer = f"<OrdinSearch><page>1</page><totalCnt>{len(rows)}</totalCnt>{payload}</OrdinSearch>".encode()
        else:
            key = params.get("MST") or "ID:" + params["ID"]
            calls.append(key)
            answer = replies[key]
            if isinstance(answer, list):
                answer = answer.pop(0)
            if isinstance(answer, Exception):
                raise answer
        response.status_code, response._content = answer if isinstance(answer, tuple) else (200, answer)
        return response

    monkeypatch.setattr(api_client.requests, "get", get)

    def run(mode):
        if mode == "daily":
            return update.run(repo=repo, workers=1, commit=True)
        extra = {"current": [], "history": ["--history"], "partial": ["--limit", "1"],
                 "single": ["--history", "--max-new-details", "1"]}[mode]
        monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--published-repo", str(repo), "--workers", "1", *extra])
        fetch_cache.main()

    return run, repo, replies, calls, history, current


@pytest.mark.parametrize("mode", ["current", "history", "daily"])
def test_pending_is_visible_and_retried_before_publication(upstream, tmp_path, mode):
    run, repo, replies, calls, _, _ = upstream
    before = next(repo.rglob("본문.md")).read_bytes()
    stats = run(mode)
    assert calls.count("311") == 2 and calls.count("ID:10") == 1 and "310" in calls and "410" in calls
    assert cache.get_detail("311", historical=True) is None
    assert not cache.load_no_result_serials() and "311" not in checkpoint.get_processed_ids()
    assert cache.get_detail("310", historical=True) == detail(OLD)
    assert before in [p.read_bytes() for p in repo.rglob("본문.md")]
    report = (tmp_path / "summary").read_text()
    assert "311" in report and hashlib.sha256(EMPTY).hexdigest() in report and "retry" in report
    assert "alert(" not in report and "OC=" not in report
    if mode == "daily":
        assert stats["committed"] == 1 and stats["deferred"] == 1 and stats["missing"] == 0
        assert stats["covered"] == stats["required"] - 1
    replies["311"] = detail(NEW)
    recovered = run(mode)
    assert cache.get_detail("311", historical=True) == detail(NEW)
    assert calls.count("311") == 3
    if mode == "daily":
        assert recovered["committed"] == 1 and recovered["deferred"] == 0
        assert recovered["covered"] == recovered["required"]
        assert run("daily")["committed"] == 0


@pytest.mark.parametrize("fault", [
    "partial", "published", "cached", "unlisted", "ambiguous", "no_previous", "previous_body", "control",
    "changed", "repeal", "truncated", "different_id_error", "id_timeout", "id_missing", "status", "outage",
])
def test_uncorroborated_or_protected_current_record_never_passes(upstream, fault):
    run, repo, replies, calls, history, current = upstream
    if fault == "published":
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "자치법규ID: 10\n자치법규일련번호: 311"],
                       cwd=repo, check=True)
    if fault == "cached":
        cache.put_detail("311", detail(NEW), historical=True)
    if fault == "unlisted":
        history.remove(NEW)
    if fault == "ambiguous":
        current.append(OLD)
    if fault == "no_previous":
        history.remove(OLD)
    if fault == "previous_body":
        replies["310"] = detail(NEW)
    if fault == "control":
        current.remove(CONTROL)
    if fault == "changed":
        history[1] = NEW | {"공포번호": "13"}
    if fault == "repeal":
        history[1] = current[0] = NEW | {"제개정구분명": "폐지"}
    if fault == "truncated":
        replies["311"] = [b"<bad", EMPTY, EMPTY] * 2
    if fault == "different_id_error":
        replies["ID:10"] = EMPTY.replace(b"history.back()", b"history.forward()")
    if fault == "id_timeout":
        replies["ID:10"] = requests.ReadTimeout()
    if fault == "id_missing":
        replies["ID:10"] = "<Law>일치하는 자치법규가 없습니다.</Law>".encode()
    if fault == "status":
        replies["311"] = (500, EMPTY)
    if fault == "outage":
        replies["410"] = EMPTY
    previous = cache.get_detail("311", historical=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo)
    if fault == "cached":
        assert run("daily")["fetch_errors"] > 0
    else:
        with pytest.raises((RuntimeError, SystemExit, requests.RequestException)):
            run("partial" if fault == "partial" else "current")
    assert cache.get_detail("311", historical=True) == previous and not cache.load_no_result_serials()
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo) == head


def test_only_identical_pages_count_towards_confirmation(upstream, monkeypatch, tmp_path):
    run, _, replies, calls, _, _ = upstream
    monkeypatch.setattr(api_client, "MAX_RETRIES", 3)
    replies["311"] = [requests.ReadTimeout(), EMPTY, requests.ConnectionError(), EMPTY]
    replies["ID:10"] = [requests.ReadTimeout(), EMPTY]
    run("current")
    assert calls.count("311") == 4 and calls.count("ID:10") == 2
    assert not cache.load_no_result_serials() and cache.get_detail("311", historical=True) is None
    assert "Pending ordinance ID=10 MST=311" in (tmp_path / "summary").read_text()


def test_changed_status_before_repeated_error_cannot_defer(upstream, monkeypatch):
    run, _, replies, _, _, _ = upstream
    monkeypatch.setattr(api_client, "MAX_RETRIES", 2)
    replies["311"] = [(404, b"gone"), EMPTY, EMPTY] * 2
    with pytest.raises(SystemExit):
        run("current")
    assert not cache.load_no_result_serials() and cache.get_detail("311", historical=True) is None


def test_exact_alternate_after_repeated_upstream_error_is_cached_without_delay(upstream):
    run, _, replies, calls, _, _ = upstream
    replies["ID:10"] = detail(NEW)
    run("current")
    assert calls.count("311") == 2 and calls.count("ID:10") == 1
    assert cache.get_detail("311", historical=True) == detail(NEW)


ABSENT = "<Law>일치하는 자치법규가 없습니다. 자치법규명을 확인하여 주십시오.</Law>".encode()
NEXT = NEW | {"자치법규일련번호": "312", "공포번호": "13"}
REPEAL = NEW | {"제개정구분명": "폐지"}


def missing_amendment(upstream):
    _, _, replies, _, history, current = upstream
    history.append(NEXT)
    current[0] = NEXT
    replies["312"] = replies["ID:10"] = detail(NEXT)


def missing_repeal(upstream):
    _, _, replies, _, history, current = upstream
    history[1] = REPEAL
    current.remove(NEW)
    replies["ID:10"] = ABSENT


@pytest.mark.parametrize("mode", ["history", "daily"])
@pytest.mark.parametrize("prepare", [missing_amendment, missing_repeal])
def test_unreadable_history_never_skips_an_issuance_or_deletes_existing_text(upstream, mode, prepare, tmp_path):
    run, repo, replies, calls, _, _ = upstream
    prepare(upstream)
    repeal = prepare is missing_repeal
    path = next(repo.rglob("본문.md"))
    before = path.read_bytes()
    result = run(mode)
    assert calls.count("311") == 2 and "ID:10" in calls and "310" in calls and "410" in calls
    assert cache.get_detail("311", historical=True) is None
    assert "311" not in checkpoint.get_processed_ids() and not cache.load_no_result_serials()
    assert path.read_bytes() == before
    summary = (tmp_path / "summary").read_text()
    assert "MST=311" in summary and ("폐지" in summary if repeal else "312" in summary)
    if not repeal:
        assert cache.get_detail("312", historical=True) == detail(NEXT)
    if mode == "daily":
        assert result["committed"] == 1 and result["missing"] == result["fetch_errors"] == 0
        assert result["deferred"] == (1 if repeal else 2)
        assert run(mode)["committed"] == 0
        assert path.read_bytes() == before
    replies["311"] = detail(REPEAL if repeal else NEW)
    recovered = run(mode)
    assert cache.get_detail("311", historical=True) == replies["311"]
    if mode == "daily":
        assert recovered["committed"] == (1 if repeal else 2)
        assert recovered["deferred"] == 0 and recovered["covered"] == recovered["required"]
        if repeal:
            assert not path.exists()
        else:
            subjects = subprocess.check_output(["git", "log", "-2", "--format=%B"], cwd=repo).decode()
            assert subjects.index("자치법규일련번호: 312") < subjects.index("자치법규일련번호: 311")
            assert "본문 13" in path.read_text()
        assert run(mode)["committed"] == 0


@pytest.mark.parametrize("fault", ["wrong_bytes", "unlisted", "stale_id", "id_says_absent",
                                   "repeal_outage", "repeal_current", "repeal_id_error", "repeal_id_success",
                                   "repeal_id_html", "repeal_wrong_day", "unrelated_control"])
def test_history_pending_needs_consistent_originals(upstream, fault):
    run, repo, replies, _, history, current = upstream
    if fault.startswith("repeal"):
        missing_repeal(upstream)
    else:
        missing_amendment(upstream)
    if fault == "wrong_bytes":
        replies["ID:10"] = detail(NEXT).replace(b"13", b"99")
    if fault == "unlisted":
        history.remove(NEXT)
    if fault == "stale_id":
        replies["ID:10"] = detail(OLD)
    if fault == "id_says_absent":
        replies["ID:10"] = ABSENT
    if fault == "repeal_outage":
        replies["ID:10"] = requests.ReadTimeout()
    if fault == "repeal_current":
        current.append(OLD)
    if fault == "repeal_id_error":
        replies["ID:10"] = EMPTY
    if fault == "repeal_id_success":
        replies["ID:10"] = detail(OLD)
    if fault == "repeal_id_html":
        replies["ID:10"] = b"<html><body>Unavailable</body></html>"
    if fault == "repeal_wrong_day":
        history[1] = REPEAL | {"공포일자": OLD["공포일자"]}
    if fault == "unrelated_control":
        current.remove(CONTROL)
    prior = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo)
    with pytest.raises((RuntimeError, SystemExit, requests.RequestException)):
        run("history")
    assert not cache.load_no_result_serials() and cache.get_detail("311", historical=True) is None
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo) == prior


@pytest.mark.parametrize("mode", ["history", "daily"])
def test_unavailable_amendment_with_no_current_row_stays_pending(upstream, mode):
    run, repo, replies, _, history, current = upstream
    current.remove(NEW)
    replies["ID:10"] = ABSENT
    before = next(repo.rglob("본문.md")).read_bytes()
    result = run(mode)
    assert cache.get_detail("311", historical=True) is None and not cache.load_no_result_serials()
    assert "311" not in checkpoint.get_processed_ids()
    assert before in [p.read_bytes() for p in repo.rglob("본문.md")]
    if mode == "daily":
        assert result["deferred"] == 1 and not result["missing"] and not result["fetch_errors"]
    current.append(NEW)
    replies["311"] = detail(NEW)
    result = run(mode)
    assert cache.get_detail("311", historical=True) == detail(NEW)
    if mode == "daily":
        assert result["committed"] == 1 and result["covered"] == result["required"]


def test_older_unpublished_archive_does_not_hide_a_new_gap(upstream):
    run, _, replies, _, history, _ = upstream
    older = OLD | {"자치법규일련번호": "309", "공포일자": "20250401"}
    history.append(older)
    replies["309"] = detail(older)
    run("history")
    assert cache.get_detail("311", historical=True) is None
    assert cache.get_detail("309", historical=True) == detail(older)


def omnibus(upstream):
    _, _, replies, _, history, current = upstream
    parent = NEW | {"자치법규ID": "70", "제개정구분명": "일괄개정", "자치법규명": "예시 변경 조례"}
    sibling = CONTROL | {"자치법규일련번호": "420", "자치법규ID": "21", "자치법규명": "다른 조례"}
    history[1] = parent
    current.remove(NEW)
    current.append(sibling)
    history.append(sibling)
    replies.update({"ID:70": ABSENT, "420": detail(sibling)})
    return parent


@pytest.mark.parametrize("mode", ["history", "daily"])
def test_only_unpublished_omnibus_is_checked_against_copromulgated_documents(upstream, mode):
    run, repo, replies, calls, _, _ = upstream
    parent = omnibus(upstream)
    result = run(mode)
    assert cache.get_detail("311", historical=True) is None and not cache.load_no_result_serials()
    assert calls.count("311") == 2 and calls.count("410") >= 2 and calls.count("420") >= 2
    if mode == "daily":
        assert result["committed"] == 2 and result["deferred"] == 1 and not result["missing"]
    replies["311"] = detail(parent)
    result = run(mode)
    assert cache.get_detail("311", historical=True) == detail(parent)
    if mode == "daily":
        assert result["committed"] == 1 and result["covered"] == result["required"]


@pytest.mark.parametrize("fault", ["one_witness", "same_identity", "different_number", "current",
                                   "unknown_kind", "empty_control", "id_absence_missing"])
def test_unconfirmed_omnibus_is_not_automatically_deferred(upstream, fault):
    run, _, replies, _, history, current = upstream
    parent = omnibus(upstream)
    if fault == "one_witness":
        current.pop()
    if fault == "same_identity":
        current[-1] = current[-1] | {"자치법규ID": CONTROL["자치법규ID"]}
    if fault == "different_number":
        current[-1] = current[-1] | {"공포번호": "98"}
    if fault == "current":
        current.append(parent)
    if fault == "unknown_kind":
        history[1] = parent | {"제개정구분명": "제정"}
    if fault == "empty_control":
        replies["420"] = f"<LawService>{fields(current[-1])}</LawService>".encode()
    if fault == "id_absence_missing":
        replies["ID:70"] = EMPTY
    with pytest.raises((RuntimeError, SystemExit, requests.RequestException)):
        run("history")
    assert cache.get_detail("311", historical=True) is None and not cache.load_no_result_serials()


@pytest.mark.parametrize("with_later", [False, True])
def test_empty_amendment_cannot_replace_published_text(upstream, tmp_path, with_later):
    run, repo, replies, _, history, current = upstream
    if with_later:
        missing_amendment(upstream)
    previous = next(repo.rglob("본문.md"))
    before = previous.read_bytes()
    empty = (f"<LawService>{fields(NEW)}<조문/><부칙/><별표><별표단위>"
             "<별표제목>별지 제1호서식</별표제목></별표단위></별표></LawService>").encode()
    replies["311"] = empty
    outcome = run("daily")
    assert outcome["committed"] == 1 and outcome["missing"] == outcome["fetch_errors"] == 0
    assert outcome["deferred"] == 1 + int(with_later) and outcome.get("metadata_only", 0) == 0
    assert previous.read_bytes() == before and cache.get_detail("311", historical=True) == empty
    assert "311" in (tmp_path / "summary").read_text()
    assert run("daily")["committed"] == 0
    replies["311"] = detail(NEW)
    result = run("daily")
    assert result["committed"] == 1 + int(with_later) and not result["deferred"]
    assert previous.read_bytes() != before and cache.get_detail("311", historical=True) == detail(NEW)
    assert empty in [p.read_bytes() for p in (cache.CACHE_DIR / "superseded/311").glob("*.xml")]
    assert run("daily")["committed"] == 0


def test_addendum_only_is_not_mistaken_for_complete_text_loss(upstream):
    run, _, replies, _, _, _ = upstream
    replies["311"] = (f"<LawService>{fields(NEW)}<조문/><부칙><부칙단위>"
                      "<부칙내용>이 규칙은 공포한 날부터 시행한다.</부칙내용></부칙단위></부칙></LawService>").encode()
    stats = run("daily")
    assert stats["committed"] == 2 and not stats["deferred"] and not stats.get("metadata_only")


@pytest.mark.parametrize("mode", ["history", "daily"])
def test_pending_error_cannot_become_a_negative_cache_hit(upstream, mode):
    run, repo, replies, _, _, _ = upstream
    run(mode)
    assert cache.load_unresolved()["311"]["sha256"] == hashlib.sha256(EMPTY).hexdigest()
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo)
    replies["311"] = ABSENT
    if mode == "daily":
        assert run(mode)["fetch_errors"] == 1
    else:
        with pytest.raises(SystemExit):
            run(mode)
    assert not cache.load_no_result_serials()
    assert "311" in cache.load_unresolved() and not cache.get_detail("311", historical=True)
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo) == head
    replies["311"] = detail(NEW)
    run(mode)
    assert "311" not in cache.load_unresolved() and cache.get_detail("311", historical=True) == detail(NEW)


def test_pending_identity_change_cannot_publish_a_different_revision(upstream):
    run, repo, replies, _, history, current = upstream
    run("daily")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo)
    other = NEW | {"자치법규ID": "999"}
    current[0] = history[1] = other
    replies["311"] = detail(other)
    with pytest.raises(RuntimeError):
        run("daily")
    assert cache.get_detail("311", historical=True) is None
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo) == head


def test_disappeared_pending_issuance_cannot_be_bypassed_by_a_successor(upstream):
    run, repo, replies, _, history, current = upstream
    run("daily")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo)
    history[1] = current[0] = NEXT
    replies["312"] = detail(NEXT)
    with pytest.raises(RuntimeError, match="311"):
        run("daily")
    assert "311" in cache.load_unresolved()
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo) == head


def test_repeated_row_in_title_history_cannot_hide_a_successor(upstream, monkeypatch):
    run, _, replies, _, history, _ = upstream
    history.append(NEXT)
    replies["312"] = detail(NEXT)
    search = source_errors.search_ordinances

    def repeated(**kwargs):
        page = search(**kwargs)
        if kwargs["query"] and kwargs["nw"] == "2":
            page["ordinances"] = [OLD, NEW, NEW]
        return page

    monkeypatch.setattr(source_errors, "search_ordinances", repeated)
    with pytest.raises(RuntimeError, match="311"):
        run("daily")
    assert not cache.load_unresolved()


@pytest.mark.parametrize("changed", [False, True])
def test_confirmation_requires_consistent_date_pages(upstream, monkeypatch, changed):
    run, _, _, _, _, _ = upstream
    search = source_errors.search_ordinances
    pages = []

    def paginated(**kwargs):
        if not kwargs["date_range"] or kwargs["nw"] != "2":
            return search(**kwargs)
        page = kwargs["page"]
        pages.append(page)
        filler = [OLD | {"자치법규일련번호": str(1000 + i)} for i in range(500)]
        return {"page": page, "totalCnt": 502 + int(changed and page == 2),
                "ordinances": filler if page == 1 else [NEW, CONTROL]}

    monkeypatch.setattr(source_errors, "search_ordinances", paginated)
    if changed:
        with pytest.raises(RuntimeError, match="Incomplete"):
            run("daily")
        assert pages == [1, 2] * 3
        assert not cache.load_unresolved()
    else:
        assert run("daily")["deferred"] == 1
        assert pages == [1, 2]
        assert "311" in cache.load_unresolved()


@pytest.mark.parametrize("field,value", [
    ("공포번호", "121"), ("시행일자", "20271231"), ("지자체기관명", "경기도 예시군"), ("자치법규명", "다른 규칙"),
])
def test_recovery_requires_the_listed_issuance_even_if_serial_is_correct(upstream, field, value):
    run, repo, replies, _, _, _ = upstream
    run("daily")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo)
    replies["311"] = detail(NEW | {field: value})
    assert run("daily")["fetch_errors"] == 1
    assert "311" in cache.load_unresolved()
    assert cache.get_detail("311", historical=True) is None
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo) == head


def test_alternate_matches_the_audited_title_despite_repeated_spaces(upstream):
    run, _, replies, _, history, current = upstream
    current[0] = history[1] = NEW | {"자치법규명": NEW["자치법규명"].replace(" 예시", "  예시")}
    replies["ID:10"] = detail(NEW)
    assert run("daily")["committed"] == 2
    assert cache.get_detail("311", historical=True) == detail(NEW)


@pytest.mark.parametrize("separator,accepted", [("\n", True), ("\r\n", True), (" ", False), ("\n ", False)])
def test_alternate_may_join_an_xml_title_only_at_an_actual_line_break(upstream, separator, accepted):
    run, repo, replies, _, history, current = upstream
    current[0] = history[1] = NEW | {"자치법규명": "예시규칙"}
    row = NEW | {"자치법규명": f"예시{separator}규칙"}
    raw = (f"<LawService><자치법규기본정보>{fields(row)}</자치법규기본정보>"
           "<조><조문번호>1</조문번호><조내용>제1조 본문</조내용></조></LawService>").encode()
    replies["ID:10"] = raw
    stats = run("daily")
    assert stats["fetch_errors"] == (0 if accepted else 1)
    assert cache.get_detail("311", historical=True) == (raw if accepted else None)
    if accepted:
        assert stats["committed"] == 2
        assert len(list(repo.rglob("예시 규칙/본문.md"))) == 1


def test_pending_xml_retries_leave_room_for_new_revisions_in_one_slot_batches(upstream):
    run, _, _, calls, _, _ = upstream
    run("single")
    run("single")
    assert calls.count("311") == 4 and cache.get_detail("410", historical=True) is None
    run("single")
    assert calls.count("311") == 4 and cache.get_detail("410", historical=True) == detail(CONTROL)
    run("single")
    assert calls.count("311") == 6 and "311" in cache.load_unresolved()
