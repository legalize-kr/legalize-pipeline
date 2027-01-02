"""Fetch and cache ordinance detail XML responses."""

import argparse
import logging
import math
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

import requests

from core.counter import Counter
from core.github_actions import report_revision_coverage, report_unresolved_history
from core.inventory import InventoryChanged, check_page, retry_inventory, scheduled_rechecks
from core.quota_budget import DailyQuotaExhausted, ensure_headroom, record_requests, run_cache_step

from . import (
    cache,
    checkpoint,
    deferred_revisions,
    detail_failure_allowlist,
    source_errors,
)
from .api_client import (
    MissingArchive,
    NoResultError,
    PendingXML,
    UpstreamXMLFailure,
    get_ordinance_detail,
    search_ordinances,
)
from .config import API_TYPES, CONCURRENT_WORKERS, ORDINANCE_REPO
from .failures import append_failure

logger = logging.getLogger(__name__)


class _QuotaBatch:
    """Persist actual detail request attempts in bounded, interruption-safe batches."""

    def __init__(self, flush_every: int = 100, *, check_quota: bool = True):
        self._check_quota = check_quota
        self._flush_every = flush_every
        self._pending = 0
        self._lock = threading.Lock()

    def record_attempt(self) -> None:
        with self._lock:
            if self._check_quota:
                ensure_headroom(expected_requests=self._pending + 1, corpus="ordinances")
            self._pending += 1
            if self._pending >= self._flush_every:
                record_requests(self._pending, corpus="ordinances")
                self._pending = 0

    def flush(self) -> None:
        with self._lock:
            if self._pending:
                record_requests(self._pending, corpus="ordinances")
                self._pending = 0


def _exit_if_errors(errors: int) -> None:
    if errors:
        raise SystemExit(f"ordinance detail fetch failed: errors={errors}")


def _compact_date(value: str) -> str:
    return "".join(ch for ch in str(value) if ch.isdigit())


def _within_date_range(entry: dict, field: str, date_range: str) -> bool:
    if not date_range:
        return True
    try:
        start, end = date_range.split("~", 1)
    except ValueError:
        return True
    value = _compact_date(entry.get(field, ""))
    return bool(value) and start <= value <= end


def record_issuance(listed: dict, row: dict) -> None:
    """The same revision may occur more than once, even within one search page."""
    serial = row["자치법규일련번호"]
    previous = listed.setdefault(serial, row)
    if previous != row:
        fields = (previous.keys() | row.keys()) - {"참조데이터구분"}
        if any(previous.get(key) != row.get(key) for key in fields):
            raise InventoryChanged(f"Conflicting ordinance inventory rows for MST={serial}")


@retry_inventory
def fetch_all_current(
    ordinance_types: list[str] | None = None,
    *,
    org: str = "",
    sborg: str = "",
    display: int = 100,
    max_entries: int | None = None,
    date_range: str = "",
    history: bool = False,
    list_workers: int = 1,
    check_quota: bool = False,
    require_complete: bool = False,
) -> list[dict]:
    """Fetch ordinance list pages and filter selected types client-side.

    The law.go.kr ordinance ``knd`` parameter has shown inconsistent behavior
    during probes. Fetching unfiltered pages once and classifying by
    ``자치법규종류`` avoids duplicate detail fetches and matches the plan's
    fallback policy.
    """
    entries: list[dict] = []
    listed = {}
    wanted = set(ordinance_types or API_TYPES)

    def fetch_page(page: int) -> dict:
        return search_ordinances(
            page=page,
            display=display,
            org=org,
            sborg=sborg,
            date_range=date_range,
            nw="2" if history else "1",
            check_quota=check_quota,
        )

    def append_page(result: dict, page: int) -> None:
        if require_complete:
            if not total:
                raise InventoryChanged("Incomplete ordinance inventory")
            check_page(result, "ordinances", page, display, total)
        for entry in result["ordinances"]:
            if require_complete and (
                not entry.get("자치법규ID", "").isdecimal()
                or not entry.get("자치법규일련번호", "").isdecimal()
                or not entry.get("공포일자")
                or "제개정구분명" not in entry
                or entry.get("자치법규종류") not in API_TYPES
            ):
                raise InventoryChanged(f"Invalid ordinance inventory row on page {page}")
            if require_complete:
                record_issuance(listed, entry)
            if entry.get("자치법규종류", "") in wanted and _within_date_range(entry, "공포일자", date_range):
                entries.append(entry)
        logger.info(
            "ordin types=%s org=%s sborg=%s page=%s: %s/%s",
            ",".join(sorted(wanted)),
            org or "*",
            sborg or "*",
            page,
            min(page * display, total),
            total,
        )

    first = fetch_page(1)
    total = first["totalCnt"]
    append_page(first, 1)
    if max_entries is not None and len(entries) >= max_entries:
        return entries[:max_entries]

    total_pages = math.ceil(total / display)
    if total_pages <= 1:
        return entries

    if check_quota:
        ensure_headroom(expected_requests=total_pages - 1, corpus="ordinances")

    if list_workers > 1 and max_entries is None:
        pages = range(2, total_pages + 1)
        with ThreadPoolExecutor(max_workers=list_workers) as pool:
            for page, result in zip(pages, pool.map(fetch_page, pages), strict=True):
                append_page(result, page)
        return entries

    for page in range(2, total_pages + 1):
        result = fetch_page(page)
        append_page(result, page)
        if max_entries is not None and len(entries) >= max_entries:
            return entries[:max_entries]
    return entries


def fetch_history_for_entries(
    entries: list[dict],
    ordinance_types: list[str] | None = None,
    *,
    display: int = 100,
) -> list[dict]:
    """Fetch full ``nw=2`` history for the identities represented by entries."""
    wanted = set(ordinance_types or API_TYPES)
    history_entries: list[dict] = []
    seen_queries: set[tuple[str, str]] = set()
    seen_serials: set[str] = set()
    for entry in entries:
        ordinance_id = str(entry.get("자치법규ID", ""))
        query = str(entry.get("자치법규명", ""))
        if not ordinance_id or not query:
            continue
        query_key = (ordinance_id, query)
        if query_key in seen_queries:
            continue
        seen_queries.add(query_key)

        # lawSearch.do returns smart quotes as undefined HTML entities in its
        # XML response and does not match the quoted title. The ordinance ID
        # filter below still limits results to the requested identity.
        search_query = query.translate(str.maketrans("", "", "‘’“”"))

        page = 1
        while True:
            result = search_ordinances(query=search_query, page=page, display=display, nw="2")
            for candidate in result["ordinances"]:
                serial = str(candidate.get("자치법규일련번호", ""))
                if (
                    candidate.get("자치법규ID") == ordinance_id
                    and candidate.get("자치법규종류", "") in wanted
                    and serial
                    and serial not in seen_serials
                ):
                    seen_serials.add(serial)
                    history_entries.append(candidate)
            total = result["totalCnt"]
            logger.info("ordin history ID=%s page=%s: %s/%s", ordinance_id, page, min(page * display, total), total)
            if page * display >= total:
                break
            page += 1
    return history_entries


def _needs_text_retry(entry: dict, raw: bytes) -> bool:
    kind = entry.get("제개정구분명")
    return bool(kind and "폐지" not in kind and not cache.matches_detail(
        raw, entry["자치법규ID"], entry.get("자치법규일련번호", ""), entry, require_text=True,
    ))


def _fetch_detail_task(
    entry: dict,
    counter: Counter,
    quota: _QuotaBatch,
    refresh_cached: bool = False,
    retry_entry: dict | None = None,
    known_missing: bool = False,
) -> bool | None:
    """Return True for a usable detail, False for a failure, None for a known gap."""
    ordinance_id = str(entry["자치법규ID"])
    ordinance_mst = str(entry.get("자치법규일련번호", ""))
    cache_key = str(ordinance_mst or ordinance_id)
    refresh = ordinance_mst in deferred_revisions.load_entries()
    cached = cache.get_detail(cache_key, historical=bool(ordinance_mst))
    retry_text = False
    if not refresh and cached is not None:
        if not refresh_cached and cache.matches_detail(cached, ordinance_id, ordinance_mst, entry):
            retry_text = _needs_text_retry(entry, cached)
            if not retry_text:
                counter.inc("cached")
                return True
        refresh = True
    try:
        raw = get_ordinance_detail(
            ordinance_id,
            mst=ordinance_mst,
            **({"refresh": True} if refresh else {}),
            **({"retry_entry": retry_entry} if retry_entry else {}),
            **({"publication_entry": entry} if "제개정구분명" in entry else {}),
            on_request_attempt=quota.record_attempt,
        )
        if retry_text and not _needs_text_retry(entry, raw):
            logger.warning(
                "Recovered ordinance text for MST=%s xml_sha256=%s articles=%d addenda=%d. "
                "Check published history before rebuilding.",
                ordinance_mst, *cache.recovery_evidence(raw),
            )
            counter.inc("recovered_text")
        checkpoint.mark_detail_processed(cache_key)
        counter.inc("fetched")
        return True
    except NoResultError:
        if ordinance_mst and not refresh and not retry_entry:
            if not known_missing:
                cache.add_no_result_serial(ordinance_mst)
            counter.inc("no_result")
            return
        logger.exception("No ordinance detail ID=%s", ordinance_id)
        append_failure({"자치법규ID": ordinance_id, "자치법규일련번호": ordinance_mst, "reason": "detail_fetch_failed"})
        counter.inc("errors")
        return False
    except DailyQuotaExhausted:
        raise
    except Exception as exc:
        if isinstance(exc, (UpstreamXMLFailure, MissingArchive, PendingXML)) and not refresh:
            raise
        if (
            isinstance(exc, requests.HTTPError)
            and ordinance_mst
            and not refresh_cached
            and not refresh
            and not retry_entry
            and exc.response is not None
            and exc.response.status_code == 404
        ):
            if not known_missing:
                cache.add_no_result_serial(ordinance_mst)
            counter.inc("no_result")
            return
        known = None if refresh_cached or refresh or retry_entry else detail_failure_allowlist.accepted_entry(ordinance_mst, exc)
        if known is not None:
            logger.warning(
                "Known upstream ordinance detail failure MST=%s: %s [%s]",
                ordinance_mst,
                exc,
                known["reason"],
            )
            counter.inc("known_failures")
            return
        logger.exception("Failed ordinance detail ID=%s MST=%s", ordinance_id, ordinance_mst)
        append_failure({"자치법규ID": ordinance_id, "자치법규일련번호": ordinance_mst, "reason": "detail_fetch_failed"})
        counter.inc("errors")
        return False


def fetch_details(
    entries: list[dict],
    workers: int = CONCURRENT_WORKERS,
    limit: int | None = None,
    *,
    refresh_cached: bool = False,
    source_failures: dict[str, tuple[str, str | None]] | None = None,
    pending_xml: dict[str, tuple[str, str | None]] | None = None,
    failed_entries: list[dict] | None = None,
    recovery: bool = False,
    check_quota: bool = True,
) -> Counter:
    ids = []
    seen = set()
    unresolved = cache.load_unresolved()
    for entry in entries:
        ordinance_id = str(entry.get("자치법규ID", ""))
        ordinance_mst = str(entry.get("자치법규일련번호", ""))
        cache_key = ordinance_mst or ordinance_id
        if ordinance_mst in unresolved and ordinance_id != unresolved[ordinance_mst]["id"]:
            raise RuntimeError(f"Unresolved ordinance changed identity for MST={ordinance_mst}")
        if ordinance_id and cache_key and cache_key not in seen:
            seen.add(cache_key)
            ids.append(entry)
    if limit is not None:
        ids = ids[:limit]

    counter = Counter()
    quota = _QuotaBatch(check_quota=check_quota)
    known_missing = cache.load_no_result_serials()
    restored = set()
    recovered_xml = set()
    completed = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    source = iter(ids)
    pending = {}

    def submit_next() -> bool:
        try:
            entry = next(source)
        except StopIteration:
            return False
        serial = entry.get("자치법규일련번호")
        retry_entry = entry if recovery or serial in unresolved else None
        future = pool.submit(_fetch_detail_task, entry, counter, quota, refresh_cached,
                             retry_entry, serial in known_missing)
        pending[future] = entry
        return True

    for _ in range(min(workers, len(ids))):
        submit_next()
    try:
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                entry = pending.pop(future)
                try:
                    success = future.result()
                    serial = entry.get("자치법규일련번호")
                    if success and serial in known_missing:
                        restored.add(serial)
                    if success and serial in unresolved and unresolved[serial]["reason"] == "upstream_xml_eof":
                        recovered_xml.add(serial)
                    elif success is False and failed_entries is not None:
                        failed_entries.append(entry)
                except (UpstreamXMLFailure, MissingArchive, PendingXML) as exc:
                    if isinstance(exc, PendingXML) and pending_xml is not None:
                        pending_xml[exc.serial] = exc.digests
                    elif isinstance(exc, UpstreamXMLFailure) and source_failures is not None:
                        source_failures[exc.serial] = (exc.sha256, None)
                    elif isinstance(exc, MissingArchive) and source_failures is not None:
                        source_failures[exc.serial] = (exc.sha256, exc.successor_sha256)
                    else:
                        logger.error("%s", exc)
                        counter.inc("errors")
                completed += 1
                if completed % 500 == 0:
                    logger.info("ordinance detail progress: completed=%s/%s stats=%s", completed, len(ids), counter.snapshot_all())
                submit_next()
    except BaseException:
        for future in pending:
            future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown()
    finally:
        quota.flush()
    if restored:
        cache.clear_no_result_serials(restored)
        logger.info("Recovered %d previously unavailable ordinance details", len(restored))
    if recovered_xml:
        cache.save_unresolved({s: value for s, value in unresolved.items() if s not in recovered_xml})
    return counter


def missing_detail_entries(entries: list[dict], *, retry_no_results: bool = False,
                           rotate_no_results: bool = False) -> list[dict]:
    missing = []
    no_result_serials = cache.load_no_result_serials()
    due = scheduled_rechecks(e.get("자치법규일련번호", "") for e in entries) if rotate_no_results else set()
    retries = []
    unresolved = cache.load_unresolved()
    for entry in entries:
        ordinance_id = str(entry.get("자치법규ID", ""))
        ordinance_mst = str(entry.get("자치법규일련번호", ""))
        cache_key = ordinance_mst or ordinance_id
        if ordinance_mst and detail_failure_allowlist.is_listed(ordinance_mst):
            continue
        cached = cache.get_detail(cache_key, historical=bool(ordinance_mst))
        if not cached and ordinance_mst in no_result_serials and not retry_no_results and ordinance_mst not in unresolved:
            if ordinance_mst in due:
                retries.append(entry)
            continue
        if cache_key and (not cached or not cache.matches_detail(cached, ordinance_id, ordinance_mst, entry)):
            missing.append(entry)
        elif cached and ordinance_mst in due and _needs_text_retry(entry, cached):
            retries.append(entry)
    if retries:
        # select_batch separates pending XML retries. Keep the first new
        # detail ahead of scheduled rechecks even after that separation.
        position = next(
            (i for i, row in enumerate(missing, 1) if row.get("자치법규일련번호") not in unresolved),
            len(missing),
        )
        missing[position:position] = retries
    return missing


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch and cache ordinance detail XML")
    parser.add_argument("--type", dest="types", action="append", choices=API_TYPES, help="자치법규종류. Repeatable.")
    parser.add_argument("--org", default="", help="Optional law.go.kr 광역 org code")
    parser.add_argument("--sborg", default="", help="Optional law.go.kr 기초 sborg code")
    parser.add_argument("--display", type=int, default=100)
    parser.add_argument("--limit", type=int, help="Limit detail fetches for testing/probe runs")
    parser.add_argument(
        "--max-new-details",
        type=int,
        help="Fetch at most this many currently missing details (safe resumable backfill batch)",
    )
    parser.add_argument("--workers", type=int, default=CONCURRENT_WORKERS)
    parser.add_argument("--history", action="store_true", help="Fetch nw=2 ordinance history list instead of current list")
    parser.add_argument("--published-repo", type=Path, default=ORDINANCE_REPO,
                        help="Full ordinance checkout for verifying historical source errors")
    parser.add_argument("--skip-list", action="store_true", help="Reuse the persisted full history list")
    parser.add_argument("--skip-quota-check", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    full = args.limit is None and not (args.skip_list or args.org or args.sborg or args.types)
    full_history = args.history and full
    if not args.skip_quota_check:
        ensure_headroom(expected_requests=0 if args.history and args.skip_list else 1, corpus="ordinances")
    if args.history and args.skip_list:
        entries = cache.get_history_entries()
        if not entries:
            raise SystemExit("persisted ordinance history list is missing or empty")
        logger.info("reusing persisted ordinance history list: entries=%s", len(entries))
    else:
        entries = fetch_all_current(
            args.types,
            org=args.org,
            sborg=args.sborg,
            display=args.display,
            max_entries=args.limit,
            history=args.history,
            list_workers=args.workers,
            check_quota=not args.skip_quota_check,
            **({"require_complete": True} if args.limit is None and not (args.types or args.org or args.sborg) else {}),
        )
        if full_history:
            cache.put_history_entries(entries)
            logger.info("persisted ordinance history list: entries=%s", len(entries))
    if args.history:
        seed_stats = cache.seed_history_from_current()
        logger.info("ordinance history seed done: %s", seed_stats)
        if seed_stats["errors"]:
            raise SystemExit(f"ordinance history seed failed: errors={seed_stats['errors']}")
    fetch_entries = missing_detail_entries(entries, retry_no_results=not args.history, rotate_no_results=full_history)
    missing_total = len(fetch_entries)
    unresolved = cache.load_unresolved() if full_history else {}
    previously_pending = set(unresolved)
    if previously_pending:
        source_errors.reconcile(unresolved, entries)
    if args.max_new_details is not None:
        fetch_entries = source_errors.select_batch(fetch_entries, unresolved, args.max_new_details)
    if not args.skip_quota_check:
        ensure_headroom(expected_requests=len(fetch_entries), corpus="ordinances")
    logger.info(
        "ordinance detail backfill: missing_total=%s selected=%s",
        missing_total,
        len(fetch_entries),
    )
    source_failures = {}
    pending_xml = {}
    options = {"workers": args.workers, "limit": args.limit, "check_quota": not args.skip_quota_check}
    if full:
        options["pending_xml"] = pending_xml
    if full_history:
        options["source_failures"] = source_failures
    recovery_entries = []
    counter = fetch_details(fetch_entries, failed_entries=recovery_entries, **options)
    cached, fetched, errors = counter.snapshot()
    known = counter.snapshot_all().get("known_failures", 0)
    no_result = counter.snapshot_all().get("no_result", 0)
    recovered_text = counter.snapshot_all().get("recovered_text", 0)
    if recovery_entries:
        # Retry exactly the failed rows, including scheduled rechecks. After a
        # conflicting response only a validated detail can resolve that failure.
        logger.warning("retrying ordinance detail recovery pass: unresolved=%s", len(recovery_entries))
        if not args.skip_quota_check:
            ensure_headroom(expected_requests=len(recovery_entries), corpus="ordinances")
        recovery = fetch_details(recovery_entries, workers=args.workers, recovery=True,
                                 limit=args.limit, check_quota=not args.skip_quota_check)
        recovery_stats = recovery.snapshot_all()
        logger.info("ordinance detail recovery done: %s", recovery_stats)
        cached += recovery_stats["cached"]
        fetched += recovery_stats["fetched"]
        errors -= recovery_stats["cached"] + recovery_stats["fetched"]
        recovered_text += recovery_stats.get("recovered_text", 0)
    if not errors and pending_xml:
        quota = _QuotaBatch(check_quota=not args.skip_quota_check)
        try:
            source_errors.verify_pending(pending_xml, entries, args.published_repo, quota.record_attempt)
        finally:
            quota.flush()
        unresolved = cache.load_unresolved()
    if not errors and full_history and (source_failures or previously_pending):
        if source_failures:
            if not args.skip_quota_check:
                ensure_headroom(expected_requests=1, corpus="ordinances")
            current = fetch_all_current(display=args.display, list_workers=args.workers,
                                        check_quota=not args.skip_quota_check, require_complete=True)
            if not args.skip_quota_check:
                ensure_headroom(expected_requests=4 * len(source_failures), corpus="ordinances")
            quota = _QuotaBatch(check_quota=not args.skip_quota_check)
            try:
                verified = source_errors.verify(source_failures, entries, current, args.published_repo, quota.record_attempt)
            finally:
                quota.flush()
            unresolved.update(verified)
            checkpoint.clear_processed(set(verified))
        source_errors.reconcile(unresolved, entries)
        if args.max_new_details == 1:
            # A pending revision must yield the only slot after a retry.
            retried = previously_pending.intersection(r.get("자치법규일련번호") for r in fetch_entries)
            for serial, record in unresolved.items():
                if serial in retried:
                    record["fresh_next"] = True
                else:
                    record.pop("fresh_next", None)
        cache.save_unresolved(unresolved)
        # A corroborated archive gap must stay eligible on every full fetch.
        stale = cache.load_no_result_serials().intersection(unresolved)
        if stale:
            cache.clear_no_result_serials(stale)
    logger.info(
        "ordinance fetch done: cached=%s fetched=%s no_result=%s known_failures=%s unresolved_history=%s errors=%s",
        cached,
        fetched,
        no_result,
        known,
        len(unresolved),
        errors,
    )
    if recovered_text:
        report_revision_coverage("Ordinance cache", {"recovered_text": recovered_text})
    _exit_if_errors(errors)
    report_unresolved_history("Ordinances", len(unresolved))


if __name__ == "__main__":
    run_cache_step(main)
