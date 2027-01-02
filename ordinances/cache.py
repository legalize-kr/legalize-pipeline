"""File-based cache for raw ordinance API responses.

Historical ordinance detail responses are keyed by ``자치법규일련번호``.
Older cache files may still be keyed by ``자치법규ID``; callers decide which
cache key to use.
"""

import hashlib
import json
import os
import shutil
import threading
from pathlib import Path
from xml.etree import ElementTree

from core.atomic_io import atomic_write_bytes, atomic_write_text
from core.source_xml import require_success

from .config import ORDINANCE_CACHE_DIR
from .converter import parse_ordinance_xml
from .detail_xml import parse_detail

CACHE_DIR = Path(os.environ["LEGALIZE_ORDINANCE_CACHE_DIR"]) if os.environ.get("LEGALIZE_ORDINANCE_CACHE_DIR") else ORDINANCE_CACHE_DIR
HISTORY_DIR = CACHE_DIR / "history"
HISTORY_LIST_PATH = CACHE_DIR / "ordinance_history_entries.json"
_NO_RESULT_SERIALS_FILENAME = "_no_result_serials.txt"
_no_result_lock = threading.Lock()
DETAIL_ROOTS = {"LawService", "OrdinanceService", "자치법규"}


def detail_path(cache_key: str, *, historical: bool = False) -> Path:
    if cache_key.startswith("history/"):
        return HISTORY_DIR / f"{cache_key.removeprefix('history/')}.xml"
    parent = HISTORY_DIR if historical else CACHE_DIR
    return parent / f"{cache_key}.xml"


def _detail_revision(raw: bytes) -> tuple[str, str, str, str, bool]:
    try:
        root = parse_detail(raw)
        require_success(root, "ordinance cache")
    except (ElementTree.ParseError, LookupError, ValueError, RuntimeError):
        return "", "", "", "", False
    if root.tag not in DETAIL_ROOTS:
        return "", "", "", "", False
    kind = root.findtext(".//제개정정보") or root.findtext(".//제개정구분명") or root.findtext(".//제개정구분")
    return (
        (root.findtext(".//자치법규ID") or "").strip(),
        (root.findtext(".//자치법규일련번호") or "").strip(),
        (root.findtext(".//공포일자") or "").strip(),
        (kind or "").strip(),
        any((node.text or "").strip() for node in root.iter() if node.tag in {"조문내용", "조내용", "부칙내용"}),
    )


def matches_detail(
    raw: bytes, ordinance_id: str, mst: str, entry: dict | None = None, *, require_text: bool = False,
) -> bool:
    """A source correction can keep the same serial, even for a repeal."""
    identity, serial, day, kind, has_text = _detail_revision(raw)
    if identity != ordinance_id or (mst and serial != mst) or (require_text and not has_text):
        return False
    return not entry or (
        (not entry.get("공포일자") or day == entry["공포일자"])
        and (not entry.get("제개정구분명") or kind == entry["제개정구분명"])
    )


def recovery_evidence(raw: bytes) -> tuple[str, int, int]:
    """Fingerprint the exact XML reviewed and count nonempty articles and addenda."""
    detail = parse_ordinance_xml(raw)
    articles = sum(
        1 for article in detail["articles"]
        if article["조문여부"] != "전문" and article["조문내용"].strip()
    )
    return hashlib.sha256(raw).hexdigest(), articles, len(detail["addenda"])


def get_detail(cache_key: str, *, historical: bool = False) -> bytes | None:
    key = str(cache_key)
    path = detail_path(key, historical=historical)
    if path.exists():
        return path.read_bytes()
    if historical:
        legacy_path = detail_path(key)
        if legacy_path.exists():
            raw = legacy_path.read_bytes()
            if _detail_revision(raw)[1] == key:
                return raw
    return None


def put_detail(cache_key: str, content: bytes, *, historical: bool = False) -> None:
    path = detail_path(str(cache_key), historical=historical)
    path.parent.mkdir(parents=True, exist_ok=True)
    if historical and path.is_file():
        old = path.read_bytes()
        if old == content:
            return
        old_id, old_serial, _, _, old_text = _detail_revision(old)
        new_id, serial, _, kind, text = _detail_revision(content)
        # The provider can correct articles without changing any issuance field.
        if (serial == old_serial == str(cache_key) and serial.isdecimal()
                and old_id.isdecimal() and new_id.isdecimal()):
            # A legacy ID file can be a hard link to the old serial file.
            legacy = detail_path(old_id)
            previous = legacy.read_bytes() if legacy.is_file() else None
            if previous and previous != old and not matches_detail(previous, old_id, serial):
                previous = None
            if old_id == new_id and not text and "폐지" not in kind:
                if old_text or (previous and matches_detail(previous, old_id, serial, require_text=True)):
                    raise ValueError(f"Refusing to discard existing ordinance text for MST={serial}")
            # Preserve both responses outside the two compiler input globs.
            archive = CACHE_DIR / "superseded" / serial
            archive.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(archive / f"{old_id}-{hashlib.sha256(old).hexdigest()}.xml", old)
            if previous:
                backup = archive / f"{old_id}-{hashlib.sha256(previous).hexdigest()}.xml"
                if new_id != old_id:
                    legacy.replace(backup)
                else:
                    if previous != old:
                        atomic_write_bytes(backup, previous)
                    atomic_write_bytes(legacy, content)
    atomic_write_bytes(path, content)


def list_cached_ids() -> list[str]:
    if not CACHE_DIR.exists():
        return []
    ids = [p.stem for p in CACHE_DIR.glob("*.xml")]
    ids.extend(f"history/{p.stem}" for p in HISTORY_DIR.glob("*.xml"))
    return sorted(ids)


def seed_history_from_current() -> dict[str, int]:
    """Preserve legacy ID-key files while seeding serial-key history files."""
    stats = {"seeded": 0, "cached": 0, "skipped": 0, "errors": 0}
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    for source in CACHE_DIR.glob("*.xml"):
        try:
            raw = source.read_bytes()
            serial = _detail_revision(raw)[1]
            if not serial:
                stats["skipped"] += 1
                continue
            target = detail_path(serial, historical=True)
            if target.exists():
                stats["cached"] += 1
                continue
            try:
                os.link(source, target)
            except OSError:
                shutil.copy2(source, target)
            stats["seeded"] += 1
        except OSError:
            stats["errors"] += 1
    return stats


def get_history_entries() -> list[dict]:
    if not HISTORY_LIST_PATH.exists():
        return []
    try:
        data = json.loads(HISTORY_LIST_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return data if isinstance(data, list) else []


def put_history_entries(entries: list[dict]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        HISTORY_LIST_PATH,
        json.dumps(entries, ensure_ascii=False, separators=(",", ":")),
    )


def load_unresolved() -> dict[str, dict]:
    path = CACHE_DIR / "unresolved_history.json"
    return json.loads(path.read_bytes()) if path.exists() else {}


def save_unresolved(records: dict[str, dict]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(CACHE_DIR / "unresolved_history.json", json.dumps(records, indent=2) + "\n")


def _no_result_serials_path() -> Path:
    return CACHE_DIR / _NO_RESULT_SERIALS_FILENAME


def load_no_result_serials() -> set[str]:
    """Load serials that previously returned 404 or explicit no-result XML."""
    path = _no_result_serials_path()
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def add_no_result_serial(serial: str) -> None:
    """Append a missing history serial to the negative cache."""
    path = _no_result_serials_path()
    with _no_result_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(f"{serial}\n")


def clear_no_result_serials(restored: set[str]) -> None:
    """Retire only confirmed recoveries, preserving other workers' new entries."""
    with _no_result_lock:
        remaining = load_no_result_serials() - restored
        atomic_write_text(_no_result_serials_path(), "".join(f"{s}\n" for s in sorted(remaining)))
