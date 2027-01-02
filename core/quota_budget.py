"""Small pre-flight guard for shared law.go.kr API usage.

The upstream service does not publish a hard daily quota for every key. This
module therefore records local request counts as an operational guardrail, not
as an authoritative upstream quota.
"""

import json
import math
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock
from time import time
from zoneinfo import ZoneInfo

from .atomic_io import atomic_write_text
from .config import CACHE_ROOT


def _parse_budget(value: str | None) -> float:
    """Parse a daily budget, accepting ``inf``/``unlimited`` to disable the guard."""
    text = str(value if value is not None else "100000").strip().lower()
    if text in {"inf", "infinity", "unlimited"}:
        return math.inf
    return int(text)


DEFAULT_DAILY_BUDGET = _parse_budget(os.environ.get("LAW_API_DAILY_BUDGET"))
STATE_FILE = CACHE_ROOT / "law_api_quota_budget.json"
_request_lock = Lock()
_KST = ZoneInfo("Asia/Seoul")


class DailyQuotaExhausted(RuntimeError):
    """The batch fits a fresh day's budget but exceeds today's remaining allowance."""

    def __init__(self, message: str, day: str):
        super().__init__(message)
        self.reset = int((datetime.fromisoformat(day).replace(tzinfo=_KST) + timedelta(days=1)).timestamp())


def run_cache_step(fetch: Callable[[], None]) -> None:
    """Tell the refresh workflow when it can restart this command from page one."""
    try:
        fetch()
    except DailyQuotaExhausted as exc:
        output = os.environ.get("GITHUB_OUTPUT")
        if output and exc.reset - time() <= 8 * 3600:
            with Path(output).open("a", encoding="utf-8") as stream:
                print(f"quota_reset={exc.reset}", file=stream)
        raise


def today_key() -> str:
    return datetime.now(_KST).strftime("%Y-%m-%d")


def load(path: Path | None = None) -> dict:
    if path is None:
        path = STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise RuntimeError("Cannot read shared API quota ledger") from exc
    current = data.get(today_key(), {}) if isinstance(data, dict) else None
    if not isinstance(current, dict) or any(type(v) is not int or v < 0 for v in current.values()):
        raise RuntimeError("Invalid shared API quota ledger")
    return data


def record_requests(count: int, *, corpus: str, path: Path | None = None) -> None:
    if path is None:
        path = STATE_FILE
    data = load(path)
    day = today_key()
    data.setdefault(day, {})
    data[day][corpus] = int(data[day].get(corpus, 0)) + int(count)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def _used_on(day: str, path: Path | None) -> int:
    return sum(int(value) for value in load(path).get(day, {}).values())


def used_today(path: Path | None = None) -> int:
    return _used_on(today_key(), path)


def ensure_headroom(
    *,
    expected_requests: int,
    corpus: str,
    daily_budget: float = DEFAULT_DAILY_BUDGET,
    path: Path | None = None,
    min_headroom_ratio: float = 0.30,
) -> None:
    if math.isinf(daily_budget):
        return
    day = today_key()
    used = _used_on(day, path)
    projected = used + int(expected_requests)
    limit = int(daily_budget * (1 - min_headroom_ratio))
    if projected > limit:
        message = (
            f"{corpus} fetch would exceed quota guardrail: "
            f"used={used} expected={expected_requests} budget={daily_budget}"
        )
        if int(expected_requests) <= limit:
            raise DailyQuotaExhausted(message, day)
        raise RuntimeError(message)


def record_attempt(corpus: str, *, check_quota: bool = True) -> None:
    """Reserve the next HTTP attempt before dispatch, including retries in worker threads."""
    with _request_lock:
        if check_quota:
            ensure_headroom(expected_requests=1, corpus=corpus)
        record_requests(1, corpus=corpus)
