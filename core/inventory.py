"""Track late filings and recheck previously unavailable details."""

import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .atomic_io import atomic_write_text


def scheduled_rechecks(serials: Iterable[str]) -> set[str]:
    """Spread retries over 31 days without a separate retry database."""
    bucket = datetime.now(ZoneInfo("Asia/Seoul")).toordinal() % 31
    return {s for s in serials if s.isdecimal() and int(s) % 31 == bucket}


def initial_history_only(path: Path, serials: set[str], *, dry_run: bool = False) -> set[str]:
    """Freeze the backlog once. A later discovery must survive unsuccessful runs."""
    if not path.exists():
        if not dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, json.dumps(sorted(serials)))
        return serials
    saved = json.loads(path.read_bytes())
    if not isinstance(saved, list) or not all(isinstance(s, str) and s for s in saved):
        raise ValueError(f"Invalid initial history inventory: {path}")
    return set(saved)
