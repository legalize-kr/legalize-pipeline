"""Tests for precedents/api_client.py."""

from pathlib import Path

import pytest
import responses as responses_lib

import precedents.cache as prec_cache
import precedents.api_client as prec_api

LAW_API_BASE = "https://www.law.go.kr/DRF"
FIXTURES_DIR = Path(__file__).parent.parent / "fixtures"


@pytest.fixture(autouse=True)
def patch_prec_cache_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(prec_cache, "PREC_CACHE_DIR", tmp_path / "precedent")


@pytest.fixture(autouse=True)
def patch_api_key(monkeypatch):
    monkeypatch.setattr(prec_api, "LAW_API_KEY", "testkey")
    from core.throttle import Throttle
    monkeypatch.setattr(prec_api, "_throttle", Throttle(delay_seconds=0))


@responses_lib.activate
def test_search_precedents_parses_xml():
    xml = (FIXTURES_DIR / "prec_search_response.xml").read_bytes()
    responses_lib.add(responses_lib.GET, f"{LAW_API_BASE}/lawSearch.do", body=xml, status=200)
    result = prec_api.search_precedents()
    assert result["totalCnt"] == 2
    assert len(result["precedents"]) == 2
    assert result["precedents"][0]["판례일련번호"] == "123456"
    assert result["precedents"][0]["법원명"] == "대법원"


@responses_lib.activate
def test_search_precedents_error():
    xml = (FIXTURES_DIR / "prec_error_response.xml").read_bytes()
    responses_lib.add(responses_lib.GET, f"{LAW_API_BASE}/lawSearch.do", body=xml, status=200)
    with pytest.raises(RuntimeError, match="실패"):
        prec_api.search_precedents()


@responses_lib.activate
def test_get_precedent_detail_from_api(tmp_path: Path):
    xml = (FIXTURES_DIR / "prec_detail_response.xml").read_bytes()
    responses_lib.add(responses_lib.GET, f"{LAW_API_BASE}/lawService.do", body=xml, status=200)
    result = prec_api.get_precedent_detail("123456")
    assert result == xml
    # Should now be cached
    cached = prec_cache.get_detail("123456")
    assert cached == xml


@responses_lib.activate
def test_get_precedent_detail_from_cache(tmp_path: Path):
    xml = (FIXTURES_DIR / "prec_detail_response.xml").read_bytes()
    prec_cache.put_detail("123456", xml)
    result = prec_api.get_precedent_detail("123456")
    assert result == xml
    assert len(responses_lib.calls) == 0


@pytest.mark.parametrize("raw", [
    b"<Law>temporarily unavailable</Law>",
    "<PrecService><판례정보일련번호>12</판례정보일련번호></PrecService>".encode(),
])
@responses_lib.activate
def test_unknown_or_mismatched_xml_is_not_a_confirmed_absence(raw):
    responses_lib.add(responses_lib.GET, f"{LAW_API_BASE}/lawService.do", body=raw, status=200)
    with pytest.raises(RuntimeError, match="Invalid precedent detail"):
        prec_api.get_precedent_detail("123456")
    assert prec_cache.get_detail("123456") is None


def test_legacy_cached_no_result_is_not_a_valid_decision():
    prec_cache.put_detail("123456", "<Law>일치하는 판례가 없습니다.</Law>".encode())
    with pytest.raises(prec_api.NoResultError):
        prec_api.get_precedent_detail("123456")


@responses_lib.activate
def test_get_precedent_detail_refresh_bypasses_cache(tmp_path: Path):
    cached = """<?xml version="1.0" encoding="UTF-8"?><PrecService><판례정보일련번호>123456</판례정보일련번호><사건명>old</사건명><판례내용>원문</판례내용></PrecService>""".encode("utf-8")
    refreshed = """<?xml version="1.0" encoding="UTF-8"?><PrecService><판례정보일련번호>123456</판례정보일련번호><사건명>new</사건명><판례내용>수정</판례내용></PrecService>""".encode("utf-8")
    prec_cache.put_detail("123456", cached)
    responses_lib.add(
        responses_lib.GET, f"{LAW_API_BASE}/lawService.do", body=refreshed, status=200
    )

    result = prec_api.get_precedent_detail("123456", refresh=True)

    assert result == refreshed
    assert prec_cache.get_detail("123456") == refreshed
    assert len(responses_lib.calls) == 1


@responses_lib.activate
def test_get_precedent_detail_no_result_raises_and_does_not_cache():
    """Upstream returns <Law>일치하는 판례가 없습니다...</Law> for some IDs.

    These must raise NoResultError and must not be stored in the positive cache.
    """
    bogus = b'<?xml version="1.0" encoding="utf-8"?><Law>\xec\x9d\xbc\xec\xb9\x98\xed\x95\x98\xeb\x8a\x94 \xed\x8c\x90\xeb\xa1\x80\xea\xb0\x80 \xec\x97\x86\xec\x8a\xb5\xeb\x8b\x88\xeb\x8b\xa4.</Law>'
    responses_lib.add(responses_lib.GET, f"{LAW_API_BASE}/lawService.do", body=bogus, status=200)
    with pytest.raises(prec_api.NoResultError) as excinfo:
        prec_api.get_precedent_detail("999999")
    assert excinfo.value.prec_id == "999999"
    assert prec_cache.get_detail("999999") is None
