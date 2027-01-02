"""Fetch and cache administrative rule detail XML responses."""

import argparse
import logging
from concurrent.futures import as_completed
from functools import wraps
from pathlib import Path
from time import sleep
from urllib.parse import quote

from core.counter import Counter
from core.github_actions import report_unresolved_history
from core.quota_budget import DailyQuotaExhausted, ensure_headroom, run_cache_step

from . import cache, checkpoint
from .api_client import (
    NoResultError,
    SourceChanged,
    UpstreamXMLFailure,
    _cached_detail_root,
    _live_detail,
    detail_workers,
    get_admrule_detail,
    request_guard,
    search_admrules,
)
from .config import ADMRULE_TYPES, CONCURRENT_WORKERS, VALID_ADMRULE_TYPES
from .git_engine import committed_serials
from .snapshot import current_rechecks

logger = logging.getLogger(__name__)


class _ListChanged(SourceChanged):
    """The source returned inconsistent pages during a single list read."""


def retry_source_change(operation):
    """Discard inconsistent reads and let a changing list settle before restarting."""
    @wraps(operation)
    def run(*args, **kwargs):
        list_delays = iter((30, 90, 180))
        detail_delays = iter((0,))
        missing_delays = iter((30, 90))
        while True:
            try:
                return operation(*args, **kwargs)
            except SourceChanged as exc:
                if isinstance(exc, NoResultError):
                    # A new list can move a failed revision between current and
                    # history. A cache hit must not clear a failed live probe.
                    previous = kwargs.get("_recheck", set())
                    kwargs["_recheck"] = previous | exc.serials
                    delay = next(missing_delays, None)
                    if delay is not None and exc.serials & previous:
                        # The same detail can lag behind the lists for tens of minutes.
                        delay = 30 * 60
                else:
                    delay = next(list_delays if isinstance(exc, _ListChanged) else detail_delays, None)
                if delay is None:
                    raise
                logger.warning("Source changed during collection (%s). Restarting from page one in %ss.", exc, delay)
                if delay:
                    sleep(delay)
    return run


def _exit_if_errors(errors: int) -> None:
    if errors:
        raise SystemExit(f"admrule detail fetch failed: errors={errors}")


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


def fetch_all_current(
    knd_values: list[str] | None = None,
    org: str = "",
    max_entries: int | None = None,
    date_range: str = "",
    history: bool = True,
) -> list[dict]:
    """Fetch administrative-rule history list pages for the selected kinds."""
    entries: list[dict] = []
    seen: set[str] = set()
    for knd in knd_values or [""]:
        page = 1
        expected_total = None
        kind_seen: set[str] = set()
        while True:
            result = search_admrules(
                page=page,
                display=100,
                knd=knd,
                org=org,
                date_range=date_range,
                history=history,
            )
            total = result["totalCnt"]
            if expected_total is None:
                expected_total = total
                if total > 100 and max_entries is None and (guard := request_guard.get()):
                    guard(expected_requests=(total - 1) // 100, corpus="admrules")
            page_entries = result["admrules"]
            expected_size = min(100, max(0, total - (page - 1) * 100))
            if total != expected_total or len(page_entries) != expected_size:
                raise _ListChanged(f"Incomplete admrule list: knd={knd} page={page} total={total} "
                                   f"expected_total={expected_total} rows={len(page_entries)} expected_rows={expected_size}")
            for entry in page_entries:
                serial = entry.get("행정규칙일련번호", "")
                if not serial or serial in kind_seen:
                    raise _ListChanged(f"Missing or repeated admrule serial: knd={knd} page={page}")
                kind_seen.add(serial)
                if serial not in seen and _within_date_range(entry, "발령일자", date_range):
                    seen.add(serial)
                    entries.append(entry)
            unknown = {entry.get("행정규칙종류", "") for entry in page_entries} - VALID_ADMRULE_TYPES
            if unknown:
                logger.warning("Unrecognized administrative rule types: %s", sorted(unknown))
            logger.info("admrul knd=%s page=%s: %s/%s", knd, page, min(page * 100, total), total)

            if max_entries is not None and len(entries) >= max_entries:
                return entries[:max_entries]
            if page * 100 >= total:
                break
            page += 1
    return entries


def _fetch_detail_task(serial_no: str, counter: Counter, refresh_current: bool = False, *,
                       force_refresh: bool = False, listing: dict | None = None) -> str | None:
    cached = cache.get_detail(serial_no)
    refresh = force_refresh and cached is not None
    if cached is not None and not refresh:
        if refresh_current or listing and listing.get("행정규칙ID"):
            root = _cached_detail_root(serial_no, cached, listing)
            refresh = root is None or (refresh_current and root.findtext(".//현행여부", "").strip().upper() == "N")
        if not refresh:
            counter.inc("cached")
            return
    try:
        raw = get_admrule_detail(serial_no, refresh=refresh, listing=listing)
        checkpoint.mark_detail_processed(serial_no)
        counter.inc("fetched")
        if b"\0" in raw:
            counter.inc("recovered")
    except DailyQuotaExhausted:
        raise
    except NoResultError:
        counter.inc("errors")
        return serial_no
    except SourceChanged:
        raise
    except UpstreamXMLFailure:
        if cached is None:
            raise
        logger.exception("Failed recheck of cached admrule %s", serial_no)
        counter.inc("errors")
    except Exception:
        logger.exception("Failed admrule detail ID=%s", serial_no)
        counter.inc("errors")


def fetch_details(entries: list[dict], workers: int = CONCURRENT_WORKERS, limit: int | None = None, *,
                  refresh_current: bool = False, unpublished: set[str] | None = None,
                  recheck: set[str] | None = None, source_errors: dict[str, str] | None = None) -> Counter:
    rows = {}
    for entry in entries:
        serial = str(entry.get("행정규칙일련번호", ""))
        if serial and (serial not in rows or entry.get("현행연혁구분") == "현행"):
            rows[serial] = entry
    serials = list(rows)[:limit]
    current_serials = {entry.get("행정규칙일련번호") for entry in entries if entry.get("현행연혁구분") == "현행"}
    # Future and backfilled issues may have corrected attachments before their
    # first publication. They are outside the current snapshot's live checks.
    forced = ((unpublished or set()) - current_serials) | (recheck or set())
    counter = Counter()
    missing = set()
    with detail_workers(workers) as pool:
        futures = [pool.submit(_fetch_detail_task, serial, counter, refresh_current and serial in current_serials,
                               force_refresh=serial in forced, listing=rows[serial]) for serial in serials]
        for future in as_completed(futures):
            try:
                if serial := future.result():
                    missing.add(serial)
            except UpstreamXMLFailure as exc:
                if source_errors is None:
                    logger.error("%s", exc)
                    counter.inc("errors")
                else:
                    source_errors[exc.serial] = exc.sha256
            except SourceChanged as exc:
                if refresh_current:
                    raise
                logger.error("%s", exc)
                counter.inc("errors")
    if missing and len(missing) == counter.snapshot_all()["errors"]:
        raise NoResultError(f"Missing live details for {len(missing)} listed revisions: {sorted(missing)[:10]}", missing)
    return counter


def _verify_source_errors(errors: dict[str, str], history: list[dict], current: list[dict],
                          unpublished: set[str]) -> list[dict]:
    """Verify uncached history against both inventories and independent live controls."""
    from .snapshot import load_current_snapshot

    previous = load_current_snapshot() or {}
    protected = set(previous.get("rules", {}).values()) | {row["행정규칙일련번호"] for row in current}
    rows = {row["행정규칙일련번호"]: row for row in history if row["행정규칙일련번호"] in errors}
    verified = []
    controls = {}
    for serial in sorted(errors):
        row = rows.get(serial, {})
        group = (row.get("소관부처명"), row.get("발령일자"))
        if (serial in protected or serial not in unpublished or row.get("현행연혁구분") != "연혁"
                or not row.get("행정규칙ID") or not all(group) or cache.get_detail(serial) is not None):
            raise RuntimeError(f"Cannot defer upstream XML failure for admrule {serial}")
        if group not in controls:
            control = next((r for r in history if (r.get("소관부처명"), r.get("발령일자")) == group
                            and r["행정규칙일련번호"] not in errors and r.get("행정규칙ID")), None)
            if not control:
                raise RuntimeError(f"No independent control for admrule {serial}")
            _live_detail(control["행정규칙일련번호"], expected_id=control["행정규칙ID"])
            controls[group] = control["행정규칙일련번호"]
        verified.append({"id": row["행정규칙ID"], "serial": serial, "reason": "upstream_xml_parse_error",
                         "sha256": errors[serial], "control_serial": controls[group]})
        logger.warning("Unresolved historical admrule %s: upstream XML parse error, control=%s, sha256=%s. "
                       "Will retry on next full fetch.", serial, controls[group], errors[serial])
    return verified


def recover_published_details(unlisted: set[str]) -> None:
    """Recover previously published XML no longer listed by the source."""
    for serial in sorted(unlisted - set(cache.list_cached_serials())):
        try:
            get_admrule_detail(serial, refresh=True)
        except NoResultError:
            logger.warning("Published admrule %s has no source detail; retain the previous Git history", serial)


def prune_stale_cache(serials: set[str]) -> list[str]:
    removed = cache.prune_details(serials)
    if removed:
        logger.info("archived withdrawn admrule detail cache files: count=%s", len(removed))
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch and cache admrule history detail XML")
    parser.add_argument("--knd", action="append", choices=sorted(ADMRULE_TYPES), help="Optional 행정규칙종류 code 1..8. Repeatable; omitted means all types.")
    parser.add_argument("--org", default="", help="Optional law.go.kr org code filter")
    parser.add_argument("--limit", type=int, help="Limit detail fetches for testing")
    parser.add_argument("--published-repo", type=Path, help="Compare selected documents with this published checkout")
    parser.add_argument("--workers", type=int, default=CONCURRENT_WORKERS)
    parser.add_argument("--skip-quota-check", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    refresh(**vars(args))


def guard_requests(operation):
    @wraps(operation)
    def run(**kwargs):
        token = request_guard.set(None if kwargs.get("skip_quota_check") else ensure_headroom)
        try:
            return operation(**kwargs)
        finally:
            request_guard.reset(token)
    return run


@guard_requests
@retry_source_change
def refresh(*, published_repo: Path | None = None, workers: int = CONCURRENT_WORKERS,
            knd: list[str] | None = None, org: str = "", limit: int | None = None,
            skip_quota_check: bool = False, verify_current: bool = False,
            _recheck: set[str] | None = None) -> set[str]:
    entries = fetch_all_current(knd_values=knd, org=org, max_entries=limit)
    full_run = limit is None and knd is None and not org
    current = fetch_all_current(history=False) if full_run else []
    if full_run and (not entries or not current):
        raise RuntimeError("Empty full administrative rule list; cache remains unchanged")
    listed = {row["행정규칙일련번호"] for row in entries + current}
    published = committed_serials(published_repo) if full_run and published_repo is not None else None
    unpublished = listed - published if published is not None else set()
    if not skip_quota_check:
        # Only a full verification schedules every current row. The daily path rechecks changes on demand.
        missing = listed - set(cache.list_cached_serials())
        required = missing | unpublished | (listed & (_recheck or set()))
        ensure_headroom(expected_requests=len(required) + (len(current) if verify_current else 0), corpus="admrules")
    source_errors = {}
    deferred = current_rechecks(current, published, _recheck)
    counter = fetch_details(entries + current, workers=workers, limit=limit, refresh_current=full_run,
                            unpublished=unpublished, recheck=(_recheck or set()) - deferred,
                            source_errors=source_errors if published is not None else None)
    cached, fetched, errors = counter.snapshot()
    unresolved = _verify_source_errors(source_errors, entries, current, unpublished) if source_errors and not errors else []
    logger.info("admrule fetch done: cached=%s fetched=%s recovered=%s unresolved_history=%s errors=%s",
                cached, fetched, counter.snapshot_all().get("recovered", 0), len(unresolved), errors)
    _exit_if_errors(errors)
    if full_run:
        from .snapshot import write_current_snapshot

        if published is not None:
            recover_published_details(published - listed)
        selection = write_current_snapshot(current, history_entries=entries, repo=published_repo, workers=workers,
                                           verify_current=verify_current, unresolved_history=unresolved,
                                           published_serials=published, recheck_serials=deferred)
        if unresolved:
            checkpoint.mark_details_unresolved(set(source_errors))
        active = listed | set(selection["rules"].values())
        if withdrawn := (_recheck or set()) - active:
            logger.warning("Missing details now absent from both admrule lists: %s. Preserving history.", sorted(withdrawn))
        prune_stale_cache(active)
    report_unresolved_history("Administrative rules", len(unresolved), details=[
        f"Rule `{quote(item['id'])}`, revision [{quote(item['serial'])}]"
        f"(https://www.law.go.kr/LSW/admRulInfoP.do?admRulSeq={quote(item['serial'])}) "
        f"returned the same upstream XML error page twice. Verified control `{quote(item['control_serial'])}`."
        for item in unresolved
    ])
    return listed


if __name__ == "__main__":
    run_cache_step(main)
