"""Fetch and cache all raw precedent detail API responses.

Pages through the precedent search API to collect all 판례일련번호 values,
then fetches and caches the detail XML for each one concurrently.

Usage (from legalize-pipeline root):
    python -m precedents.fetch_cache                  # Fetch list + all details
    python -m precedents.fetch_cache --skip-list      # Load IDs from precedent_ids.json, skip pagination
    python -m precedents.fetch_cache --limit 10       # Limit for testing
    python -m precedents.fetch_cache --workers 3      # Override concurrent workers (default: 5)
"""

from __future__ import annotations

import argparse
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

from core.atomic_io import atomic_write_text
from core.counter import Counter
from core.inventory import InventoryChanged, check_page, retry_inventory
from core.quota_budget import DailyQuotaExhausted, ensure_headroom, run_cache_step

from . import cache
from .api_client import NoResultError, get_precedent_detail, search_precedents, valid_cached_detail
from .config import CONCURRENT_WORKERS, PREC_CACHE_DIR

logger = logging.getLogger(__name__)

_IDS_PATH = PREC_CACHE_DIR / "precedent_ids.json"
_KST = timezone(timedelta(hours=9))


def _exit_if_errors(errors: int) -> None:
    if errors:
        raise SystemExit(f"precedent detail fetch failed: errors={errors}")


@retry_inventory
def fetch_all_ids(*, display: int = 100) -> list[str]:
    """Page through search API to collect all 판례일련번호 values."""
    all_ids: list[str] = []
    seen: set[str] = set()
    page = 1
    total = None
    ensure_headroom(expected_requests=1, corpus="precedents")

    while True:
        result = search_precedents(query="", page=page, display=display, sort="dasc")
        if total is None:
            total = result["totalCnt"]
            ensure_headroom(expected_requests=max(0, (total - 1) // display), corpus="precedents")
        if not total:
            raise InventoryChanged("Incomplete precedent inventory")
        check_page(result, "precedents", page, display, total)

        for prec in result["precedents"]:
            prec_id = prec.get("판례일련번호", "")
            if not prec_id.isdecimal() or prec_id in seen:
                raise InventoryChanged(f"Invalid or duplicate precedent ID on page {page}")
            seen.add(prec_id)
            all_ids.append(prec_id)

        logger.info(f"Search page {page}: {len(all_ids)}/{total}")

        if len(all_ids) == total:
            break
        page += 1

    # Save for future --skip-list runs
    PREC_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    data = {
        "collected_at": datetime.now(_KST).isoformat(),
        "total": len(all_ids),
        "ids": all_ids,
    }
    atomic_write_text(_IDS_PATH, json.dumps(data, ensure_ascii=False))
    logger.info(f"Saved {len(all_ids)} IDs to {_IDS_PATH}")

    return all_ids


def _fetch_detail_task(
    prec_id: str,
    counter: Counter,
    no_result_ids: set[str] | None = None,
    *,
    refresh: bool = False,
    recheck_no_result: bool = False,
    restored_ids: set[str] | None = None,
    state_lock: threading.Lock | None = None,
) -> None:
    """Fetch a single precedent detail, optionally refreshing cached or no-result IDs."""
    if state_lock is not None:
        with state_lock:
            is_no_result = no_result_ids is not None and prec_id in no_result_ids
    else:
        is_no_result = no_result_ids is not None and prec_id in no_result_ids

    if is_no_result and not recheck_no_result:
        counter.inc("no_result")
        return
    if not refresh and not is_no_result:
        cached = cache.get_detail(prec_id)
        if cached is not None:
            try:
                if valid_cached_detail(prec_id, cached):
                    counter.inc("cached")
                    return
            except NoResultError:
                pass
            refresh = True
    try:
        counter.inc("api_requests")
        if refresh or is_no_result:
            get_precedent_detail(prec_id, refresh=True)
        else:
            get_precedent_detail(prec_id)
        counter.inc("fetched")
        if is_no_result:
            if restored_ids is not None:
                if state_lock is not None:
                    with state_lock:
                        restored_ids.add(prec_id)
                else:
                    restored_ids.add(prec_id)
            counter.inc("restored")
    except NoResultError:
        if not is_no_result:
            cache.add_no_result_id(prec_id)
            if no_result_ids is not None:
                if state_lock is not None:
                    with state_lock:
                        no_result_ids.add(prec_id)
                else:
                    no_result_ids.add(prec_id)
        counter.inc("no_result")
    except DailyQuotaExhausted:
        raise
    except Exception as e:
        logger.error(f"Failed prec_id {prec_id}: {e}")
        counter.inc("errors")


def main():
    parser = argparse.ArgumentParser(
        description="Fetch and cache precedent detail responses"
    )
    parser.add_argument("--limit", type=int, help="Limit number of precedents to fetch")
    parser.add_argument(
        "--skip-list",
        action="store_true",
        help="Skip list pagination; load IDs from precedent_ids.json (for resuming)",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Re-fetch cached detail XMLs from the API (archives superseded XMLs)",
    )
    parser.add_argument(
        "--recheck-no-result",
        action="store_true",
        help="Re-check IDs recorded in _no_result_ids.txt and clear recovered entries",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=CONCURRENT_WORKERS,
        help=f"Number of concurrent workers (default: {CONCURRENT_WORKERS})",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.skip_list:
        if not _IDS_PATH.exists():
            logger.error(f"precedent_ids.json not found at {_IDS_PATH}. Run without --skip-list first.")
            raise SystemExit(1)
        data = json.loads(_IDS_PATH.read_text(encoding="utf-8"))
        all_ids = data["ids"]
        collected_at = data.get("collected_at", "unknown")
        logger.info(f"Loaded {len(all_ids)} IDs from {_IDS_PATH} (collected: {collected_at})")
    else:
        logger.info("Fetching precedent ID list...")
        all_ids = fetch_all_ids(display=500)
        logger.info(f"Total precedents found: {len(all_ids)}")

    if args.limit:
        all_ids = all_ids[:args.limit]

    workers = args.workers
    no_result_ids = cache.load_no_result_ids()
    cached_ids = set() if args.refresh else set(cache.list_cached_ids())
    expected_requests = sum(
        1
        for prec_id in all_ids
        if (prec_id in no_result_ids and args.recheck_no_result)
        or (
            prec_id not in no_result_ids
            and (args.refresh or prec_id not in cached_ids)
        )
    )
    if expected_requests:
        ensure_headroom(expected_requests=expected_requests, corpus="precedents")

    logger.info(
        f"Fetching detail for {len(all_ids)} precedents "
        f"(workers={workers}, known_no_result={len(no_result_ids)}, "
        f"refresh={args.refresh}, recheck_no_result={args.recheck_no_result}, "
        f"expected_requests={expected_requests})..."
    )

    counter = Counter()
    restored_ids: set[str] = set()
    state_lock = threading.Lock()
    done = 0
    total = len(all_ids)

    def _snapshot_line(prefix: str) -> str:
        snap = counter.snapshot_all()
        return (
            f"{prefix}: {done}/{total} "
            f"(cached={snap.get('cached', 0)}, fetched={snap.get('fetched', 0)}, "
            f"restored={snap.get('restored', 0)}, no_result={snap.get('no_result', 0)}, "
            f"errors={snap.get('errors', 0)})"
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                _fetch_detail_task,
                prec_id,
                counter,
                no_result_ids,
                refresh=args.refresh,
                recheck_no_result=args.recheck_no_result,
                restored_ids=restored_ids,
                state_lock=state_lock,
            ): prec_id
            for prec_id in all_ids
        }
        for future in as_completed(futures):
            future.result()
            done += 1
            if done % 500 == 0:
                logger.info(_snapshot_line("Progress"))

    if restored_ids:
        cache.clear_no_result_ids(restored_ids)
        logger.info(f"Cleared {len(restored_ids)} restored precedent IDs from negative cache")

    logger.info(_snapshot_line("Done"))
    _exit_if_errors(counter.snapshot()[2])


if __name__ == "__main__":
    run_cache_step(main)
