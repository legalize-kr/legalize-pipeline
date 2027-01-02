"""Bounded reads of law.go.kr XML. Only verified original bytes enter a detail cache."""

import hashlib
import logging
import re
import time
from collections.abc import Callable
from html import unescape
from xml.etree import ElementTree

import requests

from .config import BACKOFF_BASE_SECONDS

logger = logging.getLogger(__name__)

_SEARCH_ROOTS = {
    "law": {"LawSearch"},
    "prec": {"PrecSearch"},
    "admrul": {"AdmRulSearch"},
    "admrulOldAndNew": {"OldAndNewLawSearch"},
    "ordin": {"OrdinSearch", "LawSearch"},
}


class InvalidPage(RuntimeError):
    """An XML document was returned, but it is not the requested search page."""


class RepeatedSourceError(RuntimeError):
    """An identical, recognized upstream error page was returned twice."""

    description = "upstream error for"

    def __init__(self, serial: str, page: bytes):
        self.serial = serial
        self.sha256 = hashlib.sha256(page).hexdigest()
        super().__init__(f"Repeated {self.description} {serial} sha256={self.sha256}")


def can_check_alternate(error: requests.RequestException) -> bool:
    """A different lookup key can help with a broken resource, never a service policy."""
    if error.response is not None:
        return error.response.status_code in {404, 408, 500, 502, 503, 504}
    transport = (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError,
                 requests.exceptions.ContentDecodingError)
    return isinstance(error, transport) and not isinstance(error, (requests.exceptions.SSLError, requests.exceptions.ProxyError))


class RepeatedPageCheck:
    """Compare the first two responses of one request, ignoring failed transfers without a response."""

    def __init__(self, identify: Callable[[int, bytes], RepeatedSourceError | None]):
        self.identify = identify
        self.first: RepeatedSourceError | None = None
        self.status: int | None = None
        self.seen = False

    def __call__(self, error: requests.RequestException) -> bool:
        response = error.response
        if response is None and can_check_alternate(error):
            return False
        if self.first:
            if (response is not None and response.status_code == self.status
                    and hashlib.sha256(response.content).hexdigest() == self.first.sha256):
                raise self.first from error
            raise RuntimeError(f"Changed upstream error for {self.first.serial}") from error
        if not self.seen and response is not None:
            self.status = response.status_code
            self.first = self.identify(self.status, response.content)
        self.seen = True
        return False


def require_success(root: ElementTree.Element, context: str) -> None:
    result = root.findtext("result", "")
    if "실패" in result:
        # The service may echo request parameters in its diagnostic fields.
        reason = "사용자 정보 검증 실패" if "사용자 정보 검증" in result else "요청 실패"
        raise RuntimeError(f"API error ({context}): {reason}")
    for field in ("resultCode", "retCode"):
        if root.findtext(field, "00").strip() not in {"00", "0"}:
            raise RuntimeError(f"API error ({context}): {field} indicates failure")
    for field in ("resultMsg", "retMsg"):
        message = root.findtext(field, "").strip().lower()
        if message and message not in {"success", "normal service.", "정상", "성공"}:
            raise RuntimeError(f"API error ({context}): unexpected {field}")


def parse_xml(content: bytes, context: str, parser=ElementTree.fromstring) -> ElementTree.Element:
    try:
        return parser(content)
    except (ElementTree.ParseError, LookupError, ValueError) as exc:
        prefix = content.removeprefix(b"\xef\xbb\xbf")[:128].lstrip().lower()
        kind = "html" if prefix.startswith((b"<html", b"<!doctype html")) else "xml" if prefix.startswith(b"<") else "other"
        logger.warning("Malformed %s position=%s bytes=%d sha256=%s format=%s code=%s",
                       context, getattr(exc, "position", None), len(content), hashlib.sha256(content).hexdigest(),
                       kind, getattr(exc, "code", type(exc).__name__))
        if isinstance(exc, ElementTree.ParseError):
            raise
        # Expat also raises LookupError and ValueError for unknown or unsupported encodings.
        raise ElementTree.ParseError(f"Invalid XML encoding for {context}") from exc


def read_xml(fetch: Callable[[], requests.Response], context: str, *, parser=ElementTree.fromstring,
             retries: int = 1, validate: Callable[[ElementTree.Element], None] | None = None,
             ) -> tuple[bytes, ElementTree.Element]:
    """Repeat only bad XML or a wrong page. Transport and quota errors keep their own budgets."""
    for attempt in range(retries + 1):
        try:
            response = fetch()
        except (requests.HTTPError, RepeatedSourceError) as exc:
            if attempt and (isinstance(exc, RepeatedSourceError)
                            or exc.response is not None and exc.response.status_code == 404):
                raise RuntimeError(f"Inconsistent detail errors for {context}") from exc
            raise
        if getattr(response, "status_code", 200) != 200:
            raise RuntimeError(f"Unexpected HTTP status for {context}: {response.status_code}")
        raw = response.content
        try:
            root = parse_xml(raw, context, parser)
            require_success(root, context)
            if attempt and root.tag == "Law":
                raise RuntimeError(f"Inconsistent detail errors for {context}")
            if validate:
                validate(root)
            return raw, root
        except (ElementTree.ParseError, InvalidPage) as exc:
            if isinstance(exc, InvalidPage):
                logger.warning("%s bytes=%d sha256=%s", exc, len(raw), hashlib.sha256(raw).hexdigest())
            if attempt == retries:
                raise
            time.sleep(BACKOFF_BASE_SECONDS)


def _search_root(content: bytes, query: str) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(content)
    except ElementTree.ParseError:
        # Only the echoed keyword may contain HTML entities. Verify the exact query
        # before substituting in a parse copy. Never decode rows, links or CDATA.
        if not query or any(c in query for c in "<>&"):
            raise
        matches = re.findall("<키워드>([^<]*)</키워드>".encode(), content)
        if len(matches) != 1 or b"&" not in matches[0] or unescape(matches[0].decode()) != query:
            raise
        keyword = "<키워드>".encode() + matches[0] + "</키워드>".encode()
        root = ElementTree.fromstring(content.replace(keyword, f"<키워드>{query}</키워드>".encode(), 1))
        if root.findtext("키워드") != query:
            raise
        return root


def read_search(fetch: Callable[[], requests.Response], params: dict, *, retries: int = 1):
    target = params["target"]
    context = f"{target} XML page={params['page']} nw={params.get('nw', '')}"

    def validate(root: ElementTree.Element) -> None:
        total = root.findtext("totalCnt", "").strip()
        if (root.tag not in _SEARCH_ROOTS[target] or root.findtext("target", target) != target
                or not total.isascii() or not total.isdecimal()
                or root.findtext("page", "").strip() != params["page"]):
            raise InvalidPage(f"Unexpected search response for {context}")

    return read_xml(fetch, context, retries=retries, validate=validate,
                    parser=lambda raw: _search_root(raw, params.get("query", "")))


def search_text(node: ElementTree.Element | None, page: int) -> str:
    if node is None:
        return ""
    if not len(node):
        return node.text or ""
    # Even zero-padded numbers can be split around search highlights.
    if any(child.tag != "strong" or child.attrib != {"class": "tbl_tx_type"} or len(child) or not child.text
           for child in node):
        raise RuntimeError(f"Unexpected markup in search page {page} field {node.tag}")
    return "".join(node.itertext())


def error_script(content: bytes) -> str:
    """Recognize the provider's otherwise empty XHTML error template, never a mixed response."""
    try:
        root = ElementTree.fromstring(content)
    except (ElementTree.ParseError, LookupError, ValueError):
        return ""
    ns = "{http://www.w3.org/1999/xhtml}"
    if root.tag != ns + "html" or [child.tag for child in root] != [ns + "head", ns + "body"]:
        return ""
    head, body = root
    if (len(body) or any((node.text or "").strip() for node in (root, head, body))
            or any((node.tail or "").strip() for node in root.iter())
            or any(len(node) or (node.tag == ns + "meta" and node.text) for node in head)
            or [node.tag for node in head if node.tag != ns + "meta"] != [ns + "title", ns + "script"]
            or head.findtext(ns + "title") != "Error"):
        return ""
    return head.findtext(ns + "script") or ""


def xml_error_page(content: bytes) -> bool:
    return re.fullmatch(r'\s*alert\("XML 파싱중 오류 발생"\);\s*history\.back\(\);\s*', error_script(content)) is not None


def no_match(root: ElementTree.Element, kind: str) -> bool:
    """Do not turn a partial match, error payload or mixed XML into a negative record."""
    particle = "이" if kind == "행정규칙" else "가"
    message = f"일치하는 {kind}{particle} 없습니다"
    return root.tag == "Law" and not len(root) and " ".join((root.text or "").split()) in {
        message, message + ".", f"{message}. {kind}명을 확인하여 주십시오.",
    }
