"""Incremental updater for new/amended laws.

Uses search API to find recently changed laws, then fetches and commits
only the new versions directly (no full history traversal).

Usage (from legalize-pipeline root):
    python -m laws.update                    # Update recent laws (default 14 days)
    python -m laws.update --days 30          # Look back 30 days
    python -m laws.update --law-type 법률    # Only 법률
    python -m laws.update --dry-run          # Preview only
"""

import argparse
import logging
import re
import subprocess
from datetime import datetime, timedelta
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import yaml

from core.github_actions import report_rebuild_review, report_revision_coverage
from core.inventory import initial_history_only

from . import cache
from .api_client import (
    fetch_history_inventory,
    get_law_detail,
    get_law_history,
    normalize_history_law_name,
    retain_history_entry,
    search_laws,
)
from .audit_history_vs_git import DEFAULT_RECENT_DAYS, audit as audit_history_vs_git
from .checkpoint import get_last_update, get_processed_msts, mark_processed, set_last_update
from .config import KR_DIR, LAW_API_KEY
from .converter import (
    entry_sort_key,
    format_date,
    get_group_and_filename,
    get_law_path,
    law_to_markdown,
    reset_path_registry,
)
from .failures import clear_failed
from .git_engine import commit_law
from .import_laws import RebuildRequired, build_commit_msg, require_monotonic_revision

logger = logging.getLogger(__name__)
# The daily law workflow was introduced in 6f4bea6.
DAILY_START = "20260401"


def _markdown_frontmatter(md_file) -> dict | None:
    try:
        text = md_file.read_text(encoding="utf-8")
    except OSError:
        return None
    if not text.startswith("---"):
        return None
    try:
        yaml_str, _body = text.removeprefix("---\n").split("\n---\n", 1)
    except ValueError:
        return None
    try:
        fm = yaml.safe_load(yaml_str)
    except yaml.YAMLError:
        return None
    return fm if isinstance(fm, dict) else None


def _markdown_law_id(md_file) -> str | None:
    fm = _markdown_frontmatter(md_file)
    return str(fm.get("법령ID", "")) if fm is not None else None


def _find_existing_path_for_law_id(law_name: str, law_type: str, law_id: str) -> str | None:
    """Return the relative path of an existing on-disk file matching ``law_id``.

    ``update.py`` runs with an empty ``PathRegistry`` every invocation, so
    ``get_law_path`` cannot honor the compiler's first-write-wins reverse
    index across runs. Without this lookup, a law whose canonical path was
    previously qualified (e.g. ``법률(법률).md``) or whose ``법령구분`` shifted
    (e.g. ``기획재정부령`` → ``재정경제부령``), or whose title changes enough
    to compute a new group directory, gets a *new* file written at the
    freshly computed canonical path, while the old file is left behind as an
    orphan. ``laws.validate`` then fails because two files share one MST and
    only one survives ``generate_metadata``'s MST-keyed dict.

    The fix mirrors compiler::PathRegistry's ``_by_id`` semantics by
    consulting the file system: prefer the expected group directory for the
    common law-type rename case, then fall back to all ``kr/**/*.md`` files
    for law title renames that move the group directory.
    """
    if not law_id:
        return None

    group, _ = get_group_and_filename(law_name, law_type)
    group_dir = KR_DIR / group
    candidates = []
    if group_dir.is_dir():
        candidates.extend(sorted(group_dir.glob("*.md")))
    candidates.extend(
        md_file
        for md_file in sorted(KR_DIR.rglob("*.md"))
        if md_file.parent != group_dir
    )

    for md_file in candidates:
        if _markdown_law_id(md_file) == str(law_id):
            return str(md_file.relative_to(KR_DIR.parent))

    return None


def _current_law_path(law_name: str, law_type: str, law_id: str) -> str:
    """Return the natural current-name path, avoiding different-ID collisions."""

    group, filename = get_group_and_filename(law_name, law_type)
    path = f"kr/{group}/{filename}.md"
    abs_path = KR_DIR.parent / path
    if abs_path.exists():
        existing_id = _markdown_law_id(abs_path)
        if existing_id and existing_id != str(law_id):
            return f"kr/{group}/{filename}({law_type}).md"
        if existing_id is None and law_id:
            return f"kr/{group}/{filename}({law_type}).md"
    return path


def _resolve_write_path_for_law(
    law_name: str,
    law_type: str,
    law_id: str,
    *,
    dry_run: bool = False,
    paths_by_id: dict[str, str] | None = None,
) -> tuple[str, list[str]]:
    """Return write path and extra paths needed to commit path migration.

    Existing same-ID files are moved to the current-name path instead of
    preserving stale title/ministry paths. This prevents future path drift
    like 법률 files remaining under a pre-rename directory while 시행령 and
    시행규칙 are written under the current directory.
    """

    if not law_id:
        return get_law_path(law_name, law_type, law_id), []

    existing_path = (paths_by_id.get(law_id) if paths_by_id is not None
                     else _find_existing_path_for_law_id(law_name, law_type, law_id))
    current_path = _current_law_path(law_name, law_type, law_id)
    if not existing_path or existing_path == current_path:
        return current_path, []

    old_abs = KR_DIR.parent / existing_path
    new_abs = KR_DIR.parent / current_path
    logger.info("Moving law_id=%s path: %s -> %s", law_id, existing_path, current_path)
    if not dry_run:
        new_abs.parent.mkdir(parents=True, exist_ok=True)
        if new_abs.exists():
            subprocess.run(
                ["git", "rm", "--force", existing_path],
                cwd=KR_DIR.parent,
                check=True,
                capture_output=True,
                text=True,
            )
        else:
            subprocess.run(
                ["git", "mv", "-f", existing_path, current_path],
                cwd=KR_DIR.parent,
                check=True,
                capture_output=True,
                text=True,
            )
    elif old_abs.exists():
        logger.info("[DRY-RUN] would move %s -> %s", existing_path, current_path)
    return current_path, [existing_path]


def _committed_msts() -> set[str]:
    """Read the publication branch once, ignoring archives and partial matches."""
    git = ["git", "-C", str(KR_DIR.parent)]
    head = subprocess.run([*git, "rev-parse", "--verify", "--quiet", "HEAD"], capture_output=True)
    if head.returncode == 1:
        return set()
    head.check_returncode()
    log = subprocess.check_output([*git, "log", "HEAD", "--format=%B"], text=True)
    return set(re.findall(r"^법령MST: ([0-9]+)$", log, re.MULTILINE))


def _append_missing_cache_history_msts(
    all_laws: list[dict],
    seen_msts: set[str],
    *,
    recent_days: int = DEFAULT_RECENT_DAYS,
) -> int:
    """Append valid-detail history MSTs that are cached but absent from Git."""

    report = audit_history_vs_git(recent_days=recent_days)
    added = 0
    for record in report.missing_in_git_with_valid_detail:
        if not record.mst or record.mst in seen_msts:
            continue
        all_laws.append({
            "법령일련번호": record.mst,
            "법령명한글": record.law_name,
            "제개정구분명": record.amendment,
            "법령구분": record.law_type,
            "공포일자": record.promulgation_date,
            "공포번호": record.promulgation_number,
            "시행일자": "",
        })
        seen_msts.add(record.mst)
        added += 1
    return added


def _listed_detail(listed: dict, *, live: bool) -> dict:
    """Check an issuance against lsHistory before sorting or caching it."""
    mst = listed["법령일련번호"]
    detail = get_law_detail(mst, live=live)
    meta = detail["metadata"]
    if (not meta.get("법령ID") or meta["공포일자"] != listed["공포일자"]
            or normalize_history_law_name(meta["법령명한글"]) != normalize_history_law_name(listed["법령명한글"])):
        raise RuntimeError(f"Law detail does not match the listed issuance for MST={mst}")
    if "," not in listed["법령구분"] and "," not in listed["공포번호"]:
        if (meta["법령구분"] != listed["법령구분"] or not meta["공포번호"]
                or meta["공포번호"].lstrip("0") != listed["공포번호"].lstrip("0")):
            raise RuntimeError(f"Law detail does not match the listed issuance for MST={mst}")
        return detail

    # Match the full set of ministry/number pairs, then sort by the XML primary.
    basic = ElementTree.fromstring(detail["raw_xml"]).find("기본정보")
    kinds = [kind.strip() for kind in listed["법령구분"].split(",")]
    numbers = [number.strip() for number in listed["공포번호"].split(",")]
    if kinds[-1] == numbers[-1] == "":
        # lsHistory can leave one empty joint slot after a single issuer.
        kinds.pop()
        numbers.pop()
    if basic is not None and len(kinds) == len(numbers) and all(kinds):
        pairs = [(basic.findtext("법종구분", ""), basic.findtext("공포번호", ""))]
        pairs.extend((order.findtext("공동부령구분", ""), order.findtext("공포번호", ""))
                     for order in basic.findall("공동부령정보/공동부령"))
        if (pairs[0] == (detail["metadata"]["법령구분"], detail["metadata"]["공포번호"])
                and all(n.isdecimal() for n in numbers) and all(n.isdecimal() for _, n in pairs)
                and sorted((k, int(n)) for k, n in zip(kinds, numbers)) == sorted((k, int(n)) for k, n in pairs)):
            return detail
    raise RuntimeError(f"Joint order does not match the listed issuance for MST={mst}")


def _publication_blob(detail: dict, listed: dict) -> str:
    detail["metadata"]["제개정구분"] = listed["제개정구분명"]
    return subprocess.check_output(
        ["git", "hash-object", "--stdin"], cwd=KR_DIR.parent, input=law_to_markdown(detail).encode(),
    ).decode().strip()


def _restore_recent_cache(recent: dict[str, dict], since: str) -> set[str]:
    """Reconcile recent XML and history entries against each published revision."""
    if not recent:
        return set()
    # Historical backfills can separate two recent issuances of the same law.
    log = subprocess.check_output([
        "git", "log", "HEAD", f"--since-as-filter={format_date(since)}T00:00:00+09:00",
        "--raw", "--no-renames", "--no-abbrev", "--format=%x1e%B%x00",
    ], cwd=KR_DIR.parent, text=True)
    review = set(recent)
    restored = 0
    history_added = 0
    for record in log.split("\x1e")[1:]:
        message, changes = record.split("\0", 1)
        match = re.search(r"^법령MST: ([0-9]+)$", message, re.MULTILINE)
        if not match or match[1] not in review:
            continue
        mst = match[1]
        blobs = re.findall(r"^:[0-7]+ 100644 [0-9a-f]+ ([0-9a-f]+) [AM]\t", changes, re.MULTILINE)
        if len(blobs) != 1:
            continue
        listed = recent[mst]
        cached_blob = None
        if cache.get_detail(mst):
            try:
                cached_blob = _publication_blob(_listed_detail(listed, live=False), listed)
            except (ElementTree.ParseError, ValueError, RuntimeError):
                pass
        if cached_blob != blobs[0]:
            try:
                live = _listed_detail(listed, live=True)
                if _publication_blob(live, listed) != blobs[0]:
                    raise RuntimeError("Live detail differs from Git")
                cache.put_verified_detail(mst, live["metadata"]["법령ID"], live["raw_xml"])
            except (ElementTree.ParseError, ValueError, RuntimeError, OSError) as exc:
                logger.warning("Keeping previous cache for published MST=%s (%s)", mst, type(exc).__name__)
                continue
            restored += 1
            logger.info("Restored published detail MST=%s from verified live XML", mst)
        history = cache.get_history(listed["법령명한글"]) or []
        if not any(row.get("법령일련번호") == mst for row in history):
            retain_history_entry(listed)
            history_added += 1
        review.remove(mst)
    logger.info("Recent law cache: published=%d restored=%d history_added=%d review=%d",
                len(recent), restored, history_added, len(review))
    return review


def update(
    days: int = 14,
    law_type_filter: str | None = None,
    dry_run: bool = False,
    max_pages: int = 50,
    augment_history: bool = True,
    backfill_discovered_history: bool = True,
    backfill_missing_from_cache: bool = False,
    cache_backfill_recent_days: int = DEFAULT_RECENT_DAYS,
    check_full_list: bool = False,
) -> int:
    """Query API for recently amended laws and import their latest versions."""
    if not LAW_API_KEY:
        if check_full_list:
            raise RuntimeError("Cannot verify law inventory without LAW_OC")
        logger.error("No API key (LAW_OC) configured. Cannot update.")
        return 0

    reset_path_registry()

    last = get_last_update()
    now = datetime.now(ZoneInfo("Asia/Seoul"))
    fallback_since = (now - timedelta(days=days)).strftime("%Y%m%d")
    since = min(last.replace("-", ""), fallback_since) if last else fallback_since
    today = now.strftime("%Y%m%d")

    logger.info(f"Searching amendments from {since} to {today}")

    # Collect all search results with their MSTs.
    # Bounded-iteration invariant: abort if pagination exceeds max_pages to
    # catch pagination regressions loudly (mirror of fetch_cache.py's invariant).
    all_laws: list[dict] = []
    page = 1
    while True:
        result = search_laws(query="", page=page, display=100, date_from=since, date_to=today)
        all_laws.extend(result["laws"])
        if page * 100 >= result["totalCnt"]:
            break
        if page >= max_pages:
            raise RuntimeError(
                f"laws.update pagination exceeded max_pages={max_pages} "
                f"(totalCnt={result['totalCnt']}, collected={len(all_laws)}). "
                f"Likely pagination regression, unexpected window size, or backfill — "
                f"raise --max-pages explicitly if this is intentional."
            )
        page += 1

    published = None

    def committed_msts():
        nonlocal published
        if published is None:
            published = _committed_msts()
        return published

    if check_full_list:
        inventory = fetch_history_inventory()
        recent = {s for s, r in inventory.items() if since <= r["공포일자"] <= today}
        history_only = {
            s for s, r in inventory.items()
            if r["현행연혁코드"] == "연혁" and r["공포일자"] < min(since, DAILY_START)
        } - committed_msts()
        baseline = initial_history_only(cache.CACHE_DIR / "laws_initial_history_only.json", history_only, dry_run=dry_run)
        archived = history_only & baseline
        seen = {law["법령일련번호"] for law in all_laws}
        if seen - inventory.keys():
            raise RuntimeError(f"Current laws absent from lsHistory: {sorted(seen - inventory.keys())}")
        # A title search can return much older spellings of a published law.
        # Discover siblings only for unseen titles. The detail ID and Git
        # version check below decide whether each issuance is safe to append.
        titles = {s: normalize_history_law_name(r["법령명한글"]) for s, r in inventory.items()}
        published_titles = {titles[s] for s in committed_msts() & inventory.keys()}
        review = {s for s in archived if titles[s] in published_titles}
        if backfill_discovered_history:
            new_titles = {titles[s] for s in inventory.keys() - archived - committed_msts()} - published_titles
            archived = {s for s in archived if titles[s] not in new_titles}
        required = inventory.keys() - archived
        all_laws = [inventory[s] for s in required - committed_msts()]
        cache_review = set()
        if not dry_run and not law_type_filter:
            cache_review = _restore_recent_cache({
                s: inventory[s] for s in recent & committed_msts() if inventory[s]["공포일자"] >= fallback_since
            }, fallback_since)
        logger.info("Law inventory: listed=%d archived=%d selected=%d", len(inventory), len(archived), len(all_laws))

    # lsHistory augmentation: lawSearch.do omits 타법개정 MSTs (whose 제개정구분 is
    # empty on the server), so for each law surfaced by the search, refresh its
    # amendment history from lsHistory and pick up any sibling MSTs that fall in
    # the [since, today] window. When a newly surfaced law reveals older history
    # whose commit is absent, backfill those MSTs too; otherwise window-bounded
    # daily updates can permanently miss historical entries discovered late.
    if augment_history and not check_full_list:
        seen_msts = {law.get("법령일련번호", "") for law in all_laws}
        unique_names = {law.get("법령명한글", "") for law in all_laws if law.get("법령명한글")}
        added = 0
        backfilled = 0
        history_errors = 0
        history_names = sorted(unique_names)
        for index, name in enumerate(history_names, 1):
            if index == 1 or index % 5 == 0:
                logger.info(
                    "lsHistory augmentation progress: %s/%s laws (errors=%s)",
                    index,
                    len(history_names),
                    history_errors,
                )
            try:
                history = get_law_history(name, refresh=True)
            except Exception as e:
                logger.warning(f"lsHistory refresh failed for {name}: {e}")
                history_errors += 1
                continue
            for entry in history:
                mst = entry.get("법령일련번호", "")
                prom = entry.get("공포일자", "")
                if not mst or mst in seen_msts:
                    continue
                in_window = since <= prom <= today
                backfill_missing = (
                    backfill_discovered_history
                    and not in_window
                    and mst not in committed_msts()
                )
                if not in_window and not backfill_missing:
                    continue
                all_laws.append({
                    "법령일련번호": mst,
                    "법령명한글": entry.get("법령명한글", ""),
                    "제개정구분명": entry.get("제개정구분명", ""),
                    "공포일자": prom,
                    "공포번호": entry.get("공포번호", ""),
                    "시행일자": entry.get("시행일자", ""),
                })
                seen_msts.add(mst)
                if backfill_missing:
                    backfilled += 1
                else:
                    added += 1
        logger.info(
            f"lsHistory augmentation: +{added} window MSTs, +{backfilled} backfill MSTs "
            f"from {len(unique_names)} laws "
            f"(errors={history_errors})"
        )

    if backfill_missing_from_cache:
        seen_msts = {law.get("법령일련번호", "") for law in all_laws}
        backfilled = _append_missing_cache_history_msts(
            all_laws,
            seen_msts,
            recent_days=cache_backfill_recent_days,
        )
        logger.info(
            f"cache history backfill: +{backfilled} valid-detail MSTs absent from Git"
        )

    # Checkpoints are only a cursor for the search window. Commit existence
    # must come from Git so a freshly cloned/generated result repo converges
    # even if the local checkpoint is stale or ahead.
    new_laws = [law for law in all_laws if law["법령일련번호"]]
    joint_details = {}
    if check_full_list:
        for law in new_laws:
            mst = law["법령일련번호"]
            listed = inventory.get(mst)
            if listed and ("," in listed["공포번호"] or "," in listed["법령구분"]):
                joint_details[mst] = _listed_detail(listed, live=not dry_run)

    def sort_key(law: dict):
        mst = law["법령일련번호"]
        primary = joint_details[mst]["metadata"] if mst in joint_details else law
        return entry_sort_key(law.get("공포일자", ""), law.get("법령명한글", ""), primary.get("공포번호", ""), mst)

    new_laws.sort(key=sort_key)

    logger.info(f"Found {len(all_laws)} results, {len(new_laws)} commit candidates")

    paths_by_id = None
    if check_full_list:
        # Include cached recoveries. Scan the published paths once instead
        # of reading the entire law tree twice per recovered law.
        candidates = {law["법령일련번호"] for law in new_laws}
        required.update(candidates)
        archived.difference_update(candidates)
        if candidates - committed_msts():
            paths_by_id = {
                identity: str(path.relative_to(KR_DIR.parent))
                for path in KR_DIR.rglob("*.md")
                if (identity := _markdown_law_id(path))
            }

    committed = 0
    errors = 0
    for i, law in enumerate(new_laws, 1):
        mst = law["법령일련번호"]
        name = law.get("법령명한글", "")

        file_path = None
        try:
            # A matching MST commit is immutable. Check before resolving paths or
            # rewriting Markdown so duplicate search results cannot leave dirty,
            # uncommitted files behind.
            if not dry_run and mst in committed_msts():
                clear_failed(mst)
                logger.info(
                    "  [%s/%s] Commit already exists for MST=%s, skipping",
                    i,
                    len(new_laws),
                    mst,
                )
                continue

            listed = inventory.get(mst) if check_full_list else None
            detail = joint_details.get(mst)
            if not detail:
                detail = _listed_detail(listed, live=not dry_run) if listed else get_law_detail(mst)
            meta = detail["metadata"]
            law_type = meta.get("법령구분", "")

            if law_type_filter and law_type_filter != law_type:
                continue

            fetched_name = meta.get("법령명한글", name)
            law_id = meta.get("법령ID", "")
            meta["제개정구분"] = law.get("제개정구분명", meta.get("제개정구분", ""))
            if not meta.get("공포번호"):
                meta["공포번호"] = law.get("공포번호", "")
            content = None
            if not dry_run and law_id:
                existing = (paths_by_id.get(law_id) if paths_by_id is not None
                            else _find_existing_path_for_law_id(fetched_name, law_type, law_id))
                if existing:
                    require_monotonic_revision(existing, meta, mst)
                if listed:
                    content = law_to_markdown(detail)
                    cache.put_verified_detail(mst, law_id, detail["raw_xml"])
                    retain_history_entry(listed)
            file_path, extra_commit_paths = _resolve_write_path_for_law(
                fetched_name,
                law_type,
                law_id,
                dry_run=dry_run,
                paths_by_id=paths_by_id,
            )
            abs_path = KR_DIR.parent / file_path

            prom_date = format_date(meta.get("공포일자", ""))

            if dry_run:
                logger.info(f"  [{i}/{len(new_laws)}] [DRY-RUN] MST={mst} {prom_date} {fetched_name} -> {file_path}")
                continue

            if content is None:
                content = law_to_markdown(detail)
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            abs_path.write_text(content, encoding="utf-8")

            commit_msg = build_commit_msg(fetched_name, law_type, mst, meta)
            if not prom_date or len(prom_date) != 10:
                prom_date = "2000-01-01"

            result = commit_law(
                file_path,
                commit_msg,
                prom_date,
                mst,
                skip_dedup=True,
                extra_paths=extra_commit_paths,
            )
            if result:
                if paths_by_id is not None and law_id:
                    paths_by_id[law_id] = file_path
                committed_msts().add(mst)
                clear_failed(mst)
                mark_processed(mst)
                committed += 1
                logger.info(f"  [{i}/{len(new_laws)}] Committed MST={mst} {prom_date} {fetched_name}")

        except RebuildRequired:
            raise
        except ValueError as e:  # empty body (P1)
            from .failures import log_failure, mark_failed, mark_failed_and_quarantine
            log_failure("update", str(mst), name, e)
            if file_path is not None:
                mark_failed_and_quarantine(
                    mst=str(mst), reason="empty_body", detail=str(e),
                    path=KR_DIR.parent / file_path,
                    step="update", law_name=name,
                )
            else:
                mark_failed(mst=str(mst), reason="empty_body", detail=str(e),
                            step="update", law_name=name)
            errors += 1
        except Exception as e:  # all other failures (P3)
            from .failures import log_failure, classify, mark_failed
            log_failure("update", str(mst), name, e)
            mark_failed(mst=str(mst), reason=classify(e), detail=str(e),
                        step="update", law_name=name)
            errors += 1

        if i % 50 == 0:
            logger.info(f"Progress: {i}/{len(new_laws)} (committed={committed}, errors={errors})")

    if check_full_list and not dry_run and not law_type_filter:
        published = _committed_msts()
        missing = required - published
        report_revision_coverage("Law revision", {
            "listed": len(inventory), "recent": len(recent), "archived": len(archived),
            "review": report_rebuild_review("Law", {
                "Archived revisions with a published title": review & archived,
                "Published revisions with unconfirmed cache content": cache_review,
            }),
            "required": len(required), "covered": len(required & published),
            "committed": committed, "errors": errors, "missing": len(missing),
        })
        if missing or errors:
            raise RuntimeError(f"Law update failed: errors={errors}, missing from HEAD={sorted(missing)}")
    if not dry_run:
        set_last_update(format_date(today))

    logger.info(f"Update done: committed={committed}, errors={errors}")
    return committed


def main():
    parser = argparse.ArgumentParser(description="Incremental law updater")
    parser.add_argument("--check-full-list", action="store_true",
                        help="Include pending laws and late filings from the complete lsHistory inventory")
    parser.add_argument("--days", type=int, default=14, help="Look back N days (default: 14)")
    parser.add_argument("--law-type", help="Filter by 법령구분 (e.g., 법률)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--max-pages",
        type=int,
        default=50,
        help=(
            "Abort if pagination exceeds N pages (100 items/page). "
            "Default 50 = 5000 items, sized for daily cron. "
            "Raise for backfill (e.g. --days 3650 --max-pages 500)."
        ),
    )
    parser.add_argument(
        "--no-augment-history",
        action="store_true",
        help=(
            "Disable the lsHistory augmentation pass that catches 타법개정 MSTs "
            "missed by lawSearch.do. Only use when troubleshooting — default on."
        ),
    )
    parser.add_argument(
        "--no-backfill-discovered-history",
        action="store_true",
        help=(
            "Do not import older missing MSTs discovered while refreshing histories "
            "for laws in the update window. Default on to prevent historical gaps."
        ),
    )
    parser.add_argument(
        "--backfill-missing-from-cache",
        action="store_true",
        help=(
            "Audit cached history against Git and import every missing MST that "
            "can be appended in revision order. An older missing MST requires a full rebuild."
        ),
    )
    parser.add_argument(
        "--cache-backfill-recent-days",
        type=int,
        default=DEFAULT_RECENT_DAYS,
        help=(
            "Recent-days window used only for cache-backfill audit reporting "
            f"(default: {DEFAULT_RECENT_DAYS})."
        ),
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    try:
        committed = update(
            days=args.days,
            law_type_filter=args.law_type,
            dry_run=args.dry_run,
            max_pages=args.max_pages,
            augment_history=not args.no_augment_history,
            backfill_discovered_history=not args.no_backfill_discovered_history,
            backfill_missing_from_cache=args.backfill_missing_from_cache,
            cache_backfill_recent_days=args.cache_backfill_recent_days,
            check_full_list=args.check_full_list,
        )
    except RebuildRequired as exc:
        raise SystemExit(str(exc)) from exc

    if not args.dry_run:
        from .generate_metadata import save as save_metadata
        save_metadata()

    logger.info(f"Update complete: {committed} laws committed")


if __name__ == "__main__":
    main()
