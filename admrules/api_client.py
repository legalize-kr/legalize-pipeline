"""Thin wrapper around law.go.kr OpenAPI for administrative rules."""

import hashlib
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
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
from .converter import has_current_content, is_repeal_revision
from .detail_xml import parse_detail

logger = logging.getLogger(__name__)

_throttle = Throttle(REQUEST_DELAY_SECONDS)
_quota_lock = Lock()
request_guard = ContextVar("admrule_request_guard", default=None)


def detail_workers(workers: int) -> ThreadPoolExecutor:
    # A worker thread does not inherit the calling refresh's request guard.
    return ThreadPoolExecutor(max_workers=workers, initializer=request_guard.set, initargs=(request_guard.get(),))


def _record_attempt() -> None:
    # The shared ledger performs a read-modify-write. Serialize workers even
    # when a retry fails before it can produce a cache entry.
    with _quota_lock:
        if guard := request_guard.get():
            guard(expected_requests=1, corpus="admrules")
        record_requests(1, corpus="admrules")


class SourceChanged(RuntimeError):
    """List and detail observations may span two source versions."""


class NoResultError(SourceChanged):
    """Raised when the detail endpoint explicitly reports no matching rule."""

    def __init__(self, message: str = "", serials: set[str] | None = None, *, replacement: bytes | None = None):
        super().__init__(message)
        self.serials = serials or set()
        self.replacement = replacement


class ListedDetailUnavailable(NoResultError):
    """Both serial attempts and the current rule ID explicitly returned no match."""


class UpstreamXMLFailure(RuntimeError):
    """The detail service returned the same XML parsing error page twice."""

    def __init__(self, serial: str, page: bytes):
        super().__init__(f"Repeated upstream XML parsing failure for admrule {serial}")
        self.serial = serial
        self.sha256 = hashlib.sha256(page).hexdigest()


def _xml_error_page(content: bytes) -> bool:
    try:
        root = ElementTree.fromstring(content)
    except (ElementTree.ParseError, LookupError, ValueError):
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
        _record_attempt()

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
        on_attempt=record_attempt,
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


def _search_root(content: bytes, query: str) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(content)
    except ElementTree.ParseError:
        # The API sometimes echoes curly quotes as HTML entities in the keyword.
        # Never unescape the rule names, links or CDATA in the result rows.
        echoed = query.replace("\u2018", "&lsquo;").replace("\u2019", "&rsquo;")
        keyword = f"<키워드>{echoed}</키워드>".encode()
        if echoed == query or any(c in query for c in "<>&") or content.count(keyword) != 1:
            raise
        root = ElementTree.fromstring(content.replace(keyword, f"<키워드>{query}</키워드>".encode(), 1))
        if root.findtext("키워드") != query:
            raise
        return root


def _parse_xml(content: bytes, context: str, *, query: str | None = None) -> ElementTree.Element:
    try:
        return parse_detail(content) if query is None else _search_root(content, query)
    except (ElementTree.ParseError, LookupError, ValueError) as exc:
        # Expat can raise LookupError or ValueError for unsupported encodings.
        prefix = content[:128].lstrip().lower()
        kind = "html" if prefix.startswith((b"<html", b"<!doctype html")) else "xml" if prefix.startswith(b"<") else "other"
        logger.warning("Malformed admrule XML %s position=%s bytes=%d sha256=%s format=%s code=%s",
                       context, getattr(exc, "position", None), len(content), hashlib.sha256(content).hexdigest(),
                       kind, getattr(exc, "code", type(exc).__name__))
        if isinstance(exc, ElementTree.ParseError):
            raise
        raise ElementTree.ParseError(f"Invalid XML encoding for {context}") from exc


def _search_response(params: dict) -> ElementTree.Element:
    context = f"{params['target']} page={params['page']} nw={params.get('nw', '')}"
    for retry in (False, True):
        resp = _request(f"{LAW_API_BASE}/lawSearch.do", params)
        if getattr(resp, "status_code", 200) != 200:
            raise RuntimeError(f"Unexpected HTTP status for {context}: {resp.status_code}")
        try:
            return _parse_xml(resp.content, context, query=params["query"])
        except ElementTree.ParseError:
            if retry:
                raise
            sleep(BACKOFF_BASE_SECONDS)


def _search_field(item: ElementTree.Element, name: str, page: int) -> str:
    node = item.find(name)
    if node is None:
        return ""
    if not len(node):
        return node.text or ""
    # A search hit can split even a zero-padded issue number into several text nodes.
    if any(child.tag != "strong" or child.attrib != {"class": "tbl_tx_type"} or len(child) or not child.text
           for child in node):
        raise RuntimeError(f"Unexpected markup in admrule search page {page} field {name}")
    return "".join(node.itertext())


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

    root = _search_response(params)
    _require_no_api_error(root, f"admrul search page {page}")

    if root.tag != "AdmRulSearch" or root.findtext("totalCnt") is None:
        raise RuntimeError(f"Unexpected admrule search response: {root.tag}")
    if int(root.findtext("page", "0")) != page:
        raise RuntimeError(f"Unexpected admrule search page: requested={page}")

    fields = (
        "행정규칙일련번호", "행정규칙명", "행정규칙종류", "발령일자", "발령번호", "소관부처명",
        "현행연혁구분", "제개정구분코드", "제개정구분명", "행정규칙ID", "행정규칙상세링크", "시행일자", "생성일자",
    )
    admrules = [{name: _search_field(item, name, page) for name in fields} for item in root.findall(".//admrul")]

    return {
        "totalCnt": int(root.findtext("totalCnt", "0")),
        "page": int(root.findtext("page", "1")),
        "admrules": admrules,
    }


def _matches_issuance(root: ElementTree.Element, listing: dict) -> bool:
    for field in ("행정규칙명", "발령일자", "시행일자", "제개정구분코드"):
        if listing.get(field) and listing[field].strip() != root.findtext(".//" + field, "").strip():
            return False

    numbers = [s.strip() for s in listing.get("발령번호", "").split(",")]
    agencies = [s.strip() for s in listing.get("소관부처명", "").split(",")]
    if len(numbers) > 1 or len(agencies) > 1:
        # Joint issuances list parallel arrays. The detail reports the first pair.
        if len(numbers) != len(agencies) or not all(numbers + agencies):
            return False
        if agencies[0] != root.findtext(".//소관부처명", "").strip():
            return False
    return not listing.get("발령번호") or numbers[0] == root.findtext(".//발령번호", "").strip()


def _listed_current_detail(serial_no: str, listing: dict | None, *, no_match: bool = False) -> bytes | None:
    # LID identifies the rule. Its current issuance must match the requested one.
    if (not listing or listing.get("행정규칙일련번호") != serial_no
            or not listing.get("행정규칙ID") or not listing.get("발령일자")):
        return None
    raw = current_detail_by_id(listing["행정규칙ID"])
    if raw is None:
        if no_match and listing.get("현행연혁구분") == "현행":
            raise ListedDetailUnavailable(f"no admrule detail for ID={serial_no}", {serial_no})
        return None
    root = parse_detail(raw)
    if root.findtext(".//행정규칙일련번호") != serial_no:
        # Only a snapshot recheck can verify a replacement. Never substitute its XML here.
        if no_match and listing.get("현행연혁구분") == "현행":
            raise NoResultError(f"Different serial for listed admrule ID={serial_no}", {serial_no}, replacement=raw)
        return None
    if not _matches_issuance(root, listing):
        return None
    logger.warning("Recovered listed admrule ID=%s via LID=%s", serial_no, listing["행정규칙ID"])
    return raw


def _cached_detail_root(serial_no: str, raw: bytes) -> ElementTree.Element | None:
    try:
        root = _parse_xml(raw, f"cache ID={serial_no}")
    except ElementTree.ParseError:
        return None
    serial = root.findtext(".//행정규칙일련번호") or root.findtext(".//ID")
    if root.tag != "AdmRulService" or serial != serial_no:
        logger.warning("Invalid cached admrule detail ID=%s sha256=%s", serial_no, hashlib.sha256(raw).hexdigest())
        return None
    return root


def get_admrule_detail(serial_no: str | int, *, refresh: bool = False, listing: dict | None = None) -> bytes:
    """Fetch raw administrative rule detail XML by 행정규칙일련번호."""
    serial_no = str(serial_no)
    cached = cache.get_detail(serial_no)
    cached_root = _cached_detail_root(serial_no, cached) if cached is not None else None
    if cached_root is not None and not refresh:
        return cached

    # A damaged cache entry cannot establish the rule identity.
    damaged = cached is not None and cached_root is None
    expected_id = None
    if listing and (damaged or listing.get("현행연혁구분") == "연혁"):
        expected_id = listing.get("행정규칙ID")
    try:
        raw = _live_detail(serial_no, expected_id=expected_id)
    except ElementTree.ParseError:
        # Both serial responses were malformed. Only an independently verified
        # current listing can recover without editing the failed XML.
        if not listing or listing.get("현행연혁구분") != "현행":
            raise
        raw = _listed_current_detail(serial_no, listing)
        if raw is None:
            raise
    except NoResultError:
        logger.warning("Rechecking empty admrule detail for ID=%s", serial_no)
        sleep(BACKOFF_BASE_SECONDS)
        try:
            raw = _live_detail(serial_no, expected_id=expected_id)
        except UpstreamXMLFailure as exc:
            raise SourceChanged(f"Inconsistent detail errors for ID={serial_no}") from exc
        except NoResultError:
            raw = _listed_current_detail(serial_no, listing, no_match=True)
            if raw is None:
                raise
        else:
            logger.info("Recovered admrule detail on retry for ID=%s", serial_no)
    if listing and listing.get("현행연혁구분") == "현행":
        identity = listing.get("행정규칙ID")
        if identity and parse_detail(raw).findtext(".//행정규칙ID") != identity:
            raise SourceChanged(f"Current admrule identity mismatch: {identity}/{serial_no}")
        # Validate the response before it can displace the last usable XML.
        if (cached is not None and not has_current_content(raw) and (damaged or has_current_content(cached))
                and not is_repeal_revision(listing)):
            raise RuntimeError(f"Current admrule body regression: {identity}/{serial_no}")
    if b"\0" in raw:
        root = parse_detail(raw)
        fields = ("행정규칙ID", "행정규칙명", "발령일자", "발령번호", "시행일자", "제개정구분코드")
        if (not root.findtext(".//행정규칙ID") or not any((node.text or "").strip() for node in root.iter("조문내용"))
                or listing is not None and any(listing.get(key) != root.findtext(".//" + key) for key in fields)):
            raise SourceChanged(f"Invalid detail with NUL annex titles for ID={serial_no}")
        logger.info("Verified admrule %s with NUL-only annex titles; preserving original XML", serial_no)
    if damaged or (cached_root is not None and expected_id and cached_root.findtext(".//행정규칙ID") != expected_id):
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
    root = _parse_xml(resp.content, f"{key}={value}")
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

    root = _search_response(params)
    _require_no_api_error(root, f"admrulOldAndNew search page {page}")
    return {
        "totalCnt": int(root.findtext("totalCnt", "0")),
        "page": int(root.findtext("page", "1")),
        "items": [
            {child.tag: (child.text or "") for child in item}
            for item in root.findall(".//admrulOldAndNew")
        ],
    }
