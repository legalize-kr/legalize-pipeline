"""File-based cache for raw law detail API responses and amendment history.

Caches detail (lawService.do) responses in .cache/detail/{MST}.xml and
amendment history (lsHistory) in .cache/history/{law_name}.json.
"""

import hashlib
import json
import logging
import os
from pathlib import Path
from xml.etree import ElementTree

from .config import CACHE_ROOT
from core.atomic_io import atomic_write_bytes, atomic_write_text

logger = logging.getLogger(__name__)

CACHE_DIR = Path(os.environ["LEGALIZE_CACHE_DIR"]) if os.environ.get("LEGALIZE_CACHE_DIR") else CACHE_ROOT

# OS filename limit is typically 255 bytes; leave margin for extension
_MAX_FILENAME_BYTES = 200


def _safe_filename(name: str, ext: str) -> str:
    """Return a safe filename, using hash suffix if name exceeds OS limit."""
    candidate = f"{name}{ext}"
    if len(candidate.encode("utf-8")) <= _MAX_FILENAME_BYTES:
        return candidate
    h = hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
    suffix = f"_{h}{ext}"
    prefix = name
    while len(f"{prefix}{suffix}".encode("utf-8")) > _MAX_FILENAME_BYTES:
        prefix = prefix[:-1]
    return f"{prefix}{suffix}"


def _detail_path(mst_id: str) -> Path:
    return CACHE_DIR / "detail" / f"{mst_id}.xml"


def get_detail(mst_id: str) -> bytes | None:
    path = _detail_path(str(mst_id))
    if path.exists():
        return path.read_bytes()
    return None


def put_detail(mst_id: str, content: bytes) -> None:
    path = _detail_path(str(mst_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, content)


def put_verified_detail(mst_id: str, law_id: str, content: bytes) -> None:
    """Keep the previous response outside the active detail inventory."""
    previous = get_detail(mst_id)
    if previous == content:
        return
    if previous:
        try:
            previous_id = ElementTree.fromstring(previous).findtext("기본정보/법령ID")
        except (ElementTree.ParseError, LookupError, ValueError):
            previous_id = None
        if previous_id and previous_id != law_id:
            raise RuntimeError(f"Law ID changed for MST={mst_id}: {previous_id} -> {law_id}")
        archive = CACHE_DIR / "superseded" / "laws" / mst_id / (hashlib.sha256(previous).hexdigest() + ".xml")
        archive.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(archive, previous)
    put_detail(mst_id, content)


def quarantine_error_page(mst: str, content: bytes) -> None:
    """Move verified error responses out of compiler inputs without discarding evidence."""
    path = _detail_path(mst)
    if path.read_bytes() != content:
        raise RuntimeError(f"Law cache changed during verification for MST={mst}")
    archive = CACHE_DIR / "superseded" / "laws" / mst / (hashlib.sha256(content).hexdigest() + ".xml")
    archive.parent.mkdir(parents=True, exist_ok=True)
    path.replace(archive)


def list_cached_msts() -> list[str]:
    """List all MST IDs that have cached detail XML."""
    detail_dir = CACHE_DIR / "detail"
    if not detail_dir.exists():
        return []
    return [p.stem for p in detail_dir.glob("*.xml")]


def _history_path(law_name: str) -> Path:
    return CACHE_DIR / "history" / _safe_filename(law_name, ".json")


def history_path_for(law_name: str) -> Path:
    """Return the cache path for a law's history JSON (public accessor)."""
    return _history_path(law_name)


def get_history(law_name: str) -> list[dict] | None:
    """Read cached amendment history for a law. Returns parsed list or None."""
    path = _history_path(law_name)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def put_history(law_name: str, entries: list[dict]) -> None:
    """Write amendment history for a law to cache."""
    path = _history_path(law_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(entries, ensure_ascii=False, indent=2))


def list_cached_history_names() -> list[str]:
    """List all law names that have cached history JSON."""
    history_dir = CACHE_DIR / "history"
    if not history_dir.exists():
        return []
    return [p.stem for p in history_dir.glob("*.json")]
