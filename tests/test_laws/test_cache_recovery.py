"""Recovery must preserve good law XML and account for historical source gaps."""

import hashlib
import json
import sys

import pytest
import responses

from core.config import LAW_API_BASE
from core.counter import Counter
from core.throttle import Throttle
from laws import api_client, cache, fetch_cache

URL = f"{LAW_API_BASE}/lawService.do"
GOOD = ('<법령 법령키="0012020123100001"><기본정보><법령ID>001</법령ID>'
        '<법령명_한글>법</법령명_한글><공포일자>20201231</공포일자><공포번호>00001</공포번호>'
        '<법종구분>법률</법종구분></기본정보><조문><조문단위><조문내용>본문</조문내용></조문단위></조문></법령>').encode()
ERROR_PAGE = ('<html xmlns="http://www.w3.org/1999/xhtml">'
              '<head><title>국가법령정보센터 | 오류페이지</title></head>'
              '<body><h2>:: 페이지를 찾을수 없습니다.</h2></body></html>').encode()
PARSING_PAGE = ('<html xmlns="http://www.w3.org/1999/xhtml">'
                '<head><title>Error</title><script>alert("XML 파싱중 오류 발생");history.back();</script></head>'
                '<body/></html>').encode()


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(api_client, "LAW_API_KEY", "test")
    monkeypatch.setattr(api_client, "_throttle", Throttle(0))
    monkeypatch.setattr("time.sleep", lambda _: None)


@pytest.mark.parametrize("bad", [
    b"<broken", b"<error/>", "<Law>일치하는 법령이 없습니다.</Law>".encode(),
    b'<?xml version="1.0" encoding="broken-encoding"?><law/>', PARSING_PAGE,
    GOOD.replace(b"20201231", b"20211231", 1),
])
@responses.activate
def test_cached_document_is_verified_before_skipping(tmp_path, bad):
    cache.put_detail("123", bad)
    responses.add(responses.GET, URL, body=GOOD)
    counter = Counter()
    fetch_cache._fetch_detail_task("123", "", counter)
    fetch_cache._fetch_detail_task("123", "", counter)
    assert counter.snapshot() == (1, 1, 0)
    assert cache.get_detail("123") == GOOD and len(responses.calls) == 1
    archived = tmp_path / "superseded/laws/123" / (hashlib.sha256(bad).hexdigest() + ".xml")
    assert archived.read_bytes() == bad


@pytest.mark.parametrize("bad", [
    b"<error/>", "<Law>일치하는 법령이 없습니다.</Law>".encode(), GOOD.replace(b"00001", b"00002", 1),
])
@responses.activate
def test_api_error_cannot_poison_cache(bad):
    responses.add(responses.GET, URL, body=bad)
    with pytest.raises(RuntimeError):
        api_client.get_law_detail("123")
    assert cache.get_detail("123") is None


@pytest.mark.parametrize("condition", [
    "confirmed", "parsing_page", "unlisted", "published", "pending", "current", "new", "recent",
    "inconsistent", "service_outage", "wrong_control", "wrong_number", "unknown_html", "no_repository",
])
@responses.activate
def test_only_verified_preexisting_unpublished_history_can_remain_pending(tmp_path, monkeypatch, condition):
    args = ["laws.fetch_cache", "--workers", "1"]
    if condition != "no_repository":
        args += ["--law-repo", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    baseline = tmp_path / "laws_initial_history_only.json"
    baseline.write_text(json.dumps([] if condition == "new" else ["123"]))
    published = {"321", "123"} if condition == "published" else {"321"}
    monkeypatch.setattr(fetch_cache, "_recover_repo_history_msts", lambda *a, **kw: published)
    row = {"법령일련번호": "321", "법령명한글": "법", "공포일자": "20201231", "현행연혁코드": "현행",
           "공포번호": "00001", "법령구분": "법률"}
    old = dict(row, 법령일련번호="123", 공포일자="19400919", 현행연혁코드="시행예정" if condition == "pending" else "연혁")
    if condition == "recent":
        old["공포일자"] = "20270101"
    monkeypatch.setattr(fetch_cache, "fetch_all_msts", lambda: [row, old] if condition == "current" else [row])
    monkeypatch.setattr(fetch_cache, "get_law_history", lambda *a, **kw: [row, old])
    cache.put_history("법", [old, row])
    cache.put_detail("123", PARSING_PAGE)
    cache.put_detail("321", GOOD)
    inventory = {"321": row}
    if condition != "unlisted":
        inventory["123"] = old
    monkeypatch.setattr(fetch_cache, "fetch_history_inventory", lambda: inventory)

    def serve(request):
        if "MST=321" in request.url:
            if condition == "service_outage":
                return 500, {}, ERROR_PAGE
            if condition == "wrong_number":
                return 200, {}, GOOD.replace(b"00001", b"00002")
            return 200, {}, GOOD.replace(b"20201231", b"20201130") if condition == "wrong_control" else GOOD
        if condition == "unknown_html":
            return 500, {}, b"<html/>"
        if condition == "parsing_page" or (condition == "inconsistent" and len(responses.calls)):
            return 200, {}, PARSING_PAGE
        return 500, {}, ERROR_PAGE

    responses.add_callback(responses.GET, URL, callback=serve)
    if condition in {"confirmed", "parsing_page"}:
        fetch_cache.main()
        assert len(responses.calls) == 3
        assert cache.get_detail("123") is None
        assert next((tmp_path / "superseded/laws/123").glob("*.xml")).read_bytes() == PARSING_PAGE
        summary = (tmp_path / "summary").read_text()
        assert "123" in summary and "321" in summary and "retry" in summary
        responses.reset()
        responses.add(responses.GET, URL, body=GOOD.replace(b"20201231", b"19400919"))
        fetch_cache.main()
        assert b"19400919" in cache.get_detail("123")
    else:
        with pytest.raises((RuntimeError, SystemExit)):
            fetch_cache.main()
        assert cache.get_detail("123") == PARSING_PAGE
    assert json.loads(baseline.read_text()) == ([] if condition == "new" else ["123"])
    assert cache.get_detail("321") == GOOD


@responses.activate
def test_mixed_law_failures_do_not_authorize_a_history_gap():
    responses.add(responses.GET, URL, body=b"<broken")
    responses.add(responses.GET, URL, status=500, body=ERROR_PAGE)
    counter = Counter()
    assert fetch_cache._fetch_detail_task("123", "", counter, archived=True) is None
    assert counter.snapshot() == (0, 0, 1)
    assert not cache.get_detail("123")


@responses.activate
def test_law_key_without_articles_does_not_prove_a_complete_response():
    short = GOOD.split("<조문>".encode())[0] + "</법령>".encode()
    responses.add(responses.GET, URL, body=short)
    with pytest.raises(RuntimeError):
        api_client.get_law_detail("123")
    assert cache.get_detail("123") is None


@pytest.mark.parametrize("interrupted", [True, False])
@responses.activate
def test_only_delivered_identical_law_pages_confirm_a_source_gap(interrupted):
    import requests

    first = requests.ReadTimeout() if interrupted else b"<html>maintenance</html>"
    responses.add(responses.GET, URL, body=first)
    responses.add(responses.GET, URL, status=500, body=ERROR_PAGE)
    responses.add(responses.GET, URL, body=requests.exceptions.ChunkedEncodingError())
    responses.add(responses.GET, URL, status=500, body=ERROR_PAGE)
    if interrupted:
        with pytest.raises(api_client.RepeatedDetailFailure):
            api_client.get_law_detail("123")
        assert len(responses.calls) == 4
    else:
        with pytest.raises(requests.HTTPError):
            api_client.get_law_detail("123")
    assert cache.get_detail("123") is None
