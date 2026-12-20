"""Read administrative-rule details without rewriting source bytes."""

import re
from xml.etree import ElementTree

_NULL_TITLE = re.compile(r"<별표제목><!\[CDATA\[\x00+\]\]></별표제목>")
_MARKER = "__admrule_null_title__"


def parse_detail(raw: bytes | str) -> ElementTree.Element:
    """Only a complete NUL-only annex title CDATA can represent an empty title."""
    if not (b"\0" in raw if isinstance(raw, bytes) else "\0" in raw):
        return ElementTree.fromstring(raw)

    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    if _MARKER in text or "<!DOCTYPE" in text:
        raise ElementTree.ParseError("Ambiguous NUL in administrative rule XML")
    marked, count = _NULL_TITLE.subn(f"<별표제목>{_MARKER}</별표제목>", text)
    root = ElementTree.fromstring(marked)
    # An apparent match in a comment or at a different path must not be repaired.
    titles = [node for node in root.findall("./별표/별표단위/별표제목")
              if node.text == _MARKER and not len(node)]
    if not count or root.tag != "AdmRulService" or len(titles) != count:
        raise ElementTree.ParseError("Unexpected NUL outside an annex title")
    for node in titles:
        node.text = None
    return root
