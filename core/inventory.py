"""Track late filings and recheck previously unavailable details."""

import json
import logging
import time
from collections.abc import Iterable
from datetime import datetime
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo

from .atomic_io import atomic_write_text


class InventoryChanged(RuntimeError):
    """The source did not supply a complete, consistent set of pages."""


def retry_inventory(read):
    """Restart only a side-effect-free inventory read, never imports or publication."""
    @wraps(read)
    def run(*args, **kwargs):
        for delay in (5, 20, None):
            try:
                return read(*args, **kwargs)
            except InventoryChanged as exc:
                if delay is None:
                    # A caller combining multiple inventories must not restart
                    # an already exhausted page retry budget.
                    raise RuntimeError(str(exc)) from exc
                logging.getLogger(__name__).warning("%s. Retrying from page one in %ss", exc, delay)
                time.sleep(delay)
    return run


def check_page(result: dict, field: str, page: int, display: int, total: int) -> None:
    rows = len(result[field])
    expected = min(display, total - (page - 1) * display)
    if (total < 0 or result["totalCnt"] != total or result.get("page", page) != page or rows != expected):
        raise InventoryChanged(f"Incomplete {field} inventory on page {page}: total={result['totalCnt']} "
                               f"expected_total={total} rows={rows} expected_rows={expected}")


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
