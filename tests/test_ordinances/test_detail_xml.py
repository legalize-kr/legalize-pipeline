"""Exercise raw malformed details through fetch, cache, import and the compiler input contract."""

from datetime import date
from xml.etree import ElementTree

import pytest
import requests

from ordinances import api_client, cache, checkpoint, converter, deferred_revisions, detail_failure_allowlist, fetch_cache

DETAIL = """<LawService><자치법규기본정보>
<자치법규ID>101</자치법규ID><자치법규일련번호>702</자치법규일련번호>
<지자체기관명>경상북도 경주시</지자체기관명><자치법규명>경주시 예시 조례</자치법규명>
<자치법규종류>C0001</자치법규종류><공포일자>20241227</공포일자><시행일자>20241227</시행일자>
<담당부서명>시민봉사과&lt;/br&gt;테스트중</담당부서명><제개정정보>일부개정</제개정정보>
</자치법규기본정보><조문><조><조문번호>000100</조문번호><조문여부>Y</조문여부>
<조내용><![CDATA[제1조 앞</br>뒤]]></조내용></조></조문>
<개정문><개정문내용><![CDATA[앞]]>
<![CDATA[남겨야 할 내용]]>
<![CDATA[]]>
</개정문내용></개정문></LawService>"""
NUL = DETAIL.replace("내용]]>", "내용\0\0]]>")
BREAK = DETAIL.replace("&lt;/br&gt;", "</br>")
ROW = {"자치법규ID": "101", "자치법규일련번호": "702", "공포일자": "20241227", "제개정구분명": "일부개정"}


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "history")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr("core.source_xml.time.sleep", lambda _: None)
    monkeypatch.setattr(api_client._throttle, "wait", lambda: None)


@pytest.mark.parametrize("text", [NUL, BREAK])
def test_detail_recovery_preserves_source_and_article_text(text, isolated, monkeypatch):
    raw = text.encode()
    with pytest.raises(ElementTree.ParseError):
        ElementTree.fromstring(raw)
    calls = []

    def request(url, params, timeout):
        calls.append(params["MST"])
        response = requests.Response()
        response.status_code, response._content = 200, raw
        return response

    monkeypatch.setattr(requests, "get", request)
    counter = fetch_cache.fetch_details([ROW], workers=1)
    assert counter.snapshot() == (0, 1, 0)
    assert calls == ["702"]
    assert cache.get_detail("702", historical=True) == raw
    assert cache.matches_detail(raw, "101", "702", ROW, require_text=True)
    assert not fetch_cache.missing_detail_entries([ROW])
    assert api_client.get_ordinance_detail("101", mst="702") == raw
    assert not cache.load_no_result_serials() and "702" in checkpoint.get_processed_ids()
    assert converter.xml_to_markdown(raw) == converter.xml_to_markdown(DETAIL)
    detail = converter.parse_ordinance_xml(text)
    assert detail["metadata"]["담당부서"] == "시민봉사과</br>테스트중"
    assert detail["articles"][0]["조문내용"] == "제1조 앞</br>뒤"
    assert deferred_revisions.attachment_locator_fingerprint(raw) == deferred_revisions.attachment_locator_fingerprint(
        DETAIL.encode()
    )


@pytest.mark.parametrize("bad", [
    NUL.replace("내용\0\0", "내\0\0용"),
    NUL.replace("\0\0", "\0"),
    NUL.replace("\0\0", "\0\0\0"),
    NUL.replace("남겨야 할 내용", "").replace("[앞]]", "[]]"),
    NUL.replace("개정문내용", "다른내용"),
    NUL.replace("개정문>", "기타>"),
    NUL.replace("<![CDATA[]]>", "<![CDATA[나머지]]>"),
    NUL.replace("앞</br>뒤", "앞\0뒤"),
    NUL.replace("</개정문내용>", "<자식/></개정문내용>"),
    NUL.replace("LawService", "Error"),
    NUL.replace("702", ""),
    NUL.replace("702", "70<x/>2"),
    NUL.replace("702", "702</자치법규일련번호><자치법규일련번호>703"),
    NUL.replace("</자치법규기본정보>", "</자치법규기본정보><자치법규기본정보/>"),
    NUL.replace("<조문>", "<자치법규ID>101</자치법규ID><조문>"),
    NUL.replace("<![CDATA[남겨야 할 내용", "내용"),
    NUL.replace("제1조 앞</br>뒤", " "),
    NUL.replace("조내용", "다른본문"),
    NUL.replace("</조내용>", "<br/>본문</조내용>"),
    BREAK.replace("앞</br>뒤", "앞\x05뒤"),
    DETAIL.replace("뒤]]>", "뒤\0\0]]>"),
    DETAIL.replace("<개정문>", "<!-- <![CDATA[내용\0\0]]> --><개정문>"),
    BREAK.replace("담당부서명", "부서"),
    BREAK.replace("자치법규기본정보", "다른부모"),
    BREAK.replace("시민봉사과", ""),
    BREAK.replace("테스트중", "</br>다음"),
    BREAK.replace("조문번호>", "조문번호X>", 1),
    BREAK.replace("남겨야 할 내용", "내용\0\0"),
    BREAK.replace("시민봉사과", "시민봉사과<x/>"),
    "<!DOCTYPE LawService>" + BREAK,
])
def test_unknown_damage_is_rejected_without_modifying_the_cache(bad):
    with pytest.raises(ElementTree.ParseError):
        converter.parse_ordinance_xml(bad.encode())
    assert not cache.matches_detail(bad.encode(), "101", "702", ROW)


def test_valid_xml_literals_remain_untouched():
    text = DETAIL.replace("앞</br>뒤", "<담당부서명>앞</br>뒤</담당부서명>")
    assert converter.parse_ordinance_xml(text)["articles"][0]["조문내용"] == "제1조 <담당부서명>앞</br>뒤</담당부서명>"


def test_expired_ordinance_errors_can_be_fetched_again(isolated, monkeypatch):
    class Today(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 2)

    monkeypatch.setattr(detail_failure_allowlist, "date", Today)
    errors = detail_failure_allowlist.load_allowlist()
    serials = {s for s, x in errors.items() if x["reason"] == "upstream_malformed_xml"}
    assert serials
    assert not any(detail_failure_allowlist.is_listed(s, today=date(2027, 1, 2)) for s in serials)
    entries = [ROW | {"자치법규일련번호": s} for s in sorted(serials)]
    assert fetch_cache.missing_detail_entries(entries) == entries


def test_recovered_repeal_can_have_no_articles():
    raw = NUL.replace("일부개정", "폐지").replace("제1조 앞</br>뒤", "")
    detail = converter.parse_ordinance_xml(raw)
    assert detail["metadata"]["제개정구분"] == "폐지"


def test_invalid_utf8_is_not_repaired():
    with pytest.raises(ElementTree.ParseError):
        converter.parse_ordinance_xml(BREAK.encode().replace(b"101", b"\xff"))


@pytest.mark.parametrize("text", [
    NUL.replace("702", "703"),
    BREAK.replace("101", "102"),
    NUL.replace("20241227", "20241228"),
    BREAK.replace("일부개정", "폐지"),
    NUL.replace("<LawService>", "<LawService><retMsg>오류</retMsg>"),
])
def test_recovery_cannot_override_a_listed_revision(text, isolated, monkeypatch):
    previous = DETAIL.encode()
    cache.put_detail("702", previous, historical=True)

    def request(url, params, timeout):
        response = requests.Response()
        response.status_code, response._content = 200, text.encode()
        return response

    monkeypatch.setattr(requests, "get", request)
    with pytest.raises(RuntimeError):
        api_client.get_ordinance_detail("101", mst="702", refresh=True, publication_entry=ROW)
    assert cache.get_detail("702", historical=True) == previous
    assert not cache.load_no_result_serials() and not checkpoint.get_processed_ids()
