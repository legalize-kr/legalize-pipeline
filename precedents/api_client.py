"""Thin wrapper around law.go.kr OpenAPI for precedents."""

import logging
from xml.etree import ElementTree

import requests

from core.http import make_request
from core.quota_budget import record_attempt
from core.source_xml import no_match, parse_xml, read_search, read_xml, require_success, search_text
from core.throttle import Throttle

from . import cache
from .config import (
    BACKOFF_BASE_SECONDS,
    LAW_API_BASE,
    LAW_API_KEY,
    MAX_RETRIES,
    REQUEST_DELAY_SECONDS,
)

logger = logging.getLogger(__name__)

_throttle = Throttle(REQUEST_DELAY_SECONDS)


def _request(url: str, params: dict) -> requests.Response:
    """Make a throttled request with retry and exponential backoff."""
    return make_request(
        url, params,
        throttle=_throttle,
        api_key=LAW_API_KEY,
        max_retries=MAX_RETRIES,
        backoff_base=BACKOFF_BASE_SECONDS,
        on_attempt=lambda: record_attempt("precedents"),
    )


def search_precedents(
    query: str = "",
    page: int = 1,
    display: int = 100,
    sort: str = "dasc",
    court: str = "",
    date_range: str = "",
) -> dict:
    """Search precedents via the search API.

    Returns dict with keys: totalCnt, page, precedents (list of precedent metadata dicts).
    """
    params = {
        "target": "prec",
        "type": "XML",
        "query": query,
        "page": str(page),
        "display": str(display),
        "sort": sort,
    }
    if court:
        params["curt"] = court
    if date_range:
        params["prncYd"] = date_range

    _, root = read_search(lambda: _request(f"{LAW_API_BASE}/lawSearch.do", params), params)
    fields = (
        "판례일련번호", "사건명", "사건번호", "선고일자",
        "선고", "법원명", "법원종류코드", "사건종류명",
        "사건종류코드", "판결유형", "데이터출처명", "판례상세링크",
    )
    items = [{name: search_text(item.find(name), page) for name in fields} for item in root.findall(".//prec")]
    return {"totalCnt": int(root.findtext("totalCnt")), "page": page, "precedents": items}


class NoResultError(RuntimeError):
    """Raised when the detail API returns a "no matching precedent" response.

    The upstream API returns HTTP 200 with ``<Law>일치하는 판례가 없습니다...</Law>``
    for certain IDs that the search API lists but the detail API cannot resolve.
    These responses must not be cached as valid precedent XML.
    """

    def __init__(self, prec_id: str, message: str) -> None:
        super().__init__(f"No precedent for ID {prec_id}: {message}")
        self.prec_id = prec_id
        self.message = message


def _require_precedent(root: ElementTree.Element, prec_id: str) -> None:
    if no_match(root, "판례"):
        raise NoResultError(prec_id, root.text.strip())
    if (root.tag != "PrecService" or root.findtext("판례정보일련번호") != prec_id
            or not any(root.findtext(field, "").strip() for field in ("판례내용", "판결요지", "판시사항"))):
        raise RuntimeError(f"Invalid precedent detail for ID {prec_id}")


def valid_cached_detail(prec_id: str, raw: bytes) -> bool:
    try:
        root = parse_xml(raw, f"precedent XML cache ID={prec_id}")
        require_success(root, f"precedent cache ID={prec_id}")
        _require_precedent(root, prec_id)
    except NoResultError:
        # Legacy no-match records are explicitly rechecked by the cache refresh.
        raise
    except (ElementTree.ParseError, RuntimeError):
        logger.warning("Invalid precedent cache ID=%s. Checking the source.", prec_id)
        return False
    return True


def get_precedent_detail(prec_id: str | int, *, refresh: bool = False) -> bytes:
    """Fetch raw precedent detail XML by ID.

    Checks cache first unless ``refresh`` is true. Fetches from API if not cached,
    validates that the
    response root tag is ``PrecService``, stores to cache, and returns raw
    XML bytes. Raises :class:`NoResultError` for the "no matching precedent"
    error response so the caller can record the ID in the negative cache
    without polluting the positive cache.
    """
    prec_id = str(prec_id)

    cached = None if refresh else cache.get_detail(prec_id)
    if cached is not None and valid_cached_detail(prec_id, cached):
        return cached
    params = {"target": "prec", "ID": prec_id, "type": "XML"}
    raw, root = read_xml(lambda: _request(f"{LAW_API_BASE}/lawService.do", params),
                         f"precedent XML ID={prec_id}")
    if no_match(root, "판례"):
        previous = cache.get_detail(prec_id) if refresh else cached
        if previous is not None and not valid_cached_detail(prec_id, previous):
            raise RuntimeError(f"Cannot confirm absence with an invalid precedent cache ID={prec_id}")
    _require_precedent(root, prec_id)
    cache.put_detail(prec_id, raw)
    return raw
