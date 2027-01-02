"""Thin wrapper around law.go.kr OpenAPI for administrative rules."""

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from threading import Lock
from time import sleep
from xml.etree import ElementTree

import requests

from core.http import make_request
from core.quota_budget import record_requests
from core.source_xml import (
    RepeatedPageCheck, RepeatedSourceError, can_check_alternate, no_match, parse_xml, read_search, read_xml, require_success,
    search_text, xml_error_page,
)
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


class UpstreamXMLFailure(RepeatedSourceError):
    description = "upstream XML parsing failure for admrule"


def _request(url: str, params: dict) -> requests.Response:
    def identify(status: int, raw: bytes) -> UpstreamXMLFailure | None:
        if status != 200 or not xml_error_page(raw):
            return None
        return UpstreamXMLFailure(params["ID"], raw)

    # Only a serial lookup can identify the affected issuance.
    detail = url.endswith("/lawService.do") and params.get("ID")
    return make_request(
        url,
        params,
        throttle=_throttle,
        api_key=LAW_API_KEY,
        max_retries=MAX_RETRIES,
        backoff_base=BACKOFF_BASE_SECONDS,
        non_retry_error=RepeatedPageCheck(identify) if detail else None,
        on_attempt=_record_attempt,
    )


def _require_admrule_detail_root(root: ElementTree.Element, serial_no: str) -> None:
    if no_match(root, "행정규칙"):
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

    _, root = read_search(lambda: _request(f"{LAW_API_BASE}/lawSearch.do", params), params)
    fields = (
        "행정규칙일련번호", "행정규칙명", "행정규칙종류", "발령일자", "발령번호", "소관부처명",
        "현행연혁구분", "제개정구분코드", "제개정구분명", "행정규칙ID", "행정규칙상세링크", "시행일자", "생성일자",
    )
    admrules = [{name: search_text(item.find(name), page) for name in fields} for item in root.findall(".//admrul")]

    return {
        "totalCnt": int(root.findtext("totalCnt")),
        "page": page,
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
    if agencies[0] and agencies[0] != root.findtext(".//소관부처명", "").strip():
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


def _cached_detail_root(serial_no: str, raw: bytes, listing: dict | None = None) -> ElementTree.Element | None:
    try:
        root = parse_xml(raw, f"admrule XML cache ID={serial_no}", parse_detail)
        require_success(root, f"admrule cache ID={serial_no}")
    except (ElementTree.ParseError, RuntimeError):
        return None
    serial = root.findtext(".//행정규칙일련번호") or root.findtext(".//ID")
    expected = (listing or {}).get("행정규칙ID")
    if (root.tag != "AdmRulService" or serial != serial_no
            or expected and root.findtext(".//행정규칙ID") != expected):
        logger.warning("Invalid cached admrule detail ID=%s sha256=%s", serial_no, hashlib.sha256(raw).hexdigest())
        return None
    return root


def get_admrule_detail(serial_no: str | int, *, refresh: bool = False, listing: dict | None = None) -> bytes:
    """Fetch raw administrative rule detail XML by 행정규칙일련번호."""
    serial_no = str(serial_no)
    cached = cache.get_detail(serial_no)
    cached_root = _cached_detail_root(serial_no, cached, listing) if cached is not None else None
    if cached_root is not None and not refresh:
        return cached

    # A damaged cache entry cannot establish the rule identity.
    damaged = cached is not None and cached_root is None
    expected_id = None
    if listing and (damaged or listing.get("현행연혁구분") == "연혁"):
        expected_id = listing.get("행정규칙ID")
    try:
        raw = _live_detail(serial_no, expected_id=expected_id)
    except (ElementTree.ParseError, UpstreamXMLFailure, requests.RequestException) as exc:
        # Only a confirmed current issuance can recover an unusable serial lookup.
        if isinstance(exc, requests.RequestException) and not can_check_alternate(exc):
            raise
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
    if damaged:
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
    raw, root = read_xml(
        lambda: _request(f"{LAW_API_BASE}/lawService.do", {"target": "admrul", key: value, "type": "XML"}),
        f"admrule XML {key}={value}", parser=parse_detail, retries=0,
    )
    _require_admrule_detail_root(root, value)
    return raw, root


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

    _, root = read_search(lambda: _request(f"{LAW_API_BASE}/lawSearch.do", params), params)
    return {
        "totalCnt": int(root.findtext("totalCnt")),
        "page": page,
        "items": [
            {child.tag: search_text(child, page) for child in item}
            for item in root if item.tag in {"oldAndNew", "admrulOldAndNew"}
        ],
    }
