"""Exercise the real API clients and cache boundary for every XML endpoint."""

import hashlib
from xml.etree import ElementTree

import pytest
import responses

from admrules import api_client as rules
from core.config import LAW_API_BASE
from core.throttle import Throttle
from laws import api_client as laws
from ordinances import api_client as ordinances
from precedents import api_client as precedents

SEARCH = f"{LAW_API_BASE}/lawSearch.do"
DETAIL = f"{LAW_API_BASE}/lawService.do"
BROKEN = b"<private>" + b"\n" * 1351 + b"  \x01</private>"
ENCODING = b'<?xml version="1.0" encoding="not-an-encoding"?><root/>'
SEARCHES = [
    (laws.search_laws, "LawSearch", "law", "laws", "법령일련번호"),
    (precedents.search_precedents, "PrecSearch", "prec", "precedents", "판례일련번호"),
    (rules.search_admrules, "AdmRulSearch", "admrul", "admrules", "행정규칙일련번호"),
    (ordinances.search_ordinances, "OrdinSearch", "law", "ordinances", "자치법규ID"),
]
DETAILS = [
    (laws, laws.get_law_detail, "<법령><기본정보><법령ID>77</법령ID><법령명_한글>법</법령명_한글>"
     "<법령일련번호>123</법령일련번호></기본정보></법령>"),
    (precedents, precedents.get_precedent_detail, "<PrecService><판례정보일련번호>123</판례정보일련번호>"
     "<사건명>판결</사건명><판례내용>본문</판례내용></PrecService>"),
    (rules, rules.get_admrule_detail, "<AdmRulService><행정규칙일련번호>123</행정규칙일련번호>"
     "<행정규칙ID>77</행정규칙ID></AdmRulService>"),
    (ordinances, ordinances.get_ordinance_detail, "<LawService><자치법규ID>123</자치법규ID>"
     "<자치법규일련번호>77</자치법규일련번호></LawService>"),
]


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr(rules, "sleep", lambda _: None)
    for api, _, _ in DETAILS:
        monkeypatch.setattr(api, "_throttle", Throttle(0))
        monkeypatch.setattr(api, "LAW_API_KEY", "private-key")
        key = "PREC_CACHE_DIR" if api is precedents else "CACHE_DIR"
        monkeypatch.setattr(api.cache, key, tmp_path / api.__name__)


@pytest.mark.parametrize("search,root,row,key,field", SEARCHES)
@pytest.mark.parametrize("bad", [BROKEN, ENCODING, b"", b"<unknown/>", b"<bad"])
@responses.activate
def test_repeat_malformed_page_and_read_highlighted_serial(search, root, row, key, field, bad, caplog):
    good = (f"<{root}><page>7</page><totalCnt>601</totalCnt><{row}>"
            f'<{field}>00<strong class="tbl_tx_type">1</strong>23</{field}>'
            f"</{row}></{root}>").encode()
    for raw in (bad, good):
        responses.add(responses.GET, SEARCH, body=raw)
    result = search(query="private-query", page=7, display=100)
    assert result[key][0][field] == "00123"
    assert len(responses.calls) == 2 and responses.calls[0].request.url == responses.calls[1].request.url
    assert "private" not in caplog.text
    assert "page=7" in caplog.text and hashlib.sha256(bad).hexdigest() in caplog.text


@pytest.mark.parametrize("search,root,row,key,field", SEARCHES)
@pytest.mark.parametrize("invalid", [
    "<totalCnt>0</totalCnt><page>2</page>", "<page>1</page>", "<totalCnt>-1</totalCnt><page>1</page>",
    "<page>1</page><totalCnt>0</totalCnt><resultCode>99</resultCode><resultMsg>error</resultMsg>",
    "<page>1</page><totalCnt>0</totalCnt><retMsg>인증 실패</retMsg>",
])
@responses.activate
def test_invalid_200_never_means_empty_inventory(search, root, row, key, field, invalid):
    responses.add(responses.GET, SEARCH, body=f"<{root}>{invalid}</{root}>".encode())
    with pytest.raises(RuntimeError):
        search()
    assert len(responses.calls) <= 6


@pytest.mark.parametrize("api,read,xml", DETAILS)
@pytest.mark.parametrize("bad", [BROKEN, ENCODING, b"<truncated>", b"\xef\xbb\xbf"])
@responses.activate
def test_recheck_before_caching_original_detail(api, read, xml, bad, caplog):
    good = b"\xef\xbb\xbf" + xml.encode()
    for raw in (bad, good):
        responses.add(responses.GET, DETAIL, body=raw)
    read("123")
    assert api.cache.get_detail("123") == good and len(responses.calls) == 2
    assert "123" in caplog.text and hashlib.sha256(bad).hexdigest() in caplog.text
    assert "private" not in caplog.text
    if bad == BROKEN:
        assert "position=(1352, 2)" in caplog.text


@pytest.mark.parametrize("api,read,xml", DETAILS)
@responses.activate
def test_corrupt_cache_is_refetched_and_cannot_be_replaced_by_different_serial(api, read, xml):
    api.cache.put_detail("123", ENCODING)
    wrong = xml.replace(">123<", ">999<").encode()
    responses.add(responses.GET, DETAIL, body=wrong)
    with pytest.raises(RuntimeError):
        read("123")
    assert api.cache.get_detail("123") == ENCODING
    responses.reset()
    responses.add(responses.GET, DETAIL, body=xml.encode())
    read("123")
    assert api.cache.get_detail("123") == xml.encode()
    read("123")
    assert len(responses.calls) == 1


@pytest.mark.parametrize("api,read,xml", DETAILS)
@responses.activate
def test_persistent_corruption_keeps_previous_detail(api, read, xml):
    api.cache.put_detail("123", xml.encode())
    responses.add(responses.GET, DETAIL, body=BROKEN)
    with pytest.raises(ElementTree.ParseError):
        read("123", **({"live": True} if api is laws else {"refresh": True}))
    assert len(responses.calls) == 2 and api.cache.get_detail("123") == xml.encode()


@pytest.mark.parametrize("api,read,kind", [
    (precedents, precedents.get_precedent_detail, "판례"),
    (ordinances, ordinances.get_ordinance_detail, "자치법규"),
    (rules, rules.get_admrule_detail, "행정규칙"),
])
@pytest.mark.parametrize("conflict", [True, False])
@responses.activate
def test_unconfirmed_absence_is_never_negative_evidence(api, read, kind, conflict):
    if conflict:
        responses.add(responses.GET, DETAIL, body=BROKEN)
    particle = "이" if kind == "행정규칙" else "가"
    extra = "" if conflict else "<reason>temporary failure</reason>"
    responses.add(responses.GET, DETAIL, body=f"<Law>일치하는 {kind}{particle} 없습니다.{extra}</Law>".encode())
    with pytest.raises(RuntimeError) as exc:
        read("123")
    assert not isinstance(exc.value, api.NoResultError)
    assert api.cache.get_detail("123") is None


@pytest.mark.parametrize("api,read,xml", DETAILS)
@responses.activate
def test_quota_counts_every_transport_and_parse_attempt(api, read, xml):
    from core import quota_budget

    for status, raw in [(502, b""), (200, BROKEN), (200, xml.encode())]:
        responses.add(responses.GET, DETAIL, status=status, body=raw)
    read("123")
    assert quota_budget.used_today() == len(responses.calls) == 3


@pytest.mark.parametrize("search,root,row,key,field", SEARCHES)
@responses.activate
def test_attempts_cannot_use_reserved_quota(search, root, row, key, field, monkeypatch):
    from functools import partial

    from core import quota_budget

    guard = partial(quota_budget.ensure_headroom, daily_budget=10)
    monkeypatch.setattr(quota_budget, "ensure_headroom", guard)
    quota_budget.record_requests(6, corpus="another")
    token = rules.request_guard.set(guard)
    try:
        responses.add(responses.GET, SEARCH, body=BROKEN)
        with pytest.raises(quota_budget.DailyQuotaExhausted):
            search()
    finally:
        rules.request_guard.reset(token)
    assert quota_budget.used_today() == 7 and len(responses.calls) == 1


@pytest.mark.parametrize("cached", [ENCODING, "<Law>일치하는 판례가 없습니다.</Law>".encode()])
@responses.activate
def test_precedent_task_recovers_an_unusable_file_before_skipping(cached):
    from core.counter import Counter
    from precedents import fetch_cache

    xml = ("<PrecService><판례정보일련번호>123</판례정보일련번호>"
           "<판례내용>복구된 판결</판례내용></PrecService>").encode()
    precedents.cache.put_detail("123", cached)
    responses.add(responses.GET, DETAIL, body=xml)
    counts = Counter()
    for _ in range(2):
        fetch_cache._fetch_detail_task("123", counts)
    assert counts.snapshot() == (1, 1, 0)
    assert precedents.cache.get_detail("123") == xml and not precedents.cache.load_no_result_ids()
    assert len(responses.calls) == 1


@responses.activate
def test_valid_precedent_body_cannot_be_lost_to_metadata_only():
    short = "<PrecService><판례정보일련번호>123</판례정보일련번호><사건명>판결</사건명></PrecService>"
    prior = short.replace("</PrecService>", "<판례내용>원문</판례내용></PrecService>").encode()
    precedents.cache.put_detail("123", prior)
    responses.add(responses.GET, DETAIL, body=short.encode())
    with pytest.raises(RuntimeError):
        precedents.get_precedent_detail("123", refresh=True)
    assert precedents.cache.get_detail("123") == prior


@pytest.mark.parametrize("api,read,xml", DETAILS)
@responses.activate
def test_payload_error_with_embedded_private_values_is_safe(api, read, xml, caplog):
    bad = xml.replace(">", "><result>실패</result><msg>OC=private-key</msg>", 1)
    responses.add(responses.GET, DETAIL, body=bad.encode())
    with pytest.raises(RuntimeError) as exc:
        read("123")
    assert "private" not in str(exc.value) + caplog.text
    assert api.cache.get_detail("123") is None


@pytest.mark.parametrize("extra", ["<script>extra</script>", "<title>Error</title>", "<message>Error</message>"])
def test_mixed_xhtml_error_cannot_defer_a_revision(extra):
    from core.source_xml import xml_error_page

    page = ('<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Error</title>'
            f'<script>alert("XML 파싱중 오류 발생");history.back();</script>{extra}</head><body/></html>')
    assert not xml_error_page(page.encode())


@pytest.mark.parametrize("cached", [BROKEN, DETAILS[1][2].replace("123", "456").encode()], ids=["broken", "wrong_id"])
@pytest.mark.parametrize("refresh", [False, True])
@responses.activate
def test_precedent_no_match_cannot_confirm_a_damaged_cache(cached, refresh):
    from core.counter import Counter
    from precedents import fetch_cache

    precedents.cache.put_detail("123", cached)
    responses.add(responses.GET, DETAIL, body="<Law>일치하는 판례가 없습니다.</Law>".encode())
    counts = Counter()
    fetch_cache._fetch_detail_task("123", counts, refresh=refresh)
    assert counts.snapshot() == (0, 0, 1)
    assert precedents.cache.get_detail("123") == cached and not precedents.cache.load_no_result_ids()
    assert len(responses.calls) == 1
