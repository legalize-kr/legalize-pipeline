"""Current API selection, separate from publication-ordered revision history."""

import json
import logging
import os
import subprocess
from collections.abc import Callable, Set
from datetime import date, datetime
from itertools import chain, pairwise
from pathlib import Path
from zoneinfo import ZoneInfo

from core.atomic_io import atomic_write_bytes, atomic_write_text

from . import cache
from .api_client import SourceChanged, detail_workers
from .converter import admrule_identity, format_date, get_admrule_path, has_current_content, is_repeal_revision, reset_path_registry, xml_to_markdown

SNAPSHOT_NAME = "current_snapshot.json"
logger = logging.getLogger(__name__)


def current_rechecks(entries: list[dict], published: Set[str] | None, failed: Set[str] | None) -> set[str]:
    """Retry published current details where an alternate serial can be verified."""
    if not failed or not published:
        return set()
    return {row["행정규칙일련번호"] for row in entries
            if row.get("현행연혁구분") == "현행" and row.get("행정규칙일련번호") in failed
            and row["행정규칙일련번호"] in published and not _listed_repeal(row)}


def write_current_snapshot(entries: list[dict], history_entries: list[dict] | None = None, *,
                           repo: Path | None = None, workers: int = 1, verify_current: bool = False,
                           published_serials: Set[str] | None = None, unresolved_history: list[dict] | None = None,
                           recheck_serials: Set[str] = frozenset(),
                           read_full_history: Callable[[], list[dict]] | None = None) -> dict:
    """Publish a complete source selection only after all selected XML is available."""
    from .api_client import NoResultError, get_admrule_detail
    from .import_admrules import _current_documents, metadata_from_raw

    observed_on = datetime.now(ZoneInfo("Asia/Seoul")).date()
    previous = load_current_snapshot()
    rules = {}
    selected_dates = {}
    # The detail service can lead the inventory on successive runs.
    changed_metadata = {row["id"] for row in (previous or {}).get("conflicts", [])
                        if row.get("reason") in {"reissued_current_revision", "restored_current_revision",
                                                 "listed_detail_unavailable"}}
    seen = set()
    excluded = []
    conflicts = []
    grouped = {}
    for entry in entries:
        if entry.get("현행연혁구분") != "현행":
            continue
        identity, serial = entry.get("행정규칙ID", ""), entry.get("행정규칙일련번호", "")
        if not identity or not serial or not serial.isascii() or not serial.isdecimal():
            raise RuntimeError(f"Invalid or duplicate current rule identity: {identity}")
        candidates = grouped.setdefault(identity, {})
        if serial in candidates:
            raise RuntimeError(f"Invalid or duplicate current rule identity: {identity}")
        candidates[serial] = entry

    for identity, candidates in grouped.items():
        seen.add(identity)
        if len(candidates) > 1:
            current = []
            for serial in candidates:
                raw = get_admrule_detail(serial, refresh=True, listing=candidates[serial])
                metadata = metadata_from_raw(raw)
                if admrule_identity(metadata) != identity or metadata["행정규칙일련번호"] != serial:
                    raise SourceChanged(f"Current admrule identity mismatch: {identity}/{serial}")
                status = metadata.get("현행여부")
                if status not in {"Y", "N"}:
                    raise RuntimeError(f"Unknown current admrule status: {identity}/{serial}")
                if status == "Y":
                    current.append(serial)
            if len(current) != 1:
                raise SourceChanged(f"Ambiguous current admrule identity: {identity}: current={current}")
            serial = current[0]
            conflicts.append({"id": identity, "serial": serial, "reason": "duplicate_current_list_identity",
                              "candidate_serials": sorted(candidates)})
            logger.warning("Current list repeats admrule %s across %s revisions; live detail selects %s",
                           identity, len(candidates), serial)
        else:
            serial = next(iter(candidates))
        entry = candidates[serial]
        if _listed_repeal(entry):
            excluded.append({"id": identity, "serial": serial, "reason": "repeal"})
            continue
        raw = cache.get_detail(serial)
        if not raw:
            raise SourceChanged(f"Missing current admrule detail: {identity}/{serial}")
        metadata = metadata_from_raw(raw)
        if admrule_identity(metadata) != identity or metadata["행정규칙일련번호"] != serial:
            raw = get_admrule_detail(serial, refresh=True, listing=entry)
            metadata = metadata_from_raw(raw)
            if admrule_identity(metadata) != identity or metadata["행정규칙일련번호"] != serial:
                raise SourceChanged(f"Current admrule identity mismatch: {identity}/{serial}")
        if serial in recheck_serials or any(
            entry.get(key) and str(entry[key]).strip() != metadata[key].strip()
            for key in ("행정규칙명", "발령번호", "발령일자", "시행일자")
        ):
            changed_metadata.add(identity)
        rules[identity] = serial
        selected_dates[identity] = _source_date(metadata, "발령일자")

    # Review newer revisions even when the current list already contains this ID.
    later = {}

    def consider_later(identity: str, entry: dict) -> None:
        selected_on = selected_dates.get(identity)
        serial = str(entry.get("행정규칙일련번호", ""))
        if (selected_on and serial.isascii() and serial.isdecimal()
                and serial not in grouped[identity]
                and _is_later_revision(entry, selected_on, observed_on)):
            later.setdefault(identity, set()).add(serial)

    paths = {}
    if repo is not None:
        for identity, path, metadata in _current_documents(repo):
            paths[identity] = path
            consider_later(identity, metadata)

    # A missing search row is not proof of repeal. Recheck candidate details.
    latest = {}
    if history_entries is None:
        candidates = (metadata_from_raw(cache.get_detail(serial)) for serial in cache.list_cached_serials())
    else:
        candidates = history_entries
        if previous:
            # A failed read may already have refreshed the serial under a
            # different ID. Retain the last accepted identity across retries.
            recheck = {(identity, serial) for identity, serial in previous["rules"].items()
                       if serial != rules.get(identity)}
            recheck.update((entry["id"], entry["serial"]) for entry in previous.get("excluded", [])
                           if entry.get("reason") == "live_detail_no_result")
            candidates = candidates + [{**metadata_from_raw(raw), "행정규칙ID": identity}
                                       for identity, serial in recheck if (raw := cache.get_detail(serial))]
        else:
            listed = {entry.get("행정규칙일련번호") for entry in history_entries}
            candidates = candidates + [metadata_from_raw(cache.get_detail(serial))
                                       for serial in cache.list_cached_serials() if serial not in listed]
    for entry in candidates:
        identity = admrule_identity(entry)
        serial = entry.get("행정규칙일련번호", "")
        if not identity or not serial:
            continue
        if identity in seen:
            consider_later(identity, entry)
            continue
        key = (str(entry.get("발령일자", "")).replace("-", "").replace(".", ""), int(serial))
        if identity not in latest or key > latest[identity][0]:
            latest[identity] = (key, serial)

    # nw=1 can still label an activated issue as historical, even when it
    # has no listed predecessor. The daily issue window may miss it entirely.
    delayed = {}
    unlisted = {}
    absent = {(identity, serial) for identity, (_, serial) in latest.items()}
    for entry in entries:
        identity = entry.get("행정규칙ID")
        if not identity or entry.get("현행연혁구분") != "연혁" or _listed_repeal(entry):
            continue
        issued = _source_date(entry, "발령일자")
        effective = _source_date(entry, "시행일자")
        serial = entry.get("행정규칙일련번호", "")
        if not (serial.isascii() and serial.isdecimal() and issued and effective):
            continue
        if issued > observed_on or effective > observed_on:
            # A cached Y alone cannot promote an upcoming history row.
            absent.discard((identity, serial))
            continue
        if identity not in seen:
            unlisted[identity, serial] = entry
            continue
        if identity not in rules or serial in grouped[identity]:
            continue
        listed_effective = _source_date(grouped[identity][rules[identity]], "시행일자")
        if (selected_dates[identity] and selected_dates[identity] <= observed_on
                and listed_effective and listed_effective < effective):
            later.setdefault(identity, set()).add(serial)
            delayed.setdefault(identity, {})[serial] = entry

    # nw=1 can list a repeal outside the daily issue window alongside its predecessor.
    repeals = {}
    for entry in chain(entries, history_entries or ()):
        identity = entry.get("행정규칙ID")
        selected_on = selected_dates.get(identity)
        if not selected_on or not _listed_repeal(entry):
            continue
        serial = entry.get("행정규칙일련번호", "")
        issued = _source_date(entry, "발령일자")
        effective = _source_date(entry, "시행일자")
        if (serial.isascii() and serial.isdecimal() and serial not in grouped[identity]
                and issued and selected_on < issued <= observed_on
                and effective and effective <= observed_on):
            later.setdefault(identity, set()).add(serial)
            repeals.setdefault(identity, {})[serial] = (issued, effective)

    for identity, serials in sorted(later.items()):
        listed_serial = rules[identity]
        selected = _resolve_later_revisions(
            identity, grouped[identity][listed_serial], serials, selected_dates[identity], observed_on, excluded,
            single_listing=len(grouped[identity]) == 1, repeals=repeals.get(identity, {}),
            delayed=delayed.get(identity, {}),
        )
        if selected is None:
            del rules[identity]
            continue
        rules[identity] = selected
        if selected != listed_serial:
            conflicts.append({"id": identity, "serial": rules[identity], "listed_serial": listed_serial,
                              "reason": "older_current_list_revision"})
            logger.warning("Current list selects older admrule %s/%s; live detail confirms %s",
                           identity, listed_serial, rules[identity])
    if not rules:
        raise RuntimeError("Empty current admrule selection")

    supplemental = []
    for identity, serial in sorted(absent | unlisted.keys()):
        activation = unlisted.get((identity, serial))
        if not activation:
            raw = cache.get_detail(serial)
            if not raw:
                continue
            metadata = metadata_from_raw(raw)
            if admrule_identity(metadata) == identity and (metadata.get("현행여부") != "Y" or is_repeal_revision(metadata)):
                continue
        try:
            raw = _activation_detail(activation) if activation else get_admrule_detail(serial, refresh=True)
        except NoResultError:
            excluded.append({"id": identity, "serial": serial, "reason": "live_detail_no_result"})
            logger.warning("Current list omits admrule %s/%s and live detail has no result. The pipeline preserves cached history.", identity, serial)
            continue
        metadata = metadata_from_raw(raw)
        live_identity = admrule_identity(metadata)
        if live_identity != identity and metadata["행정규칙일련번호"] == serial:
            selected = rules.get(live_identity)
            status = metadata.get("현행여부")
            if selected and (status == "Y" and selected == serial or status == "N" and selected != serial):
                excluded.append({"id": identity, "serial": serial, "reason": "live_detail_identity_reassigned",
                                 "live_id": live_identity})
                continue
        if live_identity != identity or metadata["행정규칙일련번호"] != serial:
            raise SourceChanged(f"Supplemental admrule identity mismatch: {identity}/{serial}")
        if metadata.get("현행여부") == "Y" and not is_repeal_revision(metadata):
            if identity in rules:
                raise SourceChanged(f"Ambiguous supplemental admrule: {identity}")
            rules[identity] = serial
            supplemental.append({"id": identity, "serial": serial, "reason": "live_detail_current_but_absent_from_current_list"})
        else:
            excluded.append({"id": identity, "serial": serial, "reason": "live_detail_non_current"})
    # A daily date window cannot establish that an older issue has disappeared.
    missing = {item["serial"] for item in excluded if item["reason"] == "live_detail_no_result"}
    if missing:
        listed = {row["행정규칙일련번호"] for row in entries}
        listed.update(row["행정규칙일련번호"] for row in history_entries or [])
        if read_full_history and missing.isdisjoint(listed):
            history = read_full_history()
            if not history:
                raise SourceChanged("Empty admrule history during withdrawal check")
            listed.update(row["행정규칙일련번호"] for row in history)
        if disputed := missing & listed:
            raise NoResultError(f"Missing live details still listed: {sorted(disputed)}", disputed)
    required = set(previous.get("required_body_ids", [])) & rules.keys() if previous else set()
    refreshed = 0
    if repo is not None:
        checked = later.keys() | {entry["id"] for entry in supplemental}
        refreshed, replacements = _refresh_changed_details(
            rules, repo, paths, required, workers, checked, changed_metadata, verify_current, grouped,
            published_serials or set(), observed_on, history_entries,
        )
        for identity, (serial, reason) in replacements.items():
            if reason == "listed_detail_unavailable":
                conflicts.append({"id": identity, "serial": serial, "reason": reason})
                continue
            conflicts.append({"id": identity, "listed_serial": rules[identity], "serial": serial,
                              "reason": reason})
            rules[identity] = serial
    for identity, serial in rules.items():
        raw, metadata = _selected_detail(identity, serial)
        if metadata.get("현행여부") == "N":
            # The current and history lists can both lag behind the detail service.
            alternative = _confirmed_successor(identity, metadata, observed_on, missing) if repo is not None else None
            if alternative:
                conflicts.append({"id": identity, "serial": alternative, "listed_serial": serial,
                                  "reason": "older_current_list_revision"})
                rules[identity] = serial = alternative
                raw, metadata = _selected_detail(identity, serial)
            else:
                conflicts.append({"id": identity, "serial": serial, "reason": "current_list_detail_disagreement"})
        if has_current_content(raw):
            required.add(identity)
        elif identity in required:
            raise RuntimeError(f"Current admrule body regression: {identity}/{serial}")
    snapshot = {"schema_version": 1, "observed_on": observed_on.isoformat(),
                "rules": rules, "excluded": excluded, "supplemental": supplemental, "conflicts": conflicts,
                "required_body_ids": sorted(required), "refreshed_details": refreshed}
    if unresolved_history is None:
        # A daily window cannot resolve older missing history.
        unresolved_history = [item for item in (previous or {}).get("unresolved_history", [])
                              if cache.get_detail(item["serial"]) is None]
    if unresolved_history:
        snapshot["unresolved_history"] = unresolved_history
    cache.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(cache.CACHE_DIR / SNAPSHOT_NAME, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
    pending = [f"{item['id']}/{item['serial']}" for item in conflicts if item["reason"] == "listed_detail_unavailable"]
    if pending:
        message = "Published admrules retained pending detail retry: " + ", ".join(pending)
        logger.warning(message)
        if summary := os.getenv("GITHUB_STEP_SUMMARY"):
            with Path(summary).open("a", encoding="utf-8") as stream:
                stream.write(message + "\n\n")
    return snapshot


def _source_date(metadata: dict, field: str) -> date | None:
    try:
        return date.fromisoformat(format_date(metadata.get(field, "")))
    except ValueError:
        return None


def _listed_repeal(entry: dict) -> bool:
    return is_repeal_revision({"제개정구분": entry.get("제개정구분명", entry.get("제개정구분", "")),
                               "제개정구분코드": entry.get("제개정구분코드", "")})


def _is_later_issue(metadata: dict, selected_on: date, observed_on: date) -> bool:
    issued = _source_date(metadata, "발령일자")
    return issued is not None and selected_on < issued <= observed_on and not _listed_repeal(metadata)


def _is_later_revision(metadata: dict, selected_on: date, observed_on: date) -> bool:
    effective = _source_date(metadata, "시행일자")
    return _is_later_issue(metadata, selected_on, observed_on) and (effective is None or effective <= observed_on)


def _activation_detail(entry: dict) -> bytes:
    """Check an inventory activation before replacing the cached issuance."""
    from .api_client import _detail_response, _matches_issuance, current_detail_by_id
    from .import_admrules import metadata_from_raw

    identity, serial = entry["행정규칙ID"], entry["행정규칙일련번호"]
    raw, root = _detail_response("ID", serial)
    status = root.findtext(".//현행여부")
    if (root.findtext(".//행정규칙ID") != identity or root.findtext(".//행정규칙일련번호") != serial
            or status not in {"Y", "N"} or b"\0" in raw or not _matches_issuance(root, entry)
            or is_repeal_revision(metadata_from_raw(raw))):
        raise SourceChanged(f"Admrule activation differs from listing: {identity}/{serial}")
    if status == "Y" and current_detail_by_id(identity) != raw:
        raise SourceChanged(f"Unconfirmed admrule activation: {identity}/{serial}")
    cache.put_detail(serial, raw)
    return raw


def _resolve_later_revisions(identity: str, listing: dict, candidates: set[str], selected_on: date,
                             observed_on: date, excluded: list[dict], *, single_listing: bool,
                             repeals: dict[str, tuple[date, date]], delayed: dict[str, dict]) -> str | None:
    from .api_client import NoResultError, get_admrule_detail
    from .import_admrules import metadata_from_raw

    listed = listing["행정규칙일련번호"]
    current = []
    unavailable = 0
    for serial in [listed, *sorted(candidates)]:
        try:
            if serial in delayed:
                raw = _activation_detail(delayed[serial])
            else:
                raw = get_admrule_detail(serial, refresh=True, listing=listing if serial == listed else None)
        except NoResultError:
            if serial == listed or serial in repeals:
                raise
            unavailable += 1
            excluded.append({"id": identity, "serial": serial, "reason": "live_detail_no_result"})
            logger.warning("Newer admrule %s/%s has no live detail; retaining cached history", identity, serial)
            continue
        metadata = metadata_from_raw(raw)
        if admrule_identity(metadata) != identity or metadata["행정규칙일련번호"] != serial:
            raise SourceChanged(f"Current admrule identity mismatch: {identity}/{serial}")
        status = metadata.get("현행여부")
        if status not in {"Y", "N"}:
            raise SourceChanged(f"Current admrule revision conflict: {identity}/{serial}: unknown live status")
        if serial == listed and is_repeal_revision(metadata):
            raise SourceChanged(f"Current admrule revision conflict: {identity}/{serial}: listed detail is a repeal")
        if serial == listed and (repeals or delayed) and _source_date(metadata, "발령일자") != selected_on:
            raise SourceChanged(f"Current admrule issue date changed: {identity}/{serial}")
        if serial == listed and delayed and any(
            _source_date(metadata, key) != _source_date(listing, key) for key in ("발령일자", "시행일자")
        ):
            raise SourceChanged(f"Current admrule dates differ from listing: {identity}/{serial}")
        if serial in delayed:
            if status == "Y":
                current.append(serial)
            continue
        if serial in repeals:
            dates = (_source_date(metadata, "발령일자"), _source_date(metadata, "시행일자"))
            if not is_repeal_revision(metadata) or dates != repeals[serial]:
                raise SourceChanged(f"Admrule repeal differs from listing: {identity}/{serial}")
            # The listing was checked first. Keep a live Y or fail on competing revisions.
            if single_listing and len(candidates) == 1 and not current and status == "N":
                excluded.append({"id": identity, "serial": serial, "listed_serial": listed, "reason": "repeal"})
                return None
        if status == "Y" and (serial == listed or _is_later_revision(metadata, selected_on, observed_on)):
            current.append(serial)
    # Withdrawn XML on a persistent runner cannot veto the sole live listing.
    # An available later detail marked N is still a competing observation.
    if single_listing and not current and unavailable == len(candidates):
        logger.warning("Sole current listing %s/%s has detail N; all newer details returned no result",
                       identity, listed)
        return listed
    if len(current) != 1:
        raise SourceChanged(f"Current admrule revision conflict: {identity}: listed={listed}, live current={current}")
    return current[0]


def _confirmed_successor(identity: str, listed: dict, observed_on: date, missing: set[str]) -> str | None:
    """An unlisted successor needs independent, identical ID and LID responses."""
    from .api_client import _live_detail, current_detail_by_id
    from .import_admrules import metadata_from_raw

    raw = current_detail_by_id(identity)
    if raw is None:
        return None
    meta = metadata_from_raw(raw)
    serial = meta["행정규칙일련번호"]
    issued = _source_date(listed, "발령일자")
    effective = _source_date(meta, "시행일자")
    cached = cache.get_detail(serial)
    if (serial in missing or b"\0" in raw or not issued or not effective
            or (cached and metadata_from_raw(cached)["행정규칙ID"] != identity)
            or not _is_later_issue(meta, issued, observed_on)
            or _live_detail(serial, expected_id=identity) != raw):
        raise SourceChanged(f"Unconfirmed current admrule successor: {identity}/{serial}")
    if effective > observed_on:
        # LID can flag a future issue Y before the current list switches.
        logger.warning("Both lookups confirm admrule %s/%s effective %s. Keeping listed revision %s.",
                       identity, serial, effective, listed["행정규칙일련번호"])
        return None
    cache.put_detail(serial, raw)
    logger.warning("Both detail lookups confirm unlisted current admrule %s/%s", identity, serial)
    return serial


def _matched_generation(prior: bytes, current: bytes, listed_date: date, observed_on: date,
                        *, was_current: bool = False) -> date | None:
    """Date of the prior XML if only the status and its generation date changed."""
    from xml.etree import ElementTree

    from .detail_xml import parse_detail

    def generated(raw: bytes, flag: str) -> date | None:
        try:
            info = parse_detail(raw).find("행정규칙기본정보")
        except (ElementTree.ParseError, LookupError, ValueError):
            return None
        if (info is None or info.findtext("현행여부") != flag
                or len(info.findall("현행여부")) != 1 or len(info.findall("생성일자")) != 1):
            return None
        try:
            return datetime.strptime(info.findtext("생성일자", ""), "%Y%m%d").date()
        except ValueError:
            return None

    before, after = generated(prior, "Y" if was_current else "N"), generated(current, "Y")
    if not before or not after or not max(before, listed_date) < after <= observed_on:
        return None
    if was_current and before >= listed_date:
        return None
    # Only the live response is stored. The comparison cannot normalize article text.
    expected = prior
    if not was_current:
        expected = prior.replace("<현행여부>N</현행여부>".encode(), "<현행여부>Y</현행여부>".encode(), 1)
    expected = expected.replace(f"<생성일자>{before:%Y%m%d}</생성일자>".encode(),
                                f"<생성일자>{after:%Y%m%d}</생성일자>".encode(), 1)
    return before if expected == current else None


def _still_missing(serial: str) -> bool:
    """Probe a historical serial twice without replacing its cached XML."""
    from .api_client import BACKOFF_BASE_SECONDS, NoResultError, _detail_response, sleep

    for attempt in range(2):
        if attempt:
            sleep(BACKOFF_BASE_SECONDS)
        try:
            _detail_response("ID", serial)
        except NoResultError:
            continue
        return False
    return True


def _joint_issuance_matches(row: dict, earlier: dict, raw: bytes) -> bool:
    """A former ministry name in a joint list must agree with the original notice heading."""
    from .api_client import _matches_issuance
    from .detail_xml import parse_detail

    root = parse_detail(raw)
    agencies = [s.strip() for s in row.get("소관부처명", "").split(",")]
    labels = [s.strip() for s in row.get("행정규칙종류", "").split(",")]
    kind = earlier["행정규칙종류"]
    if (len(agencies) < 2 or len(set(agencies)) != len(agencies) or len(labels) != len(agencies)
            or any(not s.endswith(kind) or not s.removesuffix(kind).strip() for s in labels)
            or not _matches_issuance(root, row)):
        return False
    heading = root.findtext("개정문/개정문내용", "").strip().partition("\n")[0].strip()
    issuer = labels[0].removesuffix(kind)
    return heading == f"\u2299{issuer} {kind} 제{earlier['발령번호']}호"


def _confirmed_intervening_issues(listing: dict, raw: bytes, cached_on: date, published: Set[str]) -> bool:
    """A cached Y can predate the entire interval in which the issue was historical."""
    from .api_client import search_admrules
    from .detail_xml import parse_detail
    from .import_admrules import metadata_from_raw

    def history(title: str) -> list[dict]:
        result = search_admrules(query=title, history=True)
        if result["totalCnt"] != len(result["admrules"]):
            return []
        return [row for row in result["admrules"] if row.get("행정규칙ID") == listing["행정규칙ID"]]

    earlier = metadata_from_raw(raw)
    rows = history(listing["행정규칙명"])
    kind = listing.get("행정규칙종류")
    earlier_kind = kind
    renamed = listing["행정규칙명"] != earlier["행정규칙명"]
    if renamed:
        # A ministry rename can update the type prefix and the two inventory dates separately.
        prefix, _, title = earlier["행정규칙명"].partition(") ")
        agency = listing["소관부처명"]
        if (not prefix.startswith("(") or not prefix[1:].strip() or not title.strip()
                or listing["행정규칙명"] != f"({agency}) {title}" or kind != agency + earlier["행정규칙종류"]
                or not rows or rows != history(earlier["행정규칙명"])):
            return False
        earlier_kind = prefix[1:] + earlier["행정규칙종류"]
    first = _source_date(earlier, "발령일자")
    if not first or not kind or sum(row.get("현행연혁구분") == "현행" for row in rows) != 1:
        return False
    if any(not _source_date(row, "발령일자") for row in rows):
        return False
    rows = sorted((row for row in rows if _source_date(row, "발령일자") >= first),
                  key=lambda row: _source_date(row, "발령일자"))
    if len(rows) < 2 or (renamed and len(rows) != 2) or rows[-1].get("생성일자") != listing["생성일자"]:
        return False
    joint = "," in rows[0].get("소관부처명", "")
    if joint:
        if (renamed or len(rows) != 2 or kind != listing["소관부처명"] + earlier["행정규칙종류"]
                or not _joint_issuance_matches(rows[0], earlier, raw)):
            return False
        # Only the first agency and issue number are present in the detail.
        earlier = {**earlier, "소관부처명": rows[0]["소관부처명"], "발령번호": rows[0]["발령번호"]}
        earlier_kind = rows[0]["행정규칙종류"]
    fields = ("행정규칙일련번호", "행정규칙명", "소관부처명", "발령번호", "발령일자", "시행일자", "제개정구분코드")
    for row, issue, expected_kind in ((rows[0], earlier, earlier_kind), (rows[-1], listing, kind)):
        if row.get("행정규칙종류") != expected_kind or any(row.get(k) != issue[k] for k in fields):
            return False
    if rows[-1].get("현행연혁구분") != "현행" or any(row.get("현행연혁구분") != "연혁" for row in rows[:-1]):
        return False
    if not renamed and not joint and len(rows) == 2:
        return rows[0].get("생성일자") == listing["생성일자"]

    # Require a continuous sequence of published issuances. A missing current
    # serial alone cannot justify skipping a still available intermediate one.
    if cached_on >= _source_date(rows[1], "발령일자"):
        return False
    for previous, row in pairwise(rows):
        issued = _source_date(row, "발령일자")
        transition, updated = _source_date(previous, "생성일자"), _source_date(row, "생성일자")
        effective, before = _source_date(row, "시행일자"), _source_date(previous, "시행일자")
        if (not transition or not updated or not issued <= transition <= updated
                or not before or not effective or before >= effective
                or _source_date(previous, "발령일자") >= issued
                or not row.get("행정규칙일련번호", "").isdecimal()
                or int(previous["행정규칙일련번호"]) >= int(row["행정규칙일련번호"])):
            return False
    for previous, row in pairwise(rows[:-1]):
        serial = row["행정규칙일련번호"]
        raw = cache.get_detail(serial) if serial in published else None
        if not raw or b"\0" in raw or not has_current_content(raw):
            return False
        meta = metadata_from_raw(raw)
        if (meta["현행여부"] != "Y" or is_repeal_revision(meta) or meta["행정규칙ID"] != listing["행정규칙ID"]
                or meta["행정규칙종류"] != earlier["행정규칙종류"] or row.get("행정규칙종류") != kind
                or any(not meta[k] or row.get(k) != meta[k] for k in fields)
                or any(meta[k] != listing[k] for k in ("행정규칙명", "소관부처명"))
                or parse_detail(raw).findtext("행정규칙기본정보/생성일자") != previous["생성일자"]):
            return False
    return all(_still_missing(row["행정규칙일련번호"]) for row in rows[1:-1])


def _confirmed_replacement(listing: dict, replacement: bytes, observed_on: date,
                           published: Set[str]) -> tuple[str, str] | None:
    """Confirm a reissue or the live restoration of a previously published issue."""
    from .api_client import NoResultError, _detail_response, _live_detail
    from .detail_xml import parse_detail
    from .import_admrules import metadata_from_raw

    identity, listed = listing["행정규칙ID"], listing["행정규칙일련번호"]
    original, old = _selected_detail(identity, listed, body_required=True)
    new = metadata_from_raw(replacement)
    serial = new["행정규칙일련번호"]
    if (b"\0" in original or b"\0" in replacement or int(serial) == int(listed)
            or old.get("현행여부") != "Y" or is_repeal_revision(new)
            or old["행정규칙종류"] != new["행정규칙종류"]):
        return None
    earlier = int(serial) < int(listed)
    for key in ("행정규칙ID", "행정규칙명", "소관부처명", "발령번호", "발령일자", "시행일자", "제개정구분코드"):
        value = listing.get(key, "").strip()
        if not value or value != old[key].strip() or not new[key].strip():
            return None
        if (not earlier or key in {"행정규칙ID", "소관부처명"}) and value != new[key].strip():
            return None
    for key in ("발령일자", "시행일자"):
        day, previous = _source_date(new, key), _source_date(old, key)
        if not day or not previous or day > observed_on or (earlier and not day < previous <= observed_on):
            return None
    cached = cache.get_detail(serial)
    if earlier:
        generated = _source_date(listing, "생성일자")
        if (serial not in published or not cached or not generated or not old["행정규칙종류"]
                or parse_detail(original).findtext("행정규칙기본정보/생성일자") != listing["생성일자"]):
            return None
        originals = list(cache.superseded_details(serial)) if cached == replacement else [cached]
        renamed = listing["행정규칙명"] != new["행정규칙명"]
        if renamed or not any(_matched_generation(raw, replacement, generated, observed_on) for raw in originals):
            dates = (_matched_generation(raw, replacement, generated, observed_on, was_current=True) for raw in originals)
            cached_on = min((day for day in dates if day), default=None)
            if not cached_on or not _confirmed_intervening_issues(listing, replacement, cached_on, published):
                return None
    elif cached is not None and cached != replacement:
        return None
    try:
        if _live_detail(serial, expected_id=identity) != replacement:
            return None
        if earlier and _detail_response("LM", new["행정규칙명"])[0] != replacement:
            return None
    except NoResultError:
        # The failed listing stays the retry target, never the name or the alternate.
        return None
    if earlier and cached != replacement:
        cache.preserve_superseded(serial, cached)
    cache.put_detail(serial, replacement)
    if earlier:
        logger.warning("Verified restored admrule %s/%s while the list still selects %s.", identity, serial, listed)
        return serial, "restored_current_revision"
    logger.warning("Verified reissued admrule %s/%s under serial %s. Keeping both originals.", identity, listed, serial)
    return serial, "reissued_current_revision"


def _unchanged_enactment(listing: dict, path: Path, observed_on: date, history_entries: list[dict] | None) -> bool:
    """Retain only a published, single-issue rule while all detail keys return no match."""
    from .api_client import NoResultError, _detail_response, search_admrules
    from .detail_xml import parse_detail

    raw, meta = _selected_detail(listing["행정규칙ID"], listing["행정규칙일련번호"], body_required=True)
    issued, effective = _source_date(listing, "발령일자"), _source_date(listing, "시행일자")
    generated = _source_date(listing, "생성일자")
    fields = ("행정규칙명", "소관부처명", "발령번호", "발령일자", "시행일자", "제개정구분코드")
    if (meta["현행여부"] != "Y" or meta["제개정구분코드"] != "200401" or listing.get("제개정구분명") != "제정"
            or not meta["행정규칙ID"].isdecimal() or b"\0" in raw
            or not issued or not generated or not issued <= generated <= observed_on
            or not effective or effective > observed_on
            or any(not meta[k] or listing.get(k) != meta[k] for k in fields)
            or not meta["행정규칙종류"] or listing.get("행정규칙종류") != meta["소관부처명"] + meta["행정규칙종류"]
            or parse_detail(raw).findtext("행정규칙기본정보/생성일자") != listing["생성일자"]
            or path.read_bytes() != xml_to_markdown(raw).encode()):
        return False
    keys = (*fields, "행정규칙ID", "행정규칙일련번호", "현행연혁구분", "행정규칙종류", "제개정구분명", "생성일자")
    for row in history_entries or ():
        if row.get("행정규칙ID") == meta["행정규칙ID"] and any(row.get(k) != listing[k] for k in keys):
            return False
    for history in (False, True):
        result = search_admrules(query=meta["행정규칙명"], history=history)
        rows = result["admrules"]
        if result["totalCnt"] != 1 or len(rows) != 1 or any(rows[0].get(k) != listing[k] for k in keys):
            return False
    try:
        _detail_response("LM", meta["행정규칙명"])
    except NoResultError:
        return True
    return False


def _refresh_changed_details(rules: dict, repo: Path, paths: dict[str, str], required: set[str],
                             workers: int, checked: Set[str], changed_metadata: set[str],
                             verify_current: bool, grouped: dict, published: Set[str],
                             observed_on: date, history_entries: list[dict] | None) -> tuple[int, dict[str, tuple[str, str]]]:
    from .api_client import ListedDetailUnavailable, NoResultError, get_admrule_detail
    from .validate import _frontmatter_and_body

    changed = []
    for identity, serial in rules.items():
        raw, _ = _selected_detail(identity, serial)
        previous = (repo / paths[identity]).read_text(encoding="utf-8") if identity in paths else ""
        if previous:
            metadata, _, errors = _frontmatter_and_body(previous)
            if errors:
                raise RuntimeError(f"Invalid published admrule: {identity}")
            if metadata.get("본문출처") in {"api-text", "parsed-from-hwp", "attachment-only"}:
                required.add(identity)
        if identity not in checked and (verify_current or identity in changed_metadata or previous != xml_to_markdown(raw)):
            changed.append((identity, serial))

    def refresh(item):
        identity, serial = item
        listing = grouped[identity][serial]
        try:
            get_admrule_detail(serial, refresh=True, listing=listing)
        except NoResultError as exc:
            if serial not in published or len(grouped[identity]) != 1:
                raise
            if (isinstance(exc, ListedDetailUnavailable) and identity in paths
                    and _unchanged_enactment(listing, repo / paths[identity], observed_on, history_entries)):
                return identity, (serial, "listed_detail_unavailable")
            if exc.replacement is None:
                raise
            replacement = _confirmed_replacement(listing, exc.replacement, observed_on, published)
            if not replacement:
                raise
            return identity, replacement
        raw, _ = _selected_detail(identity, serial)
        if identity in required and not has_current_content(raw):
            raise RuntimeError(f"Current admrule body regression: {identity}/{serial}")

    if changed:
        logger.info("Rechecking %s selected administrative rules against live details", len(changed))

    def checked_refresh(item):
        # Keep all missing serials in one recheck, even when the first failure
        # would otherwise stop iteration over the remaining workers.
        try:
            return refresh(item)
        except NoResultError as exc:
            return exc

    missing = []
    replacements = {}
    with detail_workers(workers) as pool:
        for index, result in enumerate(pool.map(checked_refresh, changed), 1):
            if isinstance(result, NoResultError):
                missing.append(result)
            elif result:
                identity, replacement = result
                replacements[identity] = replacement
            if index % 1000 == 0:
                logger.info("Verified %s/%s selected administrative rules", index, len(changed))
    if len(missing) == 1:
        raise missing[0]
    if missing:
        serials = set().union(*(exc.serials for exc in missing))
        raise NoResultError(f"Missing {len(serials)} current details: {sorted(serials)[:10]}", serials)
    return len(changed), replacements


def load_current_snapshot() -> dict | None:
    path = cache.CACHE_DIR / SNAPSHOT_NAME
    if not path.exists():
        return None
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(snapshot, dict) or type(snapshot.get("schema_version")) is not int
            or snapshot["schema_version"] != 1 or not isinstance(snapshot.get("rules"), dict)
            or not snapshot["rules"]):
        raise RuntimeError("Invalid current admrule snapshot")
    observed_on = snapshot.get("observed_on", "")
    if not isinstance(observed_on, str) or datetime.strptime(observed_on, "%Y-%m-%d").date().isoformat() != observed_on:
        raise RuntimeError("Invalid snapshot date")
    if any(not isinstance(serial, str) or not serial.isascii() or not serial.isdecimal() for serial in snapshot["rules"].values()):
        raise RuntimeError("Invalid current admrule serial")
    required = snapshot.get("required_body_ids", [])
    if not isinstance(required, list) or any(not isinstance(identity, str) or identity not in snapshot["rules"] for identity in required):
        raise RuntimeError("Invalid required admrule body identities")
    return snapshot


def _selected_detail(identity: str, serial: str, *, body_required: bool = False) -> tuple[bytes, dict]:
    from .import_admrules import metadata_from_raw

    raw = cache.get_detail(serial)
    if not raw:
        raise RuntimeError(f"Missing snapshot detail: {identity}/{serial}")
    metadata = metadata_from_raw(raw)
    if admrule_identity(metadata) != identity or metadata["행정규칙일련번호"] != serial:
        raise SourceChanged(f"Snapshot identity mismatch: {identity}/{serial}")
    if body_required and not has_current_content(raw):
        raise RuntimeError(f"Current admrule body regression: {identity}/{serial}")
    return raw, metadata


def validate_snapshot_inputs(*, require_snapshot: bool = False) -> None:
    snapshot = load_current_snapshot()
    if snapshot is None and require_snapshot:
        raise RuntimeError("Full Git rebuild requires current_snapshot.json; run admrules.fetch_cache first")
    if snapshot:
        required = set(snapshot.get("required_body_ids", []))
        for identity, serial in snapshot["rules"].items():
            _selected_detail(identity, serial, body_required=identity in required)


def _snapshot_changes(repo: Path, snapshot: dict) -> tuple[list[str], dict[str, str]]:
    from .import_admrules import _current_documents

    reset_path_registry()
    desired = {}
    required = set(snapshot.get("required_body_ids", []))
    for identity, serial in sorted(snapshot["rules"].items(), key=lambda item: item[1]):
        raw, metadata = _selected_detail(identity, serial, body_required=identity in required)
        desired[identity] = (get_admrule_path(metadata), xml_to_markdown(raw))
    removals = {path for identity, path, _ in _current_documents(repo)
                if identity not in desired or path != desired[identity][0]}
    writes = {}
    for path, markdown in desired.values():
        target = repo / path
        if path in removals or not target.exists() or target.read_text(encoding="utf-8") != markdown:
            writes[path] = markdown
    return sorted(removals), writes


class RebuildRequired(RuntimeError):
    """The candidate history does not reproduce the verified current tree."""

    def __init__(self, reason: str, *, writes=(), removals=()):
        super().__init__(reason)
        self.writes = sorted(writes)
        self.removals = sorted(removals)


def require_current_snapshot(repo: Path, snapshot: dict) -> None:
    removals, writes = _snapshot_changes(repo, snapshot)
    if removals or writes:
        sample = sorted(set(removals) | writes.keys())[:5]
        raise RebuildRequired(f"Administrative rule rebuild required: {len(writes)} writes, "
                              f"{len(removals)} removals; sample={sample}", writes=writes, removals=removals)


def reconcile_current_snapshot(repo: Path, *, commit: bool = False, readme: bytes | None = None) -> dict[str, int]:
    """Materialize the verified current tree during a full rebuild."""
    from core.config import BOT_AUTHOR
    from core.git_engine import historical_commit_env

    snapshot = load_current_snapshot()
    stats = {"snapshot_written": 0, "snapshot_deleted": 0, "snapshot_committed": 0}
    if snapshot is None:
        return stats
    removals, writes = _snapshot_changes(repo, snapshot)
    for path in removals:
        (repo / path).unlink()
    for path, markdown in writes.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, markdown)
    stats["snapshot_written"] = len(writes)
    stats["snapshot_deleted"] = len(removals)
    paths = sorted(set(removals) | writes.keys())
    doc = repo / "README.md"
    if readme is not None and (not doc.exists() or doc.read_bytes() != readme):
        atomic_write_bytes(doc, readme)
        paths.append("README.md")
    if commit and paths:
        pathspec = b"".join(os.fsencode(path) + b"\0" for path in paths)
        git = ["git", "--literal-pathspecs", "-C", str(repo)]
        options = ["--pathspec-from-file=-", "--pathspec-file-nul"]
        subprocess.run([*git, "add", "-A", *options], input=pathspec, check=True)
        env = historical_commit_env(snapshot["observed_on"], author=BOT_AUTHOR)
        subprocess.run([*git, "commit", "--only", "-m", "build(admrules): 현행 트리 생성", *options],
                       input=pathspec, check=True, env={**os.environ, **env})
        stats["snapshot_committed"] = 1
    return stats
