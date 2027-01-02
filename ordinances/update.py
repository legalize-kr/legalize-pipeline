"""Incremental ordinance update entrypoint."""

import argparse
import logging
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from core.github_actions import report_rebuild_review, report_revision_coverage
from core.inventory import initial_history_only, retry_inventory
from core.quota_budget import ensure_headroom

from . import cache, deferred_revisions, source_audit, source_errors
from .config import CONCURRENT_WORKERS, ORDINANCE_REPO, STORAGE_TYPES
from .converter import parse_ordinance_xml
from .fetch_cache import fetch_all_current, fetch_details, fetch_history_for_entries, record_issuance
from .git_engine import committed_metadata as _committed_metadata
from .import_ordinances import _frontmatter_from_markdown, import_from_cache, revision_key

logger = logging.getLogger(__name__)
SERIAL = "자치법규일련번호"
IDENTITY = "자치법규ID"
# The daily ordinance workflow was introduced in fd11ba2.
DAILY_START = "20260505"


def _date_range(days: int) -> str:
    today = datetime.now(ZoneInfo("Asia/Seoul"))
    since = today - timedelta(days=days)
    return f"{since:%Y%m%d}~{today:%Y%m%d}"


def _compact_date(value: str) -> str:
    return "".join(ch for ch in str(value) if ch.isdigit())


def _within_date_range(entry: dict, date_range: str) -> bool:
    try:
        start, end = date_range.split("~", 1)
    except ValueError:
        return True
    value = _compact_date(entry.get("공포일자", ""))
    return bool(value) and start <= value <= end


def _published_text_review(repo: Path, listed: dict[str, dict]) -> tuple[int, set[str]]:
    """Find text restored under an already published serial without rewriting its commit."""
    hits = subprocess.run(
        ["git", "grep", "--cached", "-lzE", "^본문출처: .?parsing-failed", "--", "*/본문.md"],
        cwd=repo, capture_output=True, text=True,
    )
    if hits.returncode not in (0, 1):
        hits.check_returncode()
    empty = 0
    recovered = {}
    for path in hits.stdout.split("\0"):
        if not path:
            continue
        metadata = _frontmatter_from_markdown(repo / path)
        if metadata.get("본문출처") != "parsing-failed":
            continue
        empty += 1
        serial = str(metadata.get(SERIAL, ""))
        row = listed.get(serial)
        if not row or row[IDENTITY] != str(metadata.get(IDENTITY, "")):
            continue
        raw = cache.get_detail(serial, historical=True)
        if raw and cache.matches_detail(raw, row[IDENTITY], serial, row, require_text=True):
            recovered[serial] = cache.recovery_evidence(raw)
    _report_text_recoveries(recovered)
    return empty, set(recovered)


def _report_text_recoveries(recovered: dict[str, tuple[str, int, int]]) -> None:
    if not recovered:
        return
    rows = []
    for serial, (digest, articles, addenda) in sorted(recovered.items()):
        logger.info(
            "Ordinance text recovery candidate MST=%s xml_sha256=%s articles=%d addenda=%d",
            serial, digest, articles, addenda,
        )
        rows.append(f"| {serial} | {digest} | {articles} | {addenda} |\n")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write("### Ordinance text recovery candidates\n\n")
            summary.write("| MST | Cached XML SHA-256 | Articles | Addenda |\n|---|---|---:|---:|\n")
            summary.writelines(rows)
            summary.write("\n")


@retry_inventory
def _read_inventory(workers: int) -> tuple[list[dict], dict[str, dict]]:
    # A repeal, a future version or an omnibus amendment may have no current row.
    options = dict(display=500, list_workers=workers, check_quota=True, require_complete=True)
    ensure_headroom(expected_requests=1, corpus="ordinances")
    current = fetch_all_current(None, history=False, **options)
    ensure_headroom(expected_requests=1, corpus="ordinances")
    history = fetch_all_current(None, history=True, **options)
    listed = {}
    for rows in (history, current):
        for row in rows:
            record_issuance(listed, row)
    return current, listed


def _daily_inventory(
    workers: int, date_range: str, committed: set[str], latest: dict[str, tuple[str, int]],
    published: dict[str, tuple[str, str]], repo: Path, *, check_source: bool = False,
) -> tuple[dict[str, dict], set[str], dict[str, int]]:
    current, listed = _read_inventory(workers)
    for serial, record in cache.load_unresolved().items():
        if record["reason"] == "upstream_xml_eof" and listed.get(serial, {}).get(IDENTITY) != record["id"]:
            raise RuntimeError(f"Unresolved ordinance missing or changed in history: {serial}")
    current_ids = {row[IDENTITY] for row in current}
    recent = {s for s, row in listed.items() if _within_date_range(row, date_range)}
    daily_ids = {row[IDENTITY] for s, row in listed.items() if s in recent or row["공포일자"] >= DAILY_START}
    new_ids = (current_ids | daily_ids) - latest.keys()
    # Keep legacy archive work separate. A late filing for an unseen ID must
    # still trigger its complete history even after the date window closes.
    history_only = {
        s for s, row in listed.items()
        if s not in committed and row[IDENTITY] not in new_ids and row["공포일자"] < DAILY_START
    }
    initial = initial_history_only(cache.CACHE_DIR / "initial_history_only.json", history_only)
    new_ids.update(listed[s][IDENTITY] for s in history_only - initial if listed[s][IDENTITY] not in latest)

    changed = set()
    for serial, (owner, date) in published.items():
        if serial not in listed:
            continue
        row = listed[serial]
        version = revision_key(row)
        # Legacy compiler commits clamp dates before the Git epoch.
        clamped = date == "1970-01-01" and version[0] < date
        if owner != row[IDENTITY] or (date != version[0] and not clamped):
            changed.add(serial)
            if owner == row[IDENTITY]:
                latest[owner] = max(latest[owner], version)

    required = set(listed)
    corrections = set()
    backfills = set()
    older = archived = unsupported = 0
    for serial, row in listed.items():
        identity = row[IDENTITY]
        if row.get("자치법규종류") and row["자치법규종류"] not in STORAGE_TYPES:
            unsupported += 1
        elif serial in committed or identity in new_ids:
            continue
        elif identity not in latest:
            archived += 1
        else:
            previous = latest[identity]
            version = revision_key(row)
            # A disappeared same-day predecessor can mean a source correction.
            if version > previous and version[0] == previous[0] and str(previous[1]) not in listed:
                corrections.add(serial)
            elif version > previous or serial in recent:
                continue
            else:
                older += 1
                if serial not in initial:
                    backfills.add(serial)
        required.remove(serial)

    listed_count = len(listed)
    current_review = {row[SERIAL] for row in current if row.get("자치법규종류") != "기타"} - required
    empty, recovered_text = _published_text_review(repo, listed)
    review_count = report_rebuild_review("Ordinance", {
        "Current": current_review,
        "Same-day replacements": corrections,
        "Earlier revisions since daily updates began or filed late": backfills,
        "Published revisions with a changed ID or promulgation date": changed,
        "Published without text, articles or addenda now available": recovered_text,
    })
    deferred = deferred_revisions.load_entries()
    audit = source_audit.audit(
        current, listed, since=date_range.split("~")[0], workers=workers,
        required=required, committed=committed, reserve=len((required | deferred.keys()) - committed),
    ) if check_source else {}
    for serial, row in deferred.items():
        if serial not in committed:
            required.add(serial)
            listed.setdefault(serial, row)
    coverage = {
        "listed": listed_count, "recent": len(recent), "required": len(required),
        "unsupported": unsupported, "older": older, "archived": archived,
        "replacements": len(corrections), "current_review": len(current_review),
        "review": review_count, "source_changes": len(changed),
        "published_without_text": empty, "recovered_text": len(recovered_text),
        **audit,
    }
    selected = {s: row for s, row in listed.items() if s in required and s not in committed}
    logger.info("Ordinance inventory: %s, selected=%s", coverage, len(selected))
    return selected, required, coverage


def _deferred_serials(serials: list[str]) -> set[str]:
    deferred = set()
    for serial in serials:
        if serial not in deferred_revisions.load_entries():
            continue
        raw = cache.get_detail(serial, historical=True)
        if not raw:
            continue
        try:
            detail = parse_ordinance_xml(raw)
        except ValueError as error:
            entry = deferred_revisions.accepted_entry(serial, raw, error)
            if entry is None:
                continue
            deferred.add(serial)
            message = f"MST={serial}: {entry['reason']} Review expires {entry['expires_on']}. Revision not published."
            logger.warning("Deferred ordinance revision %s", message)
            print(f"::warning title=Deferred ordinance revision::{message}")
            summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary_path:
                with Path(summary_path).open("a", encoding="utf-8") as summary:
                    summary.write(f"\nDeferred ordinance revision {message}\n")
                    for url in entry["sources"]:
                        summary.write(f"\nSource: {url}\n")
        else:
            entry = deferred_revisions.load_entries()[serial]
            if any(str(detail["metadata"].get(key, "")) != entry[key]
                   for key in ("자치법규ID", "자치법규일련번호")):
                raise ValueError(f"Reviewed ordinance revision {serial} returned a different identity")
            if not any(article["조문내용"].strip() for article in detail["articles"]):
                raise ValueError(f"Reviewed ordinance revision {serial} lost its article text")
    return deferred


def run(
    *,
    repo: Path = ORDINANCE_REPO,
    limit: int | None = None,
    workers: int = CONCURRENT_WORKERS,
    commit: bool = False,
    types: list[str] | None = None,
    org: str = "",
    sborg: str = "",
    days: int = 14,
    check_source: bool = False,
) -> dict[str, int]:
    date_range = _date_range(days)
    daily = commit and limit is None and not (types or org or sborg)
    if check_source and not daily:
        raise ValueError("Source checks require a full, unfiltered ordinance update with --commit")
    if daily:
        shallow = subprocess.check_output(["git", "rev-parse", "--is-shallow-repository"], cwd=repo, text=True)
        if shallow.strip() != "false":
            raise RuntimeError("Full published ordinance history required")
        if subprocess.check_output(["git", "status", "--porcelain"], cwd=repo):
            raise RuntimeError("Ordinance update requires a clean worktree")
    published = {}
    committed, latest = _committed_metadata(repo, by_serial=published if daily else None) if commit else (set(), {})
    coverage = {}
    if daily:
        selected, required, coverage = _daily_inventory(
            workers, date_range, committed, latest, published, repo, check_source=check_source,
        )
        ensure_headroom(expected_requests=len(selected), corpus="ordinances")
    else:
        current = fetch_all_current(types, org=org, sborg=sborg, max_entries=limit, date_range=date_range)
        history = fetch_history_for_entries(current, types) if current else []
        selected = {}
        for row in history + current:
            serial = row.get(SERIAL) or row.get(IDENTITY)
            if serial and serial not in committed and (
                row.get(IDENTITY) not in latest or _within_date_range(row, date_range)
            ):
                selected.setdefault(serial, row)
        required = set(selected)
    import_serials = list(selected)
    pending_xml = {}
    fetch_counter = fetch_details(list(selected.values()), workers=workers, refresh_cached=commit,
                                  **({"pending_xml": pending_xml} if daily else {}))
    cached, fetched, fetch_errors = fetch_counter.snapshot()
    deferred = _deferred_serials(import_serials) if commit and not fetch_errors else set()
    if pending_xml and not fetch_errors:
        deferred.update(source_errors.verify_pending(pending_xml, list(selected.values()), repo))
    missing_text = set()
    import_stats = import_from_cache(
        repo,
        limit=None,
        commit=commit,
        serials=[serial for serial in import_serials if serial not in deferred] if not fetch_errors else [],
        skip_dedup=daily,
        **({"defer_empty": missing_text} if daily else {}),
    )
    if missing_text:
        deferred.update(missing_text)
        message = ("Published text retained because both articles and addenda are missing. "
                   f"Held revisions, including successors, will retry: {', '.join(sorted(missing_text))}")
        logger.warning("%s", message)
        if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
            print(f"::warning title=Pending ordinance text::{message}")
            with Path(summary_path).open("a", encoding="utf-8") as summary:
                summary.write(f"\n{message}\n")
    stats = {
        "cached": cached,
        "fetched": fetched,
        "fetch_errors": fetch_errors,
        "deferred": len(deferred),
        **coverage,
        **import_stats,
    }
    if commit:
        committed_serials, _ = _committed_metadata(repo)
        unavailable = {serial for serial in selected.keys() & cache.load_no_result_serials()
                       if cache.get_detail(serial, historical=True) is None}
        missing = required - committed_serials - unavailable - deferred
        stats["missing"] = len(missing)
        if daily:
            stats["covered"] = len(required & committed_serials)
            stats["unavailable"] = len(unavailable)
            if unavailable:
                logger.warning("Unavailable ordinance detail, will retry: %s", ", ".join(sorted(unavailable)))
            report_revision_coverage("Ordinance revision", stats)
        if missing:
            logger.error("Required ordinance revisions are missing from HEAD: %s", ", ".join(sorted(missing)))
    logger.info("ordinance update done: %s", stats)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch and import ordinances")
    parser.add_argument("--repo", type=Path, default=ORDINANCE_REPO)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=CONCURRENT_WORKERS)
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--check-source", action="store_true", help="Compare live details with the full inventories")
    parser.add_argument("--type", dest="types", action="append", help="자치법규종류. Repeatable.")
    parser.add_argument("--org", default="", help="Optional law.go.kr 광역 org code")
    parser.add_argument("--sborg", default="", help="Optional law.go.kr 기초 sborg code")
    parser.add_argument("--days", type=int, default=14, help="Lookback for recent historical filings and scoped probes")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stats = run(
        repo=args.repo,
        limit=args.limit,
        workers=args.workers,
        commit=args.commit,
        types=args.types,
        org=args.org,
        sborg=args.sborg,
        days=args.days,
        check_source=args.check_source,
    )
    if stats["errors"] or stats["fetch_errors"] or stats.get("missing", 0):
        raise SystemExit(f"Ordinance update failed: errors={stats['errors']}, missing={stats.get('missing', 0)}, fetch_errors={stats['fetch_errors']}")


if __name__ == "__main__":
    main()
