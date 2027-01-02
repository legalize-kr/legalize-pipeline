"""Thin wrapper around law.go.kr target=ordin endpoints."""

import hashlib
import logging
import re
from collections.abc import Callable, Collection
from xml.etree import ElementTree

import requests

from core.http import make_request
from core.quota_budget import record_attempt
from core.source_xml import (
    RepeatedPageCheck, RepeatedSourceError, can_check_alternate, error_script, no_match, read_search, read_xml, search_text,
)
from core.throttle import Throttle

from . import cache
from .config import (
    BACKOFF_BASE_SECONDS,
    DETAIL_REQUEST_TIMEOUT_SECONDS,
    LAW_API_BASE,
    LAW_API_KEY,
    MAX_RETRIES,
    REQUEST_DELAY_SECONDS,
    TYPE_CODES,
)
from .converter import comparison_value, parse_ordinance_xml
from .detail_xml import parse_detail

logger = logging.getLogger(__name__)

_throttle = Throttle(REQUEST_DELAY_SECONDS)


class NoResultError(RuntimeError):
    """Raised when the detail endpoint returns a deterministic no-result XML."""


class UpstreamXMLFailure(RepeatedSourceError):
    description = "upstream CDATA error for ordinance MST"


class MissingArchive(RepeatedSourceError):
    """Two empty HTTP 404s and a different ID response need full inventory checks."""

    description = "empty HTTP 404 for ordinance MST"

    def __init__(self, serial: str, by_id: bytes):
        super().__init__(serial, b"")
        self.successor_sha256 = hashlib.sha256(by_id).hexdigest()


class IncompleteSourceXML(RepeatedSourceError):
    description = "upstream EOF for ordinance MST"


class PendingXML(RuntimeError):
    """A repeated EOF needs independent inventory checks before it can be deferred."""

    def __init__(self, error: IncompleteSourceXML, by_id: bytes | None):
        super().__init__(str(error))
        self.serial = error.serial
        # None means an explicit no-match, never a transport error.
        self.digests = (error.sha256, hashlib.sha256(by_id).hexdigest() if by_id is not None else None)


def _source_error(raw: bytes, serial: str) -> RepeatedSourceError | None:
    script = error_script(raw)
    prefix = (r'\s*alert\("언마샬링 중 에러 발생 : javax\.xml\.bind\.UnmarshalException\s*'
              r'- with linked exception:\s*\[org\.xml\.sax\.SAXParseException; ')
    suffix = r'\]"\);\s*history\.back\(\);\s*'
    if re.fullmatch(prefix + r'Premature end of file\.' + suffix, script):
        return IncompleteSourceXML(serial, raw)
    match = re.fullmatch(
        prefix + r'systemId: '
        r'file:/[\w/]+/ORDIN/OrdinInfo/[0-9]+/([0-9]+)_KO\.xml; '
        r'lineNumber: [0-9]+; columnNumber: [0-9]+; An invalid XML character '
        r'\(Unicode: 0x([0-9a-fA-F]{1,4})\) was found in the CDATA section\.' + suffix, script,
    )
    if not match or match[1] != serial:
        return None
    code = int(match[2], 16)
    return UpstreamXMLFailure(serial, raw) if code < 32 and code not in (9, 10, 13) else None


def _request(
    url: str,
    params: dict,
    *,
    on_attempt: Callable[[], None] | None = None,
    timeout: float = 30,
    non_retry_statuses: Collection[int] = (),
    max_retries: int | None = None,
) -> requests.Response:
    serial = params.get("MST")
    check = RepeatedPageCheck(lambda status, raw: _source_error(raw, serial) if status == 200 else None)
    response = make_request(
        url,
        params,
        throttle=_throttle,
        api_key=LAW_API_KEY,
        max_retries=MAX_RETRIES if max_retries is None else max_retries,
        backoff_base=BACKOFF_BASE_SECONDS,
        non_retry_statuses=non_retry_statuses,
        non_retry_error=check if serial else None,
        on_attempt=on_attempt or (lambda: record_attempt("ordinances")),
        timeout=timeout,
    )
    if check.first:
        detail = parse_ordinance_xml(response.content)
        if detail["metadata"]["자치법규일련번호"] != serial:
            raise RuntimeError(f"Unconfirmed recovery for ordinance {serial}")
        _require_body(detail)
    return response


def _list_items(root: ElementTree.Element) -> list[ElementTree.Element]:
    items = root.findall(".//ordin")
    if items:
        return items
    return [item for item in root.iter() if item.findtext("자치법규ID") is not None]


def search_ordinances(
    *,
    query: str = "",
    page: int = 1,
    display: int = 100,
    org: str = "",
    sborg: str = "",
    ordinance_type: str = "",
    date_range: str = "",
    nw: str = "1",
    check_quota: bool = True,
    on_request_attempt: Callable[[], None] | None = None,
) -> dict:
    """Search ordinance metadata via lawSearch.do target=ordin."""
    params = {
        "target": "ordin",
        "type": "XML",
        "page": str(page),
        "display": str(display),
        "nw": nw,
    }
    if query:
        params["query"] = query
    if org:
        params["org"] = org
    if sborg:
        params["sborg"] = sborg
    if ordinance_type:
        params["knd"] = TYPE_CODES.get(ordinance_type, ordinance_type)
    if date_range:
        params["ancYd"] = date_range

    def fetch():
        if on_request_attempt:
            return _request(f"{LAW_API_BASE}/lawSearch.do", params, on_attempt=on_request_attempt)
        if not check_quota:
            return _request(f"{LAW_API_BASE}/lawSearch.do", params,
                            on_attempt=lambda: record_attempt("ordinances", check_quota=False))
        return _request(f"{LAW_API_BASE}/lawSearch.do", params)

    raw, root = read_search(fetch, params, retries=MAX_RETRIES)
    items = [{child.tag: search_text(child, page) for child in item} for item in _list_items(root)]
    return {"totalCnt": int(root.findtext("totalCnt")), "page": page, "ordinances": items, "raw_xml": raw}


def _empty_404(exc: Exception) -> bool:
    return (isinstance(exc, requests.HTTPError) and exc.response is not None
            and exc.response.status_code == 404 and exc.response.content == b"")


def get_ordinance_detail(
    ordinance_id: str,
    *,
    mst: str = "",
    refresh: bool = False,
    on_request_attempt: Callable[[], None] | None = None,
    retry_entry: dict | None = None,
    publication_entry: dict | None = None,
) -> bytes:
    """Fetch and cache raw ordinance detail XML."""
    cache_key = str(mst or ordinance_id)
    historical = bool(mst)
    if not refresh:
        cached = cache.get_detail(cache_key, historical=historical)
        if cached and cache.matches_detail(cached, ordinance_id, mst, publication_entry):
            logger.debug("Cache hit: ordinance detail cache_key=%s", cache_key)
            return cached
    try:
        raw = live_detail(ordinance_id, mst=mst, on_request_attempt=on_request_attempt,
                          retry_not_found=publication_entry is not None)
    except (ElementTree.ParseError, requests.RequestException, IncompleteSourceXML) as exc:
        if isinstance(exc, requests.RequestException) and not can_check_alternate(exc):
            raise
        row = publication_entry or {}
        repeal = "폐지" in row.get("제개정구분명", "")
        if (not mst or row.get("자치법규일련번호") != mst or row.get("자치법규ID") != ordinance_id
                or not all(row.get(k) for k in ("자치법규명", "지자체기관명", "공포일자", "제개정구분명"))
                or (repeal and not isinstance(exc, IncompleteSourceXML))):
            raise
        # ID returns the latest revision. Accept it only for the exact listed
        # issuance. An alternate failure cannot establish a negative cache entry.
        for attempt in range(2):
            try:
                raw = live_detail(ordinance_id, on_request_attempt=on_request_attempt, max_retries=0)
                break
            except (NoResultError, requests.RequestException, ElementTree.ParseError) as alternate:
                response = getattr(alternate, "response", None)
                if isinstance(exc, IncompleteSourceXML):
                    if (attempt == 0 and response is None and isinstance(alternate, requests.RequestException)
                            and can_check_alternate(alternate)):
                        continue
                    if isinstance(alternate, NoResultError):
                        raise PendingXML(exc, None) from alternate
                    if (not repeal and response is not None and response.status_code == 200
                            and hashlib.sha256(response.content).hexdigest() == exc.sha256):
                        raise PendingXML(exc, response.content) from alternate
                raise RuntimeError(f"Unconfirmed ordinance ID={ordinance_id} MST={mst}") from alternate
        if repeal:
            raise RuntimeError(f"Cannot substitute an ID response for a repeal MST={mst}") from exc
        if isinstance(exc, IncompleteSourceXML) and not cache.matches_detail(raw, ordinance_id, mst):
            raise PendingXML(exc, raw) from exc
        via = f"ID={ordinance_id}"
        if _empty_404(exc) and not cache.matches_detail(raw, ordinance_id, mst):
            # ID can point to a later issuance. Give the exact MST one last
            # chance before asking the full history run to verify the gap.
            try:
                raw = live_detail(ordinance_id, mst=mst, on_request_attempt=on_request_attempt, max_retries=0)
            except (requests.HTTPError, NoResultError) as second:
                if _empty_404(second):
                    raise MissingArchive(mst, raw) from second
                raise RuntimeError(f"Changed ordinance XML response for MST={mst}") from second
            via = "a fresh MST lookup"
        validate_recovery(row, raw, strict=True)
        logger.warning("Checked ordinance MST=%s via %s", mst, via)
    if publication_entry and not cache.matches_detail(raw, ordinance_id, mst, publication_entry):
        raise RuntimeError(f"Ordinance detail does not match the listed issuance for MST={mst}")
    if retry_entry:
        validate_recovery(retry_entry, raw, strict=True)
    cache.put_detail(cache_key, raw, historical=historical)
    return raw


def confirm_archive_gap(serial: str, attempt: Callable[[], None]) -> None:
    """An empty JSON object can corroborate an XML gap. Never import it."""
    params = {"target": "ordin", "MST": serial, "type": "JSON"}
    response = _request(f"{LAW_API_BASE}/lawService.do", params, on_attempt=attempt,
                        max_retries=0, timeout=DETAIL_REQUEST_TIMEOUT_SECONDS)
    if response.content.strip() != b"{}":
        raise RuntimeError(f"Unconfirmed ordinance JSON response for MST={serial}")


def live_detail(
    ordinance_id: str, *, mst: str = "", on_request_attempt: Callable[[], None] | None = None,
    retry_not_found: bool = False, max_retries: int | None = None,
) -> bytes:
    """Probe the live source without reading or writing detail caches."""
    params = {"target": "ordin", "type": "XML"}
    if mst:
        params["MST"] = str(mst)
    else:
        params["ID"] = str(ordinance_id)
    raw, root = read_xml(
        lambda: _request(
            f"{LAW_API_BASE}/lawService.do", params, on_attempt=on_request_attempt,
            timeout=DETAIL_REQUEST_TIMEOUT_SECONDS, non_retry_statuses=() if retry_not_found else {404},
            **({"max_retries": max_retries} if max_retries is not None else {}),
        ),
        f"ordinance XML ID={ordinance_id} MST={mst}", retries=0 if max_retries == 0 else 1,
        parser=parse_detail,
    )
    if no_match(root, "자치법규"):
        raise NoResultError(f"no ordinance detail for ID={ordinance_id} MST={mst}")
    actual_id = (root.findtext(".//자치법규ID") or "").strip()
    actual_serial = (root.findtext(".//자치법규일련번호") or "").strip()
    if mst and actual_serial != str(mst):
        raise RuntimeError(
            f"ordin detail MST={mst} returned invalid 자치법규일련번호={actual_serial or '<missing>'}"
        )
    if actual_id != str(ordinance_id):
        raise RuntimeError(
            f"ordin detail ID={ordinance_id} returned invalid 자치법규ID={actual_id or '<missing>'}"
        )
    if root.tag not in cache.DETAIL_ROOTS:
        raise RuntimeError(f"Unexpected ordinance detail for ID={ordinance_id} MST={mst}")
    return raw


def matches_listing_field(field: str, listed: str, actual: str, raw: bytes) -> bool:
    expected = comparison_value(field, listed)
    if comparison_value(field, actual) == expected:
        return True
    if field != "자치법규명":
        return False
    # Search and JSON can omit hard wraps in the XML title. The converted
    # name has already lost the distinction between a newline and a space.
    root = parse_detail(raw)
    title = root.find("자치법규기본정보/자치법규명")
    if title is None or len(title) or len(root.findall(".//자치법규명")) != 1:
        return False
    text = title.text or ""
    return "\n" in text and comparison_value(field, text.replace("\n", "")) == expected


def validate_recovery(entry: dict, raw: bytes, *, strict: bool = False) -> None:
    detail = parse_ordinance_xml(raw)
    metadata = detail["metadata"]
    if any(not entry.get(k) or metadata[k] != entry[k] for k in ("자치법규ID", "자치법규일련번호", "공포일자")):
        raise RuntimeError("Ordinance detail does not match the history listing")
    if (entry.get("제개정구분명") == "폐지") != (metadata["제개정구분"] == "폐지"):
        raise RuntimeError("Ordinance repeal status does not match the listing")
    if strict:
        fields = ("자치법규명", "지자체기관명", "자치법규종류", "공포번호", "시행일자")
        if (metadata["제개정구분"] != entry["제개정구분명"]
                or any(entry.get(k) and not matches_listing_field(k, entry[k], metadata[k], raw)
                       for k in fields)):
            raise RuntimeError(f"Ordinance detail disagrees with listing for MST={entry['자치법규일련번호']}")
    _require_body(detail)


def _require_body(detail: dict) -> None:
    if detail["metadata"]["제개정구분"] != "폐지" and not any(a["조문내용"].strip() for a in detail["articles"]):
        raise RuntimeError("Expected an ordinance body for the listed revision")
