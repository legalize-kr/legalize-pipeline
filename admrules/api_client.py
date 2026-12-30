"""Thin wrapper around law.go.kr OpenAPI for administrative rules."""

import hashlib
import logging
import re
from threading import Lock
from time import sleep
from xml.etree import ElementTree

import requests

from core.http import make_request
from core.quota_budget import record_requests
from core.throttle import Throttle

from . import cache
from .config import (
    BACKOFF_BASE_SECONDS,
    LAW_API_BASE,
    LAW_API_KEY,
    MAX_RETRIES,
    REQUEST_DELAY_SECONDS,
)
from .converter import has_current_content
from .detail_xml import parse_detail

logger = logging.getLogger(__name__)

_throttle = Throttle(REQUEST_DELAY_SECONDS)
_quota_lock = Lock()


def _record_detail_attempt() -> None:
    # The shared ledger performs a read-modify-write. Serialize workers even
    # when a retry fails before it can produce a cache entry.
    with _quota_lock:
        record_requests(1, corpus="admrules")


class SourceChanged(RuntimeError):
    """List and detail observations may span two source versions."""


class NoResultError(SourceChanged):
    """Raised when the detail endpoint explicitly reports no matching rule."""

    def __init__(self, message: str = "", serials: set[str] | None = None):
        super().__init__(message)
        self.serials = serials or set()


class UpstreamXMLFailure(RuntimeError):
    """The detail service returned the same XML parsing error page twice."""

    def __init__(self, serial: str, page: bytes):
        super().__init__(f"Repeated upstream XML parsing failure for admrule {serial}")
        self.serial = serial
        self.sha256 = hashlib.sha256(page).hexdigest()


def _xml_error_page(content: bytes) -> bool:
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError:
        return False
    ns = "{http://www.w3.org/1999/xhtml}"
    body = root.find(ns + "body")
    script = root.findtext(f"{ns}head/{ns}script") or ""
    return (root.tag == ns + "html" and root.findtext(f"{ns}head/{ns}title") == "Error"
            and body is not None and not len(body) and not (body.text or "").strip()
            and re.fullmatch(r'\s*alert\("XML 파싱중 오류 발생"\);\s*history\.back\(\);\s*', script) is not None)


def _request(url: str, params: dict) -> requests.Response:
    attempts = 0
    first_page = None

    def record_attempt() -> None:
        nonlocal attempts
        attempts += 1
        _record_detail_attempt()

    def check_detail_error(error: requests.RequestException) -> bool:
        nonlocal first_page
        response = error.response
        if response is not None and response.status_code == 200:
            if attempts == 1 and _xml_error_page(response.content):
                first_page = response.content
            elif attempts == 2 and first_page and response.content == first_page:
                if not params.get("ID"):
                    return True  # A name lookup cannot identify a missing revision.
                raise UpstreamXMLFailure(params["ID"], first_page) from error
        return False

    detail = url.endswith("/lawService.do")
    return make_request(
        url,
        params,
        throttle=_throttle,
        api_key=LAW_API_KEY,
        max_retries=MAX_RETRIES,
        backoff_base=BACKOFF_BASE_SECONDS,
        non_retry_error=check_detail_error if detail else None,
        on_attempt=record_attempt if detail else None,
    )


def _require_no_api_error(root: ElementTree.Element, context: str) -> None:
    result = root.findtext("result")
    if result and "실패" in result:
        raise RuntimeError(f"API error ({context}): {result} - {root.findtext('msg', '')}")


def _require_admrule_detail_root(root: ElementTree.Element, serial_no: str) -> None:
    if root.tag == "Law" and len(root) == 0 and " ".join((root.text or "").split()) in {
        "일치하는 행정규칙이 없습니다",
        "일치하는 행정규칙이 없습니다.",
        "일치하는 행정규칙이 없습니다. 행정규칙명을 확인하여 주십시오.",
    }:
        raise NoResultError(f"no admrule detail for ID={serial_no}", {serial_no})
    if root.tag != "AdmRulService":
        raise RuntimeError(f"unexpected admrule detail root tag for ID={serial_no}: {root.tag}")


def search_admrules(
    query: str = "",
    page: int = 1,
    display: int = 100,
    sort: str = "lasc",
    knd: str = "",
    org: str = "",
    date_range: str = "",
    history: bool = False,
) -> dict:
    """Search administrative rules via ``target=admrul``.

    Returns ``{"totalCnt": int, "page": int, "admrules": list[dict]}``.
    """
    params = {
        "target": "admrul",
        "type": "XML",
        "query": query,
        "page": str(page),
        "display": str(display),
        "sort": sort,
        "nw": "2" if history else "1",
    }
    if knd:
        params["knd"] = str(knd)
    if org:
        params["org"] = str(org)
    if date_range:
        params["prmlYd"] = date_range

    resp = _request(f"{LAW_API_BASE}/lawSearch.do", params)
    root = ElementTree.fromstring(resp.content)
    _require_no_api_error(root, f"admrul search page {page}")

    if root.tag != "AdmRulSearch" or root.findtext("totalCnt") is None:
        raise RuntimeError(f"Unexpected admrule search response: {root.tag}")
    if int(root.findtext("page", "0")) != page:
        raise RuntimeError(f"Unexpected admrule search page: requested={page}")

    admrules = []
    for item in root.findall(".//admrul"):
        admrules.append({
            "행정규칙일련번호": item.findtext("행정규칙일련번호", ""),
            "행정규칙명": item.findtext("행정규칙명", ""),
            "행정규칙종류": item.findtext("행정규칙종류", ""),
            "발령일자": item.findtext("발령일자", ""),
            "발령번호": item.findtext("발령번호", ""),
            "소관부처명": item.findtext("소관부처명", ""),
            "현행연혁구분": item.findtext("현행연혁구분", ""),
            "제개정구분코드": item.findtext("제개정구분코드", ""),
            "제개정구분명": item.findtext("제개정구분명", ""),
            "행정규칙ID": item.findtext("행정규칙ID", ""),
            "행정규칙상세링크": item.findtext("행정규칙상세링크", ""),
            "시행일자": item.findtext("시행일자", ""),
            "생성일자": item.findtext("생성일자", ""),
        })

    return {
        "totalCnt": int(root.findtext("totalCnt", "0")),
        "page": int(root.findtext("page", "1")),
        "admrules": admrules,
    }


def get_admrule_detail(serial_no: str | int, *, refresh: bool = False, listing: dict | None = None) -> bytes:
    """Fetch raw administrative rule detail XML by 행정규칙일련번호."""
    serial_no = str(serial_no)
    cached = cache.get_detail(serial_no)
    if cached and not refresh:
        logger.debug("Cache hit: admrule detail serial_no=%s", serial_no)
        return cached

    # The current selection rechecks competing live IDs separately. Older
    # history can bypass that selection entirely, so validate it before caching.
    expected_id = listing.get("행정규칙ID") if listing and listing.get("현행연혁구분") == "연혁" else None
    try:
        raw = _live_detail(serial_no, expected_id=expected_id)
    except NoResultError:
        # Even an explicit no-match can be transient during a source update.
        logger.warning("Rechecking empty admrule detail for ID=%s", serial_no)
        sleep(BACKOFF_BASE_SECONDS)
        try:
            raw = _live_detail(serial_no, expected_id=expected_id)
        except UpstreamXMLFailure as exc:
            raise SourceChanged(f"Inconsistent detail errors for ID={serial_no}") from exc
        except NoResultError:
            # LID identifies a rule, not an issuance. Never cache a different
            # revision (even one with the same title) under the requested ID.
            if (not listing or listing.get("행정규칙일련번호") != serial_no
                    or not listing.get("행정규칙ID") or not listing.get("발령일자")):
                raise
            raw = current_detail_by_id(listing["행정규칙ID"])
            if raw is None:
                raise
            root = parse_detail(raw)
            fields = ("행정규칙명", "발령일자", "발령번호", "시행일자", "제개정구분코드")
            if (root.findtext(".//행정규칙일련번호") != serial_no
                    or any(listing.get(key) and listing[key] != root.findtext(".//" + key) for key in fields)):
                raise
            logger.info("Recovered listed admrule ID=%s via LID=%s", serial_no, listing["행정규칙ID"])
        else:
            logger.info("Recovered admrule detail on retry for ID=%s", serial_no)
    if b"\0" in raw:
        root = parse_detail(raw)
        fields = ("행정규칙ID", "행정규칙명", "발령일자", "발령번호", "시행일자", "제개정구분코드")
        if (not root.findtext(".//행정규칙ID") or not any((node.text or "").strip() for node in root.iter("조문내용"))
                or listing is not None and any(listing.get(key) != root.findtext(".//" + key) for key in fields)):
            raise SourceChanged(f"Invalid detail with NUL annex titles for ID={serial_no}")
        logger.info("Verified admrule %s with NUL-only annex titles; preserving original XML", serial_no)
    if cached and expected_id and parse_detail(cached).findtext(".//행정규칙ID") != expected_id:
        cache.preserve_superseded(serial_no, cached)
    cache.put_detail(serial_no, raw)
    return raw


def _detail_response(key: str, value: str) -> tuple[bytes, ElementTree.Element]:
    try:
        return _read_detail(key, value)
    except ElementTree.ParseError:
        sleep(BACKOFF_BASE_SECONDS)
    try:
        return _read_detail(key, value)
    except (NoResultError, UpstreamXMLFailure) as exc:
        raise SourceChanged(f"Inconsistent detail errors for {key}={value}") from exc


def _read_detail(key: str, value: str) -> tuple[bytes, ElementTree.Element]:
    resp = _request(f"{LAW_API_BASE}/lawService.do", {"target": "admrul", key: value, "type": "XML"})
    if getattr(resp, "status_code", 200) != 200:
        raise RuntimeError(f"Unexpected HTTP status for admrule detail {key}={value}: {resp.status_code}")
    try:
        root = parse_detail(resp.content)
    except ElementTree.ParseError as exc:
        logger.warning("Malformed admrule XML %s=%s position=%s bytes=%d sha256=%s",
                       key, value, getattr(exc, "position", None), len(resp.content),
                       hashlib.sha256(resp.content).hexdigest())
        raise
    _require_no_api_error(root, f"admrul detail {key}={value}")
    _require_admrule_detail_root(root, value)
    return resp.content, root


def current_detail_by_id(identity: str) -> bytes | None:
    """Read the live current version without changing any serial's cache."""
    try:
        raw, root = _detail_response("LID", identity)
    except NoResultError:
        return None
    serial = root.findtext(".//행정규칙일련번호", "")
    if (root.findtext(".//행정규칙ID") != identity or not serial.isascii() or not serial.isdecimal()
            or root.findtext(".//현행여부") != "Y" or not has_current_content(raw)):
        raise SourceChanged(f"Invalid current admrule detail for LID={identity}")
    return raw


def _live_detail(serial_no: str, *, expected_id: str | None = None) -> bytes:
    raw, root = _detail_response("ID", serial_no)
    returned_serial = root.findtext(".//행정규칙일련번호") or root.findtext(".//ID")
    if returned_serial != serial_no:
        raise RuntimeError(f"admrule detail serial mismatch: requested={serial_no} returned={returned_serial}")
    if expected_id and root.findtext(".//행정규칙ID") != expected_id:
        raise SourceChanged(f"Admrule identity mismatch for {expected_id}/{serial_no}")
    return raw


def search_old_and_new(
    query: str = "",
    page: int = 1,
    display: int = 100,
    knd: str = "",
) -> dict:
    """Search the admrulOldAndNew supplementary endpoint."""
    params = {
        "target": "admrulOldAndNew",
        "type": "XML",
        "query": query,
        "page": str(page),
        "display": str(display),
    }
    if knd:
        params["knd"] = str(knd)

    resp = _request(f"{LAW_API_BASE}/lawSearch.do", params)
    root = ElementTree.fromstring(resp.content)
    _require_no_api_error(root, f"admrulOldAndNew search page {page}")
    return {
        "totalCnt": int(root.findtext("totalCnt", "0")),
        "page": int(root.findtext("page", "1")),
        "items": [
            {child.tag: (child.text or "") for child in item}
            for item in root.findall(".//admrulOldAndNew")
        ],
    }
