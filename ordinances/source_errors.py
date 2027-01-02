"""Check repeated ordinance XML errors against live inventories and publication history."""

import hashlib
import logging
import os
import subprocess
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path

from core.inventory import check_page, retry_inventory

from . import cache, checkpoint, deferred_revisions
from .api_client import NoResultError, confirm_archive_gap, live_detail, search_ordinances, validate_recovery
from .git_engine import committed_metadata

logger = logging.getLogger(__name__)
SERIAL = "자치법규일련번호"
IDENTITY = "자치법규ID"
DAY = "공포일자"
ORG = "지자체기관명"
ISSUANCE_FIELDS = (IDENTITY, SERIAL, DAY, ORG, "자치법규명", "자치법규종류", "제개정구분명", "공포번호", "시행일자")


def _same_issuance(a: dict, b: dict) -> bool:
    return all(a.get(key) == b.get(key) for key in ISSUANCE_FIELDS)


def _published_metadata(repo: Path) -> tuple[set[str], dict[str, tuple[str, int]]]:
    shallow = subprocess.check_output(["git", "rev-parse", "--is-shallow-repository"], cwd=repo, text=True)
    if shallow.strip() != "false":
        raise RuntimeError("Full published ordinance history required")
    published, latest = committed_metadata(repo)
    if not published:
        raise RuntimeError("Could not read published ordinance revisions")
    return published, latest


def published_serials(repo: Path) -> set[str]:
    return _published_metadata(repo)[0]


def _confirm_inactive(row: dict, attempt: Callable[[], None]) -> None:
    """Without a later date, corroborate both the ID absence and exact history row."""
    try:
        live_detail(row[IDENTITY], on_request_attempt=attempt)
    except NoResultError:
        pass
    else:
        raise RuntimeError(f"Unexpected current ordinance for {row[SERIAL]}")
    page = 1
    while True:
        result = search_ordinances(nw="2", date_range=f"{row[DAY]}~{row[DAY]}", display=500, page=page,
                                   on_request_attempt=attempt)
        if any(all(item.get(key) == row[key] for key in (IDENTITY, SERIAL, ORG, DAY))
               for item in result["ordinances"]):
            return
        if page * 500 >= result["totalCnt"]:
            raise RuntimeError(f"Unconfirmed historical ordinance {row[SERIAL]}")
        page += 1


def _control(row: dict, candidates: list[dict]) -> dict:
    issued = date.fromisoformat(row[DAY])
    nearest = None
    distance = None
    for item in candidates:
        if item[IDENTITY] == row[IDENTITY]:
            continue
        if item[DAY] == row[DAY]:
            return item
        if item["자치법규종류"] != row["자치법규종류"]:
            continue
        try:
            delta = abs(date.fromisoformat(item[DAY]) - issued)
        except ValueError:
            continue  # Some unrelated older listings have invalid calendar dates.
        if distance is None or delta < distance:
            nearest, distance = item, delta
    if nearest is None:
        raise RuntimeError(f"No independent control for ordinance {row[SERIAL]}")
    return nearest


def verify(errors: dict[str, tuple[str, str | None]], history: list[dict], current: list[dict],
           repo: Path, attempt: Callable[[], None]) -> dict[str, dict]:
    published = published_serials(repo)
    if not current or any(not row.get(SERIAL) or not row.get(IDENTITY) for row in current):
        raise RuntimeError("Incomplete current ordinance inventory")
    protected = published | {row[SERIAL] for row in current} | set(deferred_revisions.load_entries())
    rows = {row[SERIAL]: row for row in history if row.get(SERIAL) in errors}
    if (rows.keys() != errors.keys() or protected.intersection(errors)
            or sum(r.get(SERIAL) in errors for r in history) != len(errors)):
        raise RuntimeError(f"Cannot defer protected or unlisted ordinances: {sorted(errors)}")

    identities = {row.get(IDENTITY) for row in rows.values()}
    agencies = {row.get(ORG) for row in rows.values()}
    versions = defaultdict(list)
    active = defaultdict(list)
    controls = defaultdict(list)
    for row in current:
        if row[IDENTITY] in identities:
            active[row[IDENTITY]].append(row)
    for row in history:
        if row.get(IDENTITY) in identities:
            versions[row[IDENTITY]].append(row)
        if (row.get(ORG) in agencies and row.get(SERIAL) and row[SERIAL] not in errors
                and row.get(IDENTITY) and row.get(DAY) and row.get("제개정구분명") != "폐지"):
            controls[row[ORG]].append(row)

    verified = {}
    healthy = {}
    prior = cache.load_unresolved()

    def probe(item: dict, *, strict: bool = False) -> str:
        key = (item[SERIAL], strict)
        if key not in healthy:
            raw = live_detail(item[IDENTITY], mst=item[SERIAL], on_request_attempt=attempt)
            validate_recovery(item, raw, strict=strict)
            healthy[key] = hashlib.sha256(raw).hexdigest()
        return healthy[key]

    for serial, row in rows.items():
        if (not all(row.get(k) for k in (IDENTITY, ORG, DAY, "자치법규종류", "제개정구분명"))
                or row["제개정구분명"] == "폐지" or cache.get_detail(serial, historical=True) is not None):
            raise RuntimeError(f"Cannot defer ordinance {serial}")
        identity = row[IDENTITY]
        family = versions[identity]
        digest, successor_digest = errors[serial]
        reason = "upstream_http_404" if successor_digest else "upstream_invalid_xml_character"
        if serial in prior and prior[serial]["reason"] != reason:
            raise RuntimeError(f"Changed upstream error for ordinance {serial}")
        if len(active[identity]) > 1:
            raise RuntimeError(f"Ambiguous ordinance inventory for {serial}")
        if successor_digest and not active[identity]:
            raise RuntimeError(f"Missing current ordinance for archive MST={serial}")
        if not active[identity] and not any(r[DAY] > row[DAY] for r in family):
            repeals = [r for r in family if r[DAY] == row[DAY] and r["제개정구분명"] == "폐지"]
            if len(family) > 1 and not repeals:
                raise RuntimeError(f"No verified successor to ordinance {serial}")
            _confirm_inactive(row, attempt)
            for other in repeals:
                probe(other)
        else:
            successor = max(active[identity] or family, key=lambda r: r[DAY])
            if successor[DAY] <= row[DAY] or successor[SERIAL] in errors:
                raise RuntimeError(f"No verified successor to ordinance {serial}")
            observed = probe(successor, strict=bool(successor_digest))
            if successor_digest:
                if (successor[SERIAL] not in published or observed != successor_digest
                        or not any(_same_issuance(item, successor) for item in family)):
                    raise RuntimeError(f"Conflicting ordinance successor for archive MST={serial}")
                confirm_archive_gap(serial, attempt)
                logger.info("Confirmed archive gap for ID=%s MST=%s against published MST=%s sha256=%s",
                            identity, serial, successor[SERIAL], observed)

        control = _control(row, controls[row[ORG]])
        probe(control)
        verified[serial] = {"id": identity, "reason": reason, "sha256": digest,
                            "checked_at": datetime.now(UTC).isoformat()}
        logger.warning("Unresolved historical ordinance MST=%s: %s, control=%s; will retry",
                       serial, "upstream HTTP 404" if successor_digest else "upstream CDATA error", control[SERIAL])
    return verified


def reconcile(pending: dict[str, dict], history: list[dict]) -> None:
    """Retire evidence only once the exact revision has a valid original."""
    rows = {r[SERIAL]: r for r in history if r.get(SERIAL) in pending}
    for serial in list(pending):
        row = rows.get(serial)
        if not row or row[IDENTITY] != pending[serial]["id"]:
            raise RuntimeError(f"Unresolved ordinance missing or changed in history: {serial}")
        raw = cache.get_detail(serial, historical=True)
        if raw is not None:
            validate_recovery(row, raw, strict=pending[serial]["reason"] != "upstream_invalid_xml_character")
            del pending[serial]


def select_batch(missing: list[dict], pending: dict[str, dict], limit: int) -> list[dict]:
    """Rotate retry work by last check and reserve room for fresh revisions."""
    if limit <= 0:
        return []
    if not pending or len(missing) <= limit:
        return missing[:limit]
    retry = [r for r in missing if r.get(SERIAL) in pending]
    retry.sort(key=lambda r: pending[r[SERIAL]]["checked_at"])
    fresh = [r for r in missing if r.get(SERIAL) not in pending]
    if limit == 1 and fresh and any(record.get("fresh_next") for record in pending.values()):
        return fresh[:1]
    slots = min(len(retry), max(1, limit // 2, limit - len(fresh)))
    return retry[:slots] + fresh[:limit - slots]


def verify_pending(errors: dict[str, tuple[str, str | None]], entries: list[dict], repo: Path,
                   attempt: Callable[[], None] | None = None) -> set[str]:
    """Keep an unverified issuance and its successors out of publication until the MST recovers."""
    published, latest = _published_metadata(repo)
    protected = published | cache.load_no_result_serials() | set(deferred_revisions.load_entries())
    rows = [r for r in entries if r.get(SERIAL) in errors]
    if len(rows) != len(errors) or {r[SERIAL] for r in rows} != errors.keys() or protected.intersection(errors):
        raise RuntimeError("Cannot defer protected or unlisted ordinance XML")

    @lru_cache(maxsize=8)
    @retry_inventory
    def listing(query, nw, day=""):
        # An agency name is not necessarily a substring of the ordinance title.
        items = []
        page = 1
        while True:
            result = search_ordinances(query=query, display=500, nw=nw, page=page,
                                       date_range=f"{day}~{day}" if day else "", on_request_attempt=attempt)
            if page == 1:
                total = result["totalCnt"]
            check_page(result, "ordinances", page, 500, total)
            items.extend(result["ordinances"])
            if len(items) == total:
                return items
            page += 1

    def probe(item, *, control=False):
        raw = live_detail(item[IDENTITY], mst=item[SERIAL], on_request_attempt=attempt)
        if control and cache.matches_detail(raw, item[IDENTITY], item[SERIAL], item) and not cache.matches_detail(
                raw, item[IDENTITY], item[SERIAL], item, require_text=True):
            return None
        validate_recovery(item, raw, strict=True)
        return hashlib.sha256(raw).hexdigest()

    def controls_for(row, peers, daily_history, prior):
        # Without a predecessor require two distinct ordinances promulgated
        # under the very same number, each with a readable body.
        controls = {}
        for item in peers:
            if (item[IDENTITY] == row[IDENTITY] or item[IDENTITY] in controls or item[SERIAL] in errors
                    or "폐지" in item["제개정구분명"] or (not prior and item["공포번호"] != row["공포번호"])
                    or not all(item[k] == row[k] for k in (ORG, DAY, "자치법규종류"))
                    or not any(_same_issuance(item, other) for other in daily_history)):
                continue
            if probe(item, control=True):
                controls[item[IDENTITY]] = item[SERIAL]
                if len(controls) == (1 if prior else 2):
                    return ",".join(controls.values())
        raise RuntimeError(f"Missing independent ordinance control for MST={row[SERIAL]}")

    held = set()
    for row in rows:
        serial = row[SERIAL]
        kind = row["제개정구분명"]
        if (not all(row.get(k) for k in ISSUANCE_FIELDS) or kind not in {"일부개정", "전부개정", "폐지", "일괄개정"}
                or not serial.isdecimal() or not row[IDENTITY].isdecimal()
                or cache.get_detail(serial, historical=True) is not None):
            raise RuntimeError(f"Cannot defer ordinance XML for MST={serial}")
        digest, id_digest = errors[serial]
        current = [r for r in listing(row["자치법규명"], "1") if r[IDENTITY] == row[IDENTITY]]
        history = [r for r in listing(row["자치법규명"], "2") if r[IDENTITY] == row[IDENTITY]]
        daily_history = listing("", "2", row[DAY])
        dated = [r for r in daily_history if r[SERIAL] == serial]
        if len(dated) != 1 or not _same_issuance(dated[0], row):
            raise RuntimeError(f"Unconfirmed ordinance on promulgation date for MST={serial}")

        prior = latest.get(row[IDENTITY])
        if prior:
            recent = sorted((r for r in history if date.fromisoformat(r[DAY]).isoformat() >= prior[0]),
                            key=lambda r: (r[DAY], int(r[SERIAL])))
            if (len(recent) < 2 or recent[0][SERIAL] != str(prior[1])
                    or date.fromisoformat(recent[0][DAY]).isoformat() != prior[0] or recent[0][DAY] >= row[DAY]
                    or "폐지" in recent[0]["제개정구분명"]):
                raise RuntimeError(f"Cannot confirm previous ordinance for MST={serial}")
            probe(recent[0])
            pending = recent[1:]
        elif kind == "일괄개정" and len(history) == 1 and id_digest is None:
            # An omnibus amendment may be a standalone historical instrument.
            pending = history
        else:
            raise RuntimeError(f"Missing previous ordinance for MST={serial}")

        # Exclude older archive work in a full cache inventory.
        family = [r for r in entries if r[IDENTITY] == row[IDENTITY] and r[SERIAL] not in published
                  and (not prior or date.fromisoformat(r[DAY]).isoformat() >= prior[0])]
        indexed = {r[SERIAL]: r for r in pending}
        if (serial not in indexed or len(indexed) != len(pending) or len(indexed) != len(family)
                or indexed.keys() != {r[SERIAL] for r in family}
                or any(not _same_issuance(indexed[r[SERIAL]], r) for r in family)):
            raise RuntimeError(f"Inconsistent unpublished ordinance history for MST={serial}")

        # The ID endpoint can return a later issuance, including one on the
        # same day. Verify that issuance independently and keep the chain intact.
        newest = pending[-1]
        peers = listing("", "1", row[DAY])
        same_id = [r for r in peers if r[IDENTITY] == row[IDENTITY] and r[DAY] == row[DAY]]
        if id_digest is None:
            if current or same_id or newest[SERIAL] != serial:
                raise RuntimeError(f"Inconsistent ID absence for MST={serial}")
        elif (kind == "폐지" or len(current) != 1 or not _same_issuance(current[0], newest)
              or (newest[DAY] == row[DAY] and (len(same_id) != 1 or not _same_issuance(same_id[0], newest)))
              or (newest[SERIAL] == serial and id_digest != digest)):
            raise RuntimeError(f"Conflicting current ordinance for MST={serial}")
        if newest[SERIAL] != serial:
            confirmed = errors[newest[SERIAL]][0] if newest[SERIAL] in errors else probe(newest)
            if confirmed != id_digest:
                raise RuntimeError(f"Conflicting successor for MST={serial}")

        controls = controls_for(row, peers, daily_history, prior)
        blocked = [r[SERIAL] for r in pending]
        held.update(blocked)
        message = (f"Pending ordinance ID={row[IDENTITY]} MST={serial} upstream XML EOF "
                   f"sha256={digest} previous={prior[1] if prior else 'none'} control={controls} "
                   f"kind={kind} held={','.join(blocked)}. Missing XML not cached or published. "
                   "Will retry on the next run.")
        logger.warning("%s", message)
        if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
            print(f"::warning title=Pending ordinance XML::{message}")
            with Path(summary_path).open("a", encoding="utf-8") as summary:
                summary.write(f"\n{message}\n")
    # Only store evidence after all checks pass. A later 404 or explicit
    # no-match must not turn these known issuances into a negative cache hit.
    unresolved = cache.load_unresolved()
    for row in rows:
        serial = row[SERIAL]
        unresolved[serial] = {"id": row[IDENTITY], "reason": "upstream_xml_eof",
                              "sha256": errors[serial][0], "checked_at": datetime.now(UTC).isoformat()}
    cache.save_unresolved(unresolved)
    checkpoint.clear_processed(set(errors))
    return held
