"""Thin wrapper around law.go.kr OpenAPI."""

import logging
import re
import time
from datetime import date
from html import unescape
from xml.etree import ElementTree

import requests

from . import cache
from .config import (
    BACKOFF_BASE_SECONDS,
    LAW_API_BASE,
    LAW_API_KEY,
    MAX_RETRIES,
    REQUEST_DELAY_SECONDS,
)
from .history_allowlist import load_allowlist as load_empty_history_allowlist
from core.http import make_request
from core.inventory import InventoryChanged, check_page, retry_inventory
from core.quota_budget import ensure_headroom, record_attempt
from core.source_xml import (
    RepeatedPageCheck, RepeatedSourceError, parse_xml, read_search, read_xml, require_success, search_text, xml_error_page,
)
from core.throttle import Throttle

logger = logging.getLogger(__name__)

_throttle = Throttle(REQUEST_DELAY_SECONDS)
_EMPTY_HISTORY_RETRIES = min(MAX_RETRIES, 3)


def _raise_if_html_api_error(text: str, context: str) -> None:
    result_match = re.search(r"<result>\s*(.*?)\s*</result>", text, re.DOTALL)
    if not result_match:
        return
    result = unescape(re.sub(r"<[^>]+>", "", result_match.group(1)).strip())
    if "실패" not in result:
        return
    reason = "사용자 정보 검증 실패" if "사용자 정보 검증" in result else "요청 실패"
    raise RuntimeError(f"API error for {context}: {reason}")


def _absolute_law_url(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("/"):
        return f"https://www.law.go.kr{value}"
    if value.startswith("http://") or value.startswith("https://"):
        return value
    return f"https://www.law.go.kr/{value}"


def _attachments_from_xml(root: ElementTree.Element) -> list[dict]:
    attachments = []
    for node in root.findall(".//별표단위"):
        file_link = _absolute_law_url(
            node.findtext("별표서식파일링크", "") or node.findtext("별표파일링크", "")
        )
        pdf_link = _absolute_law_url(
            node.findtext("별표서식PDF파일링크", "") or node.findtext("별표PDF파일링크", "")
        )
        if not file_link and not pdf_link:
            continue
        attachment = {
            "별표번호": (node.findtext("별표번호", "") or "").strip(),
            "별표가지번호": (node.findtext("별표가지번호", "") or "").strip(),
            "별표구분": (node.findtext("별표구분", "") or "").strip() or "별표",
            "제목": (node.findtext("별표제목", "") or "").strip(),
        }
        if file_link:
            attachment["파일링크"] = file_link
        if pdf_link:
            attachment["PDF링크"] = pdf_link
        attachments.append(attachment)
    return attachments


class RepeatedDetailFailure(RepeatedSourceError):
    description = "law detail error page for MST"


def _missing_page(status: int, raw: bytes) -> bool:
    if status == 200:
        return xml_error_page(raw)
    if status not in (404, 500):
        return False
    try:
        root = ElementTree.fromstring(raw)
    except (ElementTree.ParseError, LookupError, ValueError):
        return False
    ns = "{http://www.w3.org/1999/xhtml}"
    return (root.tag == ns + "html" and root.findtext(f"{ns}head/{ns}title") == "국가법령정보센터 | 오류페이지"
            and root.findtext(f".//{ns}h2", "").strip() == ":: 페이지를 찾을수 없습니다.")


def _request(
    url: str,
    params: dict,
    *,
    max_retries: int = MAX_RETRIES,
) -> requests.Response:
    """Make a throttled request with retry and exponential backoff."""
    def identify(status: int, raw: bytes) -> RepeatedDetailFailure | None:
        return RepeatedDetailFailure(params["MST"], raw) if _missing_page(status, raw) else None

    return make_request(
        url, params,
        throttle=_throttle,
        api_key=LAW_API_KEY,
        max_retries=max_retries,
        backoff_base=BACKOFF_BASE_SECONDS,
        on_attempt=lambda: record_attempt("laws"),
        non_retry_error=RepeatedPageCheck(identify) if "MST" in params else None,
    )


def search_laws(
    query: str = "",
    page: int = 1,
    display: int = 20,
    sort: str = "lasc",
    law_type: str = "",
    date_from: str = "",
    date_to: str = "",
    include_pending: bool = False,
) -> dict:
    """Search laws via the search API.

    Returns dict with keys: totalCnt, page, laws (list of law metadata dicts).
    """
    params = {
        "target": "law",
        "type": "XML",
        "query": query,
        "page": str(page),
        "display": str(display),
        "sort": sort,
    }
    if law_type:
        params["knd"] = law_type
    if include_pending:
        params["nw"] = "1"
    if date_from and date_to:
        params["ancYd"] = f"{date_from}~{date_to}"

    _, root = read_search(lambda: _request(f"{LAW_API_BASE}/lawSearch.do", params), params)
    fields = (
        "법령일련번호", "현행연혁코드", "법령명한글", "법령약칭명",
        "법령ID", "공포일자", "공포번호", "제개정구분명",
        "소관부처명", "시행일자", "법령상세링크",
    )
    items = [{name: search_text(item.find(name), page) for name in fields} for item in root.findall(".//law")]
    return {"totalCnt": int(root.findtext("totalCnt")), "page": page, "laws": items}


@retry_inventory
def collect_laws(search, *, max_pages: int | None = None, **filters) -> list[dict]:
    """Read a single coherent current or date-filtered law inventory."""
    rows = []
    issuances = {}
    seen = set()
    fields = ("법령ID", "법령명한글", "공포일자", "공포번호", "소관부처명", "제개정구분명")
    total = None
    page = 1
    while True:
        result = search(query="", page=page, display=100, **filters)
        if total is None:
            total = result["totalCnt"]
            if max_pages is not None and total > max_pages * 100:
                raise RuntimeError(f"laws.update pagination exceeded max_pages={max_pages} (totalCnt={total})")
            if not total and not filters.get("date_from"):
                raise InventoryChanged("Incomplete full law inventory")
        check_page(result, "laws", page, 100, total)
        for row in result["laws"]:
            mst = row.get("법령일련번호") or ""
            key = (mst, row.get("현행연혁코드"), row.get("시행일자"))
            if not mst.isascii() or not mst.isdecimal() or key in seen:
                raise InventoryChanged(f"Invalid or repeated law row on page {page}")
            seen.add(key)
            # One issuance can have both current and future effective dates.
            issuance = tuple(row.get(k) for k in fields)
            if issuances.setdefault(mst, issuance) != issuance:
                raise InventoryChanged(f"Conflicting law issuance MST={mst} on page {page}")
        rows.extend(result["laws"])
        logger.info("Search page %s: %s/%s", page, len(rows), total)
        if len(rows) == total:
            return rows
        page += 1


def _item_from_xml(node: ElementTree.Element) -> dict:
    return {
        "목번호": node.findtext("목번호", ""),
        "목가지번호": node.findtext("목가지번호", ""),
        "목내용": node.findtext("목내용", ""),
    }


def _subparagraphs_from_xml(paragraph: ElementTree.Element) -> list[dict]:
    """Parse both nested and sibling item layouts in document order."""
    subparagraphs = []
    current_subparagraph = None
    for node in paragraph.iter():
        if node.tag == "호":
            current_subparagraph = {
                "호번호": node.findtext("호번호", ""),
                "호가지번호": node.findtext("호가지번호", ""),
                "호내용": node.findtext("호내용", ""),
                "목": [],
            }
            subparagraphs.append(current_subparagraph)
        elif node.tag == "목" and current_subparagraph is not None:
            current_subparagraph["목"].append(_item_from_xml(node))
    return subparagraphs


def _require_law(root: ElementTree.Element, mst: str, *, live: bool = False) -> None:
    # Most lawService responses omit the serial. The publisher additionally
    # matches the title, date and all joint issuers against lsHistory.
    key = root.get("법령키")
    identity = root.findtext("기본정보/법령ID", "")
    issued = root.findtext("기본정보/공포일자", "")
    number = root.findtext("기본정보/공포번호", "")
    if (root.tag not in ({"법령"} if live else {"법령", "law"})
            or key is not None and (not identity or not issued or key != identity + issued + number
                                    or root.find(".//조문단위") is None)
            or not root.findtext("기본정보/법령명_한글", "").strip()
            or root.findtext("기본정보/법령일련번호", mst) != mst):
        raise RuntimeError(f"Unexpected law response for MST={mst}")


def cached_law_root(mst: str, raw: bytes) -> ElementTree.Element | None:
    try:
        root = parse_xml(raw, f"law XML cache MST={mst}")
        require_success(root, f"law cache MST={mst}")
        _require_law(root, mst)
        return root
    except (ElementTree.ParseError, RuntimeError):
        logger.warning("Invalid law cache MST=%s", mst)
        return None


def get_law_detail(
    mst_id: str | int,
    *,
    max_retries: int = MAX_RETRIES,
    live: bool = False,
) -> dict:
    """Fetch full law text and metadata by MST ID.

    Live reads bypass both cache operations until the publisher verifies the XML.
    """
    params = {
        "target": "law",
        "MST": str(mst_id),
        "type": "XML",
    }

    mst = str(mst_id)
    cached = None if live else cache.get_detail(mst)
    root = cached_law_root(mst, cached) if cached is not None else None
    if root is not None:
        raw = cached
    else:
        raw, root = read_xml(
            lambda: _request(f"{LAW_API_BASE}/lawService.do", params, max_retries=max_retries),
            f"law XML MST={mst}", retries=min(1, max_retries),
        )
        _require_law(root, mst, live=live)

    # Parse metadata
    metadata = {
        "법령명한글": root.findtext(".//법령명_한글", ""),
        "법령MST": str(mst_id),
        "법령ID": root.findtext(".//법령ID", ""),
        "법령구분": root.findtext(".//법종구분", ""),
        "법령구분코드": root.findtext(".//법종구분코드", ""),
        "소관부처명": root.findtext(".//소관부처명", ""),
        "소관부처코드": root.findtext(".//소관부처코드", ""),
        "공포일자": root.findtext(".//공포일자", ""),
        "공포번호": root.findtext(".//공포번호", ""),
        "시행일자": root.findtext(".//시행일자", ""),
        "제개정구분": root.findtext(".//제개정구분명", ""),
        "법령분야": root.findtext(".//법령분류명", ""),
    }

    # Parse articles (조문)
    articles = []
    for jo in root.findall(".//조문단위"):
        article = {
            "조문번호": jo.findtext("조문번호", ""),
            "조문가지번호": jo.findtext("조문가지번호", ""),
            "조문여부": jo.findtext("조문여부", ""),
            "조문제목": jo.findtext("조문제목", ""),
            "조문내용": jo.findtext("조문내용", ""),
        }
        # Parse 항 (paragraphs)
        paragraphs = []
        for hang in jo.findall(".//항"):
            para = {
                "항번호": hang.findtext("항번호", ""),
                "항가지번호": hang.findtext("항가지번호", ""),
                "항내용": hang.findtext("항내용", ""),
            }
            para["호"] = _subparagraphs_from_xml(hang)
            paragraphs.append(para)
        article["항"] = paragraphs
        articles.append(article)

    # Parse 부칙 (supplementary provisions)
    addenda = []
    for buchik in root.findall(".//부칙단위"):
        addenda.append({
            "부칙공포일자": buchik.findtext("부칙공포일자", ""),
            "부칙공포번호": buchik.findtext("부칙공포번호", ""),
            "부칙내용": buchik.findtext("부칙내용", ""),
        })

    # Cache raw XML after successful parse (skip error responses)
    if not live and raw != cached:
        cache.put_verified_detail(mst, metadata["법령ID"], raw)

    return {
        "metadata": metadata,
        "articles": articles,
        "addenda": addenda,
        "attachments": _attachments_from_xml(root),
        "raw_xml": raw,
    }


def _parse_dot_date(raw: str) -> str:
    """Parse dot-separated date like '1958.2.22' into 'YYYYMMDD' format."""
    raw = raw.strip()
    if not raw:
        return ""
    parts = raw.split(".")
    if len(parts) == 3:
        return f"{parts[0]}{int(parts[1]):02d}{int(parts[2]):02d}"
    # Already compact or unexpected format
    return raw.replace(".", "")


def normalize_history_law_name(value: str) -> str:
    """Normalize equivalent law-name typography for matching and deduplication."""

    normalized = (value or "").translate(
        str.maketrans({"·": "ㆍ", "・": "ㆍ", "･": "ㆍ"})
    )
    return re.sub(r"\s+", "", normalized)


def validate_issuance(listed: dict, detail: dict) -> None:
    """Compare the law title, date and all (type, number) pairs against lsHistory."""
    mst = listed["법령일련번호"]
    meta = detail["metadata"]
    if (not meta.get("법령ID") or meta["공포일자"] != listed["공포일자"]
            or normalize_history_law_name(meta["법령명한글"]) != normalize_history_law_name(listed["법령명한글"])):
        raise RuntimeError(f"Law detail does not match the listed issuance for MST={mst}")
    if "," not in listed["법령구분"] and "," not in listed["공포번호"]:
        if (meta["법령구분"] != listed["법령구분"] or not meta["공포번호"]
                or meta["공포번호"].lstrip("0") != listed["공포번호"].lstrip("0")):
            raise RuntimeError(f"Law detail does not match the listed issuance for MST={mst}")
        return

    # Match the full set of ministry/number pairs, then sort by the XML primary.
    basic = ElementTree.fromstring(detail["raw_xml"]).find("기본정보")
    kinds = [kind.strip() for kind in listed["법령구분"].split(",")]
    numbers = [number.strip() for number in listed["공포번호"].split(",")]
    if kinds[-1] == numbers[-1] == "":
        # lsHistory can leave one empty joint slot after a single issuer.
        kinds.pop()
        numbers.pop()
    if basic is not None and len(kinds) == len(numbers) and all(kinds):
        pairs = [(basic.findtext("법종구분", ""), basic.findtext("공포번호", ""))]
        pairs.extend((order.findtext("공동부령구분", ""), order.findtext("공포번호", ""))
                     for order in basic.findall("공동부령정보/공동부령"))
        if (pairs[0] == (detail["metadata"]["법령구분"], detail["metadata"]["공포번호"])
                and all(n.isdecimal() for n in numbers) and all(n.isdecimal() for _, n in pairs)
                and sorted((k, int(n)) for k, n in zip(kinds, numbers)) == sorted((k, int(n)) for k, n in pairs)):
            return
    raise RuntimeError(f"Joint order does not match the listed issuance for MST={mst}")


def _active_known_empty_history(law_name: str) -> dict | None:
    """Return an active known-empty allowlist entry for a law name, if any."""

    allowlist = load_empty_history_allowlist()
    stem = cache.history_path_for(law_name).stem
    entry = allowlist.get(stem) or allowlist.get(law_name)
    if entry is None or date.fromisoformat(entry["expires_on"]) <= date.today():
        return None
    return entry


def _merge_history_entries(cached: list[dict], fetched: list[dict]) -> list[dict]:
    """Merge append-only history by MST, preferring refreshed metadata."""
    by_mst = {
        entry["법령일련번호"]: entry
        for entry in cached
        if entry.get("법령일련번호")
    }
    for entry in fetched:
        mst = entry.get("법령일련번호")
        if mst:
            by_mst[mst] = entry
    return sorted(
        by_mst.values(),
        key=lambda entry: (entry.get("공포일자", ""), entry["법령일련번호"]),
    )


def retain_history_entry(entry: dict) -> None:
    """Keep a verified daily issuance in the same append-only history as title searches."""
    name = entry["법령명한글"]
    row = {k: v for k, v in entry.items() if k != "현행연혁코드"}
    cache.put_history(name, _merge_history_entries(cache.get_history(name) or [], [row]))


def _history_query_candidates(law_name: str) -> list[str]:
    """Return bounded fallback queries for upstream full-name search failures."""

    candidates = [law_name]
    canonical_dots = law_name.translate(str.maketrans({"·": "ㆍ", "・": "ㆍ", "･": "ㆍ"}))
    if canonical_dots != law_name:
        candidates.append(canonical_dots)

    if len(law_name) >= 40:
        tokens = re.split(r"[\s·ㆍ・･]+", law_name)
        longest = max((token for token in tokens if len(token) >= 4), key=len, default="")
        if longest:
            candidates.append(longest)
        candidates.append(law_name[-20:])

    return list(dict.fromkeys(candidate for candidate in candidates if candidate))


def _history_rows(rows: list[str]):
    for row in rows:
        mst = re.search(r"MST=(\d+)", row)
        if not mst:
            continue
        tds = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
        if len(tds) < 8:
            continue
        cells = [unescape(re.sub(r"<[^>]+>", "", td)).strip() for td in tds]
        yield cells, {
            "법령일련번호": mst[1],
            "법령명한글": cells[1],
            "제개정구분명": cells[3],
            "법령구분": cells[4],
            "공포번호": cells[5].replace("제 ", "").replace("호", "").strip(),
            "공포일자": _parse_dot_date(cells[6]),
            "시행일자": _parse_dot_date(cells[7]),
        }


def _history_total(text: str) -> int | None:
    count = re.search(r"총\s*<strong>([0-9]+)</strong>", text)
    return int(count[1]) if count else None


@retry_inventory
def fetch_history_inventory(*, display: int = 500) -> dict[str, dict]:
    """Read lsHistory independently of current names, including standalone repeals."""
    inventory = {}
    page = 1
    total = None
    ensure_headroom(expected_requests=1, corpus="laws")
    while True:
        resp = _request(f"{LAW_API_BASE}/lawSearch.do", {
            "target": "lsHistory", "query": "", "type": "HTML",
            "display": str(display), "page": str(page),
        })
        _raise_if_html_api_error(resp.text, f"law history page {page}")
        count = _history_total(resp.text)
        if not count:
            raise InventoryChanged(f"Missing law history total on page {page}")
        if total is None:
            total = count
            ensure_headroom(expected_requests=(total - 1) // display, corpus="laws")
        offset = (page - 1) * display
        rows = list(_history_rows(re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.DOTALL)))
        if count != total or len(rows) != min(display, total - offset):
            raise InventoryChanged(f"Incomplete law history on page {page}")
        for index, (cells, entry) in enumerate(rows, offset + 1):
            if (len(cells) != 9 or cells[0] != str(index) or not entry["법령명한글"]
                    or not re.fullmatch(r"[0-9]{8}", entry["공포일자"])
                    or cells[8] not in ("현행", "시행예정", "연혁")):
                raise RuntimeError(f"Invalid law history row {index}")
            serial = entry["법령일련번호"]
            previous = inventory.get(serial)
            # A single promulgation can have several effective dates.
            if previous and any(previous[k] != v for k, v in entry.items() if k != "시행일자"):
                raise InventoryChanged(f"Conflicting law history rows for MST={serial}")
            if not previous or cells[8] != "연혁":
                inventory[serial] = {**entry, "현행연혁코드": cells[8]}
        if page * display >= total:
            return inventory
        page += 1


@retry_inventory
def _fetch_history_query(query: str, normalized_law_name: str) -> tuple[list[dict], set[str]]:
    """Fetch one lsHistory query and retain rows matching the target full name."""

    entries: list[dict] = []
    candidate_names: set[str] = set()
    total = None
    seen_pages = set()
    page = 1
    while True:
        resp = _request(f"{LAW_API_BASE}/lawSearch.do", {
            "target": "lsHistory",
            "query": query,
            "type": "HTML",
            "display": "100",
            "page": str(page),
        })
        _raise_if_html_api_error(resp.text, f"law history query={query!r}")

        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.DOTALL)
        batch = list(_history_rows(rows))
        count = _history_total(resp.text)
        if page == 1:
            total = count
        offset = (page - 1) * 100
        if total is not None:
            if (count != total or len(batch) != min(100, total - offset)
                    or any(cells[0] != str(i) for i, (cells, _) in enumerate(batch, offset + 1))):
                raise InventoryChanged(f"Incomplete law history query on page {page}")
        else:
            signature = tuple(entry["법령일련번호"] for _, entry in batch)
            if count is not None or (len(rows) >= 10 and (not batch or signature in seen_pages)):
                raise InventoryChanged(f"Inconsistent law history query on page {page}")
            seen_pages.add(signature)
        for _, entry in batch:
            name = entry["법령명한글"]
            candidate_names.add(name)
            if normalize_history_law_name(name) != normalized_law_name:
                continue
            entries.append(entry)

        if (page * 100 >= total if total is not None else len(rows) < 10):
            break
        page += 1

    return entries, candidate_names


def get_law_history(law_name: str, refresh: bool = False) -> list[dict]:
    """Fetch amendment history for a law via lsHistory HTML endpoint.

    Args:
        law_name: Law name (e.g., "민법"). History rows must match the full name
            after whitespace normalization.
        refresh: If True, bypass the local history cache and refetch from the API.
            Refreshed entries replace cached metadata for the same MST, while
            cached MSTs missing from a transient upstream response are retained.

    Returns list of dicts sorted oldest-first, each with:
    법령일련번호, 법령명한글, 제개정구분명, 법령구분, 공포번호, 공포일자, 시행일자
    """
    cached = cache.get_history(law_name)
    if not refresh:
        if cached:
            logger.debug(f"Cache hit: history law_name={law_name}")
            return cached
        if cached == []:
            logging.info("rewriting poisoned empty cache for %s", law_name)

    normalized_law_name = normalize_history_law_name(law_name)

    for attempt in range(1, _EMPTY_HISTORY_RETRIES + 1):
        all_entries: list[dict] = []
        candidate_names: set[str] = set()
        for query in _history_query_candidates(law_name):
            entries, names = _fetch_history_query(query, normalized_law_name)
            candidate_names.update(names)
            if entries:
                all_entries = entries
                if query != law_name:
                    logger.info("History fallback query recovered %s via %s", law_name, query)
                break

        if all_entries or attempt == _EMPTY_HISTORY_RETRIES:
            break

        known_empty = _active_known_empty_history(law_name)
        if known_empty is not None:
            logger.warning(
                "Known empty history response for %s; reason=%s expires_on=%s; not retrying",
                law_name,
                known_empty["reason"],
                known_empty["expires_on"],
            )
            break

        if candidate_names:
            candidates = sorted(candidate_names)
            logger.warning(
                "History response for %s had no exact name match; "
                "candidate_count=%s candidate_sample=%s; not retrying",
                law_name,
                len(candidates),
                candidates[:5],
            )
            break

        delay = BACKOFF_BASE_SECONDS * attempt
        logger.warning(
            "Empty history response for %s; attempt %s/%s completed; retrying in %.1fs",
            law_name,
            attempt,
            _EMPTY_HISTORY_RETRIES,
            delay,
        )
        time.sleep(delay)

    cached_entries = cached or []
    fetched_msts = {entry["법령일련번호"] for entry in all_entries}
    preserved_msts = {
        entry["법령일련번호"]
        for entry in cached_entries
        if entry.get("법령일련번호")
        and entry["법령일련번호"] not in fetched_msts
    }
    all_entries = _merge_history_entries(cached_entries, all_entries)
    if refresh and preserved_msts:
        logger.warning(
            "History refresh for %s omitted %s cached MSTs; preserving sample=%s",
            law_name,
            len(preserved_msts),
            sorted(preserved_msts)[:5],
        )
    cache.put_history(law_name, all_entries)
    return all_entries
