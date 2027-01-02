"""Read two provider defects outside ordinance articles. Never rewrite the cached bytes."""

import logging
import re
from xml.etree import ElementTree

logger = logging.getLogger(__name__)
_MARKER = "_ordinance_xml_defect"
_DEPARTMENT = re.compile(r"(<담당부서명>[^<>]+)</br>([^<>]+</담당부서명>)")


def _has_payload(root: ElementTree.Element) -> bool:
    # A successful parse must not hide missing or partially extracted articles.
    texts = [node for article in root.iter() if article.tag in {"조문단위", "조"}
             for node in article if node.tag in {"조문내용", "조내용"}]
    return not any(len(node) for node in texts) and (
        root.findtext("자치법규기본정보/제개정정보") == "폐지"
        or any((node.text or "").strip() for node in texts)
    )


def parse_detail(raw: bytes | str) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(raw)
    except ElementTree.ParseError as error:
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        except UnicodeDecodeError:
            raise error from None
        if _MARKER in text or "<!DOCTYPE" in text:
            raise
        # Insert a temporary child at the exact defect, then verify its parsed
        # location. Literal lookalikes in CDATA and comments cannot authorize it.
        marker = f"<{_MARKER}/>"
        if "\0" in text:
            if text.count("\0") != 2 or "\0\0]]>" not in text:
                raise
            path = "개정문/개정문내용"
            marked = text.replace("\0\0]]>", "]]>" + marker)
            literal = ""
        else:
            path = "자치법규기본정보/담당부서명"
            marked, count = _DEPARTMENT.subn(r"\1" + marker + r"\2", text)
            if count != 1:
                raise
            literal = "</br>"

        try:
            root = ElementTree.fromstring(marked)
        except ElementTree.ParseError:
            raise error from None
        fields = root.findall(path)
        if (root.tag != "LawService" or len(root.findall("자치법규기본정보")) != 1
                or len(fields) != 1 or len(fields[0]) != 1 or fields[0][0].tag != _MARKER
                or not _has_payload(root)):
            raise
        for tag in ("자치법규ID", "자치법규일련번호"):
            node = root.find(f"자치법규기본정보/{tag}")
            if (node is None or len(node) or not re.fullmatch("[0-9]+", node.text or "")
                    or len(root.findall(f".//{tag}")) != 1):
                raise
        field = fields[0]
        before, after = field.text or "", field[0].tail or ""
        if not before.strip() or bool(after.strip()) != bool(literal):
            raise
        field.remove(field[0])
        field.text = before + literal + after
        logger.info("Read ordinance ID=%s MST=%s with XML defect in %s at %s, preserving original bytes",
                    root.findtext(".//자치법규ID"), root.findtext(".//자치법규일련번호"), path, error.position)
        return root
