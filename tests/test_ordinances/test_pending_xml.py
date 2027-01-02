"""A missing upstream file can delay a revision, never prove a repeal or supply text."""

import hashlib
import subprocess
import sys

import pytest
import requests

from ordinances import api_client, cache, checkpoint, deferred_revisions, fetch_cache, update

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
        extra = {"current": [], "history": ["--history"], "partial": ["--limit", "1"]}[mode]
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
