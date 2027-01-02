"""Incremental precedent update: fetch recent, convert, commit.

Searches for precedents with 선고일자 in the last N days, fetches
detail XML for any not already cached, probes a bounded 판례일련번호
window for late-published older judgments, converts to Markdown, and
commits each with 선고일자 as git date.

Usage:
    python -m precedents.update --check-full-list  # Include late listings
    python -m precedents.update --days 7         # Last 7 days
    python -m precedents.update --dry-run        # Report without writing
"""

import argparse
import logging
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.atomic_io import atomic_write_text
from core.github_actions import report_revision_coverage
from core.inventory import InventoryChanged, retry_inventory, scheduled_rechecks
from core.quota_budget import DailyQuotaExhausted, ensure_headroom

from . import cache
from .api_client import NoResultError, get_precedent_detail, search_precedents
from .config import CONCURRENT_WORKERS, PRECEDENT_KR_DIR
from .converter import (
    get_precedent_path,
    parse_precedent_xml,
    precedent_to_markdown,
    reset_path_registry,
)
from .fetch_cache import fetch_all_ids
from .git_engine import commit_precedent

logger = logging.getLogger(__name__)

_KST = timezone(timedelta(hours=9))
_SERIAL_RE = re.compile(r"^판례일련번호:\s*'?(?P<serial>\d+)'?\s*$")
DEFAULT_LOOKBACK_DAYS = 730
_FETCH_CHUNK_SIZE = 200


def _date_range(days: int) -> str:
    """Return prncYd parameter for the last N days (YYYYMMDD~YYYYMMDD)."""
    end = datetime.now(_KST)
    start = end - timedelta(days=days)
    return f"{start.strftime('%Y%m%d')}~{end.strftime('%Y%m%d')}"


def _precedent_sort_key(prec: dict) -> tuple[str, str]:
    return (prec.get("선고일자", "") or "99999999", str(prec.get("판례일련번호", "") or ""))


def _frontmatter_serial(path: Path) -> str | None:
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[:12]:
            match = _SERIAL_RE.match(line)
            if match:
                return match.group("serial")
    except OSError:
        return None
    return None


def _iter_repo_serials(output_dir: Path) -> list[int]:
    """Return current repository 판례일련번호 values without scanning .cache."""
    try:
        result = subprocess.run(
            ["git", "grep", "-h", "-n", "^판례일련번호:", "HEAD", "--", "*.md", ":(exclude)README.md"],
            cwd=output_dir,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        result = None

    serials: list[int] = []
    if result is not None and result.returncode in (0, 1):
        # Both writers put the serial first in YAML. Ignore examples and quotations.
        lines = [line[2:] for line in result.stdout.splitlines() if line.startswith("2:")]
    elif (output_dir / ".git").exists():
        raise RuntimeError("Could not read precedent serials from HEAD")
    else:
        lines = []
        for path in output_dir.rglob("*.md"):
            serial = _frontmatter_serial(path)
            if serial:
                lines.append(f"판례일련번호: '{serial}'")

    for line in lines:
        match = _SERIAL_RE.match(line)
        if match:
            serials.append(int(match.group("serial")))
    return serials


def _repo_paths_by_serial(output_dir: Path) -> dict[str, list[str]]:
    """Map each 판례일련번호 in HEAD to the Markdown files that publish it."""
    if not (output_dir / ".git").exists():
        return {}
    result = subprocess.run(
        ["git", "grep", "-z", "-n", "^판례일련번호:", "HEAD", "--", "*.md", ":(exclude)README.md"],
        cwd=output_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError("Could not read precedent paths from HEAD")

    paths: dict[str, list[str]] = {}
    for record in result.stdout.split("\n"):
        # With -z each match is "HEAD:<path>\0<line number>\0<line>".
        name, _, located = record.partition("\0")
        number, _, line = located.partition("\0")
        match = _SERIAL_RE.match(line) if number == "2" else None
        if match:
            paths.setdefault(match.group("serial"), []).append(name.removeprefix("HEAD:"))
    return paths


def _max_committed_precedent_id(output_dir: Path) -> int | None:
    serials = _iter_repo_serials(output_dir)
    return max(serials) if serials else None


def _collect_id_window_ids(
    output_dir: Path,
    *,
    overlap: int,
    probe_horizon: int,
) -> list[dict]:
    """Build a bounded 판례일련번호 candidate window around the repo high-watermark."""
    if overlap < 0 or probe_horizon < 0:
        raise ValueError("overlap and probe_horizon must be non-negative")
    if overlap == 0 and probe_horizon == 0:
        return []

    max_id = _max_committed_precedent_id(output_dir)
    if max_id is None:
        logger.info("Skipping ID window probe: no committed precedent IDs found")
        return []

    start = max(1, max_id - overlap)
    end = max_id + probe_horizon
    logger.info(f"Probing precedent ID window: {start}..{end} (max_seen={max_id})")
    return [
        {"판례일련번호": str(prec_id), "_source": "id_window"}
        for prec_id in range(start, end + 1)
    ]


def _merge_candidates(*groups: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    for group in groups:
        for item in group:
            prec_id = str(item.get("판례일련번호", "") or "")
            if not prec_id:
                continue
            source = item.get("_source", "date")
            if prec_id in merged:
                sources = set(str(merged[prec_id].get("_source", "")).split(","))
                sources.add(source)
                merged[prec_id]["_source"] = ",".join(sorted(s for s in sources if s))
                for key, value in item.items():
                    if key != "_source" and value and not merged[prec_id].get(key):
                        merged[prec_id][key] = value
            else:
                candidate = dict(item)
                candidate["_source"] = source
                merged[prec_id] = candidate
    return sorted(merged.values(), key=_precedent_sort_key)


def _resolve_output_path(
    path: str,
    parsed: dict,
    output_dir: Path,
    *,
    assigned_paths: dict[str, str] | None = None,
) -> str:
    """Avoid overwriting an existing different serial when an incremental path collides."""
    abs_path = output_dir / path
    serial = parsed.get("판례정보일련번호", "")
    base = Path(path)
    suffixed = str(base.with_name(f"{base.stem}_{serial}{base.suffix}"))
    existing_serial = _frontmatter_serial(abs_path)
    if existing_serial is None:
        if (output_dir / suffixed).is_file() and _frontmatter_serial(output_dir / suffixed) == serial:
            return suffixed
        if assigned_paths is not None:
            assigned = assigned_paths.get(path)
            if assigned is not None and assigned != serial:
                return suffixed
        return path
    if existing_serial == serial:
        return path

    return suffixed


def _fetch_detail(prec_id: str, refresh: bool) -> tuple[bytes | None, Exception | None]:
    try:
        return get_precedent_detail(prec_id, refresh=refresh), None
    except DailyQuotaExhausted:
        raise
    except Exception as exc:
        return None, exc


@retry_inventory
def _collect_recent_ids(days: int) -> list[dict]:
    """Search API for precedents with 선고일자 in the last N days."""
    if days < 0:
        raise ValueError("days must be non-negative")
    date_range = _date_range(days)
    logger.info(f"Searching precedents in date range: {date_range}")

    all_precs: list[dict] = []
    seen: set[str] = set()
    page = 1
    total = None

    while True:
        result = search_precedents(
            query="", page=page, display=500, sort="ddes",
            date_range=date_range,
        )
        if total is None:
            total = result["totalCnt"]
        batch = result["precedents"]
        # A date query may return fewer than the requested 500 per page.
        if (result["totalCnt"] != total or result.get("page", page) != page
                or len(all_precs) + len(batch) > total or (not batch and len(all_precs) < total)):
            raise InventoryChanged(f"Incomplete recent precedent inventory on page {page}")
        for prec in batch:
            prec_id = prec.get("판례일련번호", "")
            if not prec_id.isdecimal() or prec_id in seen:
                raise InventoryChanged(f"Invalid or duplicate precedent ID on page {page}")
            seen.add(prec_id)
            all_precs.append({**prec, "_source": "date"})

        logger.info(f"Search page {page}: {len(all_precs)}/{total}")

        if len(all_precs) == total:
            break
        page += 1

    all_precs.sort(key=_precedent_sort_key)
    return all_precs


def run(
    days: int = DEFAULT_LOOKBACK_DAYS,
    dry_run: bool = False,
    output_dir: Path = PRECEDENT_KR_DIR,
    id_overlap: int = 0,
    id_probe_horizon: int = 0,
    refresh_recent: bool = False,
    check_full_list: bool = False,
    requested_ids: set[str] | None = None,
    refresh_all: bool = False,
    recheck_no_result: bool = False,
    workers: int = CONCURRENT_WORKERS,
) -> dict:
    """Run incremental update. Returns stats dict."""
    requested_ids = requested_ids or set()
    if days < 0:
        raise ValueError("days must be non-negative")
    if workers < 1:
        raise ValueError("workers must be at least 1")
    if requested_ids and not check_full_list:
        raise ValueError("Explicit retries require the full precedent inventory")
    if refresh_all and not check_full_list:
        raise ValueError("Full refresh requires the full precedent inventory")
    if recheck_no_result and not check_full_list:
        raise ValueError("Rechecking all unavailable IDs requires the full precedent inventory")
    reset_path_registry()

    # Step 1: find recent and high-ID-window precedents.
    recent = _collect_recent_ids(days)
    logger.info(f"Found {len(recent)} precedents in last {days} days")
    id_window = _collect_id_window_ids(
        output_dir,
        overlap=id_overlap,
        probe_horizon=id_probe_horizon,
    )
    logger.info(f"Found {len(id_window)} precedent ID-window candidates")

    no_result_ids = cache.load_no_result_ids()
    listed: set[str] = set()
    existing: set[str] = set()
    inventory: list[dict] = []
    unavailable: set[str] = set()
    retry_ids: set[str] = set()
    recent_fresh: set[str] = set()
    expected_requests = 0
    if check_full_list:
        listed = set(fetch_all_ids(display=500))
        if unknown := requested_ids - listed:
            raise ValueError(f"Requested precedent IDs absent from the listing: {sorted(unknown)}")
        existing = {str(i) for i in _iter_repo_serials(output_dir)}
        unpublished = listed - existing
        cached = set(cache.list_cached_ids())
        # A restored XML must take precedence over an earlier negative result.
        unavailable = (unpublished & no_result_ids) - cached
        if recheck_no_result:
            retry_ids = set(unpublished & no_result_ids)
            conflicts = existing & listed & no_result_ids
            if conflicts:
                logger.info("Rechecking published precedents marked unavailable: %s", ", ".join(sorted(conflicts)))
                retry_ids.update(conflicts)
        elif refresh_recent or refresh_all:
            # Revisit older no-match responses over 31 days without polling
            # the full negative cache on every daily run.
            retry_ids = {
                i for i in scheduled_rechecks(unpublished & no_result_ids)
                if i not in cached or parse_precedent_xml(cache.get_detail(i)) is None
            }
            # Another runner can publish a decision this cache still marks as unavailable.
            conflicts = existing & listed & no_result_ids
            if conflicts:
                logger.info("Rechecking published precedents marked unavailable: %s", ", ".join(sorted(conflicts)))
                retry_ids.update(conflicts)
        # A manually verified recovery need not wait for its next rotation.
        retry_ids.update(requested_ids & unpublished)
        unavailable -= retry_ids
        inventory_ids = (unpublished - unavailable) | retry_ids
        if refresh_all:
            inventory_ids |= existing & listed
        inventory = [{"판례일련번호": i, "_source": "inventory"} for i in inventory_ids]
        logger.info("Full precedent inventory: listed=%d unpublished=%d unavailable=%d",
                    len(listed), len(unpublished), len(unavailable))

    candidates = _merge_candidates(recent, id_window, inventory)
    if check_full_list:
        recent_fresh = {item["판례일련번호"] for item in recent} if refresh_recent else set()
        refresh_targets = set(recent_fresh)
        if refresh_all:
            refresh_targets |= (existing & listed) | (unpublished - no_result_ids)
        uncached = {item["판례일련번호"] for item in candidates} - existing - cached - no_result_ids
        expected_requests = len(refresh_targets | retry_ids | uncached)
        ensure_headroom(expected_requests=expected_requests, corpus="precedents")

    # Step 2: filter candidates deterministically before chunked concurrent fetching.
    committed = 0
    restored: set[str] = set()
    errors = 0
    no_result = 0
    assigned_paths: dict[str, str] = {}
    published_paths: dict[str, list[str]] | None = None
    work_items: list[tuple[dict, bool]] = []

    for prec_meta in candidates:
        prec_id = prec_meta["판례일련번호"]
        source = str(prec_meta.get("_source", "date"))
        from_date_search = "date" in source.split(",")
        refresh = (
            (refresh_recent and from_date_search)
            or (
                refresh_all
                and prec_id in listed
                and (prec_id in existing or prec_id not in no_result_ids)
            )
            or prec_id in retry_ids
        )
        # An ID probe may find an old XML snapshot of a decision corrected in Git.
        if check_full_list and prec_id in existing and not refresh:
            continue
        if prec_id in no_result_ids and not refresh and cache.get_detail(prec_id) is None:
            no_result += 1
            continue
        work_items.append((prec_meta, refresh))

    # Step 3: fetch details in bounded chunks and write/commit in exact sorted order.
    processed = 0
    pool = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    try:
        for offset in range(0, len(work_items), _FETCH_CHUNK_SIZE):
            chunk = work_items[offset:offset + _FETCH_CHUNK_SIZE]
            if pool is None or len(chunk) <= 1:
                results = [
                    _fetch_detail(prec_meta["판례일련번호"], refresh)
                    for prec_meta, refresh in chunk
                ]
            else:
                futures = [
                    pool.submit(_fetch_detail, prec_meta["판례일련번호"], refresh)
                    for prec_meta, refresh in chunk
                ]
                results = [future.result() for future in futures]

            for (prec_meta, _refresh), (raw, fetch_err) in zip(chunk, results):
                processed += 1
                prec_id = prec_meta["판례일련번호"]
                source = str(prec_meta.get("_source", "date"))
                from_date_search = "date" in source.split(",")

                try:
                    if fetch_err is not None:
                        raise fetch_err
                    if raw is None:
                        raise ValueError(f"Empty precedent detail for ID {prec_id}")

                    parsed = parse_precedent_xml(raw)
                    if parsed is None or parsed["판례정보일련번호"] != prec_id:
                        raise ValueError(f"Invalid precedent detail for ID {prec_id}")
                    unavailable.discard(prec_id)
                    if prec_id in no_result_ids:
                        restored.add(prec_id)
                        if check_full_list and prec_id in existing and not from_date_search and not refresh_all:
                            # Repair the cache only. A negative marker is not a request to rewrite history.
                            continue

                    reset_path_registry()
                    path = get_precedent_path(parsed)
                    path = _resolve_output_path(
                        path,
                        parsed,
                        output_dir,
                        assigned_paths=assigned_paths,
                    )
                    assigned_paths[path] = prec_id
                    abs_path = output_dir / path

                    if dry_run:
                        logger.info(f"[dry-run] Would write: {path}")
                        continue

                    md = precedent_to_markdown(parsed)
                    stale_paths: list[str] = []
                    if abs_path.is_file():
                        previous = abs_path.read_text(encoding="utf-8")
                        # Do not republish a decision for a legacy YAML quote alone.
                        header, separator, body = previous.partition("\n---\n")
                        header = re.sub(r"(?m)^선고일자: '(\d{4}-\d{2}-\d{2})'$", r"선고일자: \1", header)
                        if header + separator + body == md:
                            continue
                    else:
                        # A corrected case number, court or date gives a published decision a new path.
                        if published_paths is None:
                            published_paths = _repo_paths_by_serial(output_dir)
                        stale_paths = [
                            old for old in published_paths.get(prec_id, [])
                            if old != path and _frontmatter_serial(output_dir / old) == prec_id
                        ]
                    abs_path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(abs_path, md)

                    result = commit_precedent(
                        path, parsed, cwd=output_dir, skip_dedup=True, stale_paths=stale_paths,
                    )
                    if result:
                        committed += 1

                except NoResultError:
                    if prec_id in listed and prec_id not in requested_ids:
                        unavailable.add(prec_id)
                    if (from_date_search or prec_id in listed) and prec_id not in no_result_ids:
                        cache.add_no_result_id(prec_id)
                        no_result_ids.add(prec_id)
                    no_result += 1

                except Exception as e:
                    logger.error(f"Failed prec_id {prec_id}: {e}")
                    errors += 1

                if processed % 50 == 0:
                    logger.info(
                        f"Progress: {processed}/{len(work_items)} "
                        f"(committed={committed}, no_result={no_result}, errors={errors})"
                    )
    finally:
        if pool is not None:
            pool.shutdown(wait=True)

    stats = {
        "found": len(candidates),
        "date_found": len(recent),
        "id_window_found": len(id_window),
        "committed": committed,
        "errors": errors,
        "no_result": no_result,
    }
    if restored and not dry_run:
        cache.clear_no_result_ids(restored)
    if check_full_list and not dry_run:
        published = {str(i) for i in _iter_repo_serials(output_dir)}
        missing = listed - published - unavailable
        stats.update(listed=len(listed), covered=len(listed & published), restored=len(restored),
                     unavailable=len(unavailable - published), retried=len(retry_ids - recent_fresh), missing=len(missing))
        report_revision_coverage("Precedent", stats)
        if missing:
            logger.error("Precedents missing from HEAD: %s", ", ".join(sorted(missing)))
    logger.info(f"Update done: {stats}")
    return stats


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    parser = argparse.ArgumentParser(description="Incremental precedent update")
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_LOOKBACK_DAYS,
        help=f"Lookback days (default: {DEFAULT_LOOKBACK_DAYS})",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report without writing")
    parser.add_argument("--output-dir", type=Path, default=PRECEDENT_KR_DIR)
    parser.add_argument("--check-full-list", action="store_true",
                        help="Discover and verify listed decisions outside both incremental windows")
    parser.add_argument("--retry-ids", default="",
                        help="Comma-separated listed IDs to retry and require in HEAD with --check-full-list")
    parser.add_argument(
        "--id-overlap",
        type=int,
        default=0,
        help="Probe this many IDs below the current repository max 판례일련번호",
    )
    parser.add_argument(
        "--id-probe-horizon",
        type=int,
        default=0,
        help="Probe this many IDs above the current repository max 판례일련번호",
    )
    parser.add_argument(
        "--refresh-recent",
        action="store_true",
        help="Bypass cache for date-search candidates to detect upstream edits",
    )
    parser.add_argument(
        "--refresh-all",
        action="store_true",
        help="Re-fetch all listed precedents from the API with --check-full-list",
    )
    parser.add_argument(
        "--recheck-no-result",
        action="store_true",
        help="Re-check all listed IDs in the negative cache with --check-full-list",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=CONCURRENT_WORKERS,
        help=f"Number of concurrent detail fetch workers (default: {CONCURRENT_WORKERS})",
    )
    args = parser.parse_args()
    if args.days < 0:
        parser.error("--days must be non-negative")
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    requested_ids = {s.strip() for s in args.retry_ids.split(",")} if args.retry_ids else set()
    if any(not re.fullmatch(r"[0-9]+", s) for s in requested_ids):
        parser.error("--retry-ids requires comma-separated numeric IDs")

    stats = run(
        days=args.days,
        dry_run=args.dry_run,
        output_dir=args.output_dir,
        id_overlap=args.id_overlap,
        id_probe_horizon=args.id_probe_horizon,
        refresh_recent=args.refresh_recent,
        check_full_list=args.check_full_list,
        requested_ids=requested_ids,
        refresh_all=args.refresh_all,
        recheck_no_result=args.recheck_no_result,
        workers=args.workers,
    )
    print(
        f"found={stats['found']} date_found={stats['date_found']} "
        f"id_window_found={stats['id_window_found']} committed={stats['committed']} "
        f"no_result={stats['no_result']} errors={stats['errors']}"
    )
    if stats["errors"] or stats.get("missing"):
        raise SystemExit(f"Precedent update failed: errors={stats['errors']}, missing={stats.get('missing', 0)}")


if __name__ == "__main__":
    main()
