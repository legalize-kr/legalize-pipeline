"""Thin wrapper around law.go.kr target=ordin endpoints."""

import hashlib
import logging
import re
from collections.abc import Callable, Collection
from xml.etree import ElementTree

import requests

from core.http import make_request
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
from .converter import parse_ordinance_xml

logger = logging.getLogger(__name__)

_throttle = Throttle(REQUEST_DELAY_SECONDS)


class NoResultError(RuntimeError):
    """Raised when the detail endpoint returns a deterministic no-result XML."""


class UpstreamXMLFailure(RuntimeError):
    """Two identical server-side XML failures for the requested revision."""

    def __init__(self, serial: str, page: bytes):
        super().__init__(f"Repeated upstream CDATA error for ordinance MST={serial}")
        self.serial = serial
        self.sha256 = hashlib.sha256(page).hexdigest()


def _invalid_cdata_page(raw: bytes, serial: str) -> bool:
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        return False
    ns = "{http://www.w3.org/1999/xhtml}"
    if root.tag != ns + "html" or [child.tag for child in root] != [ns + "head", ns + "body"]:
        return False
    head, body = root
    if (len(body) or (body.text or "").strip() or head.findtext(ns + "title") != "Error"
            or len(head.findall(ns + "script")) != 1):
        return False
    match = re.fullmatch(
        r'\s*alert\("언마샬링 중 에러 발생 : javax\.xml\.bind\.UnmarshalException\s*'
        r'- with linked exception:\s*\[org\.xml\.sax\.SAXParseException; systemId: '
        r'file:/[\w/]+/ORDIN/OrdinInfo/[0-9]+/([0-9]+)_KO\.xml; '
        r'lineNumber: [0-9]+; columnNumber: [0-9]+; An invalid XML character '
        r'\(Unicode: 0x([0-9a-fA-F]{1,4})\) was found in the CDATA section\.\]"\);\s*history\.back\(\);\s*',
        head.findtext(ns + "script") or "",
    )
    if not match or match[1] != serial:
        return False
    code = int(match[2], 16)
    return code < 32 and code not in (9, 10, 13)


def _request(
    url: str,
    params: dict,
    *,
    on_attempt: Callable[[], None] | None = None,
    timeout: float = 30,
    non_retry_statuses: Collection[int] = (),
) -> requests.Response:
    attempts = 0
    first_page = None
    serial = params.get("MST")

    def attempt() -> None:
        nonlocal attempts
        attempts += 1
        if on_attempt:
            on_attempt()

    def check_error(error: requests.RequestException) -> bool:
        nonlocal first_page
        response = error.response
        if response is not None and (response.status_code == 404 or response.status_code in non_retry_statuses):
            if first_page:
                raise RuntimeError(f"Changed upstream error for ordinance {serial}") from error
            return response.status_code in non_retry_statuses
        if response is not None and response.status_code == 200:
            if attempts == 1 and _invalid_cdata_page(response.content, serial):
                first_page = response.content
            elif attempts == 2 and first_page and response.content == first_page:
                raise UpstreamXMLFailure(serial, first_page) from error
        return False

    response = make_request(
        url,
        params,
        throttle=_throttle,
        api_key=LAW_API_KEY,
        max_retries=MAX_RETRIES,
        backoff_base=BACKOFF_BASE_SECONDS,
        non_retry_statuses=() if serial else non_retry_statuses,
        non_retry_error=check_error if serial else None,
        on_attempt=attempt if serial else on_attempt,
        timeout=timeout,
    )
    if first_page:
        detail = parse_ordinance_xml(response.content)
        if detail["metadata"]["자치법규일련번호"] != serial:
            raise RuntimeError(f"Unconfirmed recovery for ordinance {serial}")
        _require_body(detail)
    return response


def _require_no_api_error(root: ElementTree.Element, context: str) -> None:
    result = root.findtext("result")
    if result and "실패" in result:
        raise RuntimeError(f"API error ({context}): {result} - {root.findtext('msg', '')}")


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

    for attempt in range(MAX_RETRIES + 1):
        resp = _request(f"{LAW_API_BASE}/lawSearch.do", params)
        try:
            root = ElementTree.fromstring(resp.content)
            break
        except ElementTree.ParseError:
            if attempt == MAX_RETRIES:
                raise
            logger.warning(
                "Malformed ordinance search XML for page %s; retrying (%s/%s)",
                page,
                attempt + 1,
                MAX_RETRIES,
            )
    _require_no_api_error(root, f"ordin search page {page}")
    total = int(root.findtext("totalCnt", "0") or 0)
    page_num = int(root.findtext("page", "0") or 0)
    items = []
    for item in _list_items(root):
        items.append({child.tag: child.text or "" for child in item})
    return {"totalCnt": total, "page": page_num, "ordinances": items, "raw_xml": resp.content}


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
    raw = live_detail(ordinance_id, mst=mst, on_request_attempt=on_request_attempt,
                      retry_not_found=publication_entry is not None)
    if publication_entry and not cache.matches_detail(raw, ordinance_id, mst, publication_entry):
        raise RuntimeError(f"Ordinance detail does not match the listed issuance for MST={mst}")
    if retry_entry:
        validate_recovery(retry_entry, raw)
    cache.put_detail(cache_key, raw, historical=historical)
    return raw


def live_detail(
    ordinance_id: str, *, mst: str = "", on_request_attempt: Callable[[], None] | None = None,
    retry_not_found: bool = False,
) -> bytes:
    """Probe the live source without reading or writing detail caches."""
    params = {"target": "ordin", "type": "XML"}
    if mst:
        params["MST"] = str(mst)
    else:
        params["ID"] = str(ordinance_id)
    resp = _request(
        f"{LAW_API_BASE}/lawService.do",
        params,
        on_attempt=on_request_attempt,
        timeout=DETAIL_REQUEST_TIMEOUT_SECONDS,
        non_retry_statuses=() if retry_not_found else {404},
    )
    root = ElementTree.fromstring(resp.content)
    _require_no_api_error(root, f"ordin detail ID={ordinance_id}")
    root_text = "".join(root.itertext())
    if root.tag == "Law" and "일치하는 자치법규가 없습니다" in root_text:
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
    return resp.content


def validate_recovery(entry: dict, raw: bytes) -> None:
    detail = parse_ordinance_xml(raw)
    metadata = detail["metadata"]
    if any(not entry.get(k) or metadata[k] != entry[k] for k in ("자치법규ID", "자치법규일련번호", "공포일자")):
        raise RuntimeError("Ordinance detail does not match the history listing")
    if (entry.get("제개정구분명") == "폐지") != (metadata["제개정구분"] == "폐지"):
        raise RuntimeError("Ordinance repeal status does not match the listing")
    _require_body(detail)


def _require_body(detail: dict) -> None:
    if detail["metadata"]["제개정구분"] != "폐지" and not any(a["조문내용"].strip() for a in detail["articles"]):
        raise RuntimeError("Expected an ordinance body for the listed revision")
