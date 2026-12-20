"""Check repeated ordinance CDATA errors against live inventories and publication history."""

import logging
import subprocess
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

from . import cache, deferred_revisions
from .api_client import NoResultError, live_detail, search_ordinances, validate_recovery
from .git_engine import committed_metadata

logger = logging.getLogger(__name__)
SERIAL = "자치법규일련번호"
IDENTITY = "자치법규ID"
DAY = "공포일자"
ORG = "지자체기관명"


def published_serials(repo: Path) -> set[str]:
    shallow = subprocess.check_output(["git", "rev-parse", "--is-shallow-repository"], cwd=repo, text=True)
    if shallow.strip() != "false":
        raise RuntimeError("Full published ordinance history required")
    published, _ = committed_metadata(repo)
    if not published:
        raise RuntimeError("Could not read published ordinance revisions")
    return published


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
        attempt()
        result = search_ordinances(nw="2", date_range=f"{row[DAY]}~{row[DAY]}", display=500, page=page)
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


def verify(errors: dict[str, str], history: list[dict], current: list[dict],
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
    healthy = set()

    def probe(item: dict) -> None:
        if item[SERIAL] not in healthy:
            raw = live_detail(item[IDENTITY], mst=item[SERIAL], on_request_attempt=attempt)
            validate_recovery(item, raw)
            healthy.add(item[SERIAL])

    for serial, row in rows.items():
        if (not all(row.get(k) for k in (IDENTITY, ORG, DAY, "자치법규종류", "제개정구분명"))
                or row["제개정구분명"] == "폐지" or cache.get_detail(serial, historical=True) is not None):
            raise RuntimeError(f"Cannot defer ordinance {serial}")
        identity = row[IDENTITY]
        family = versions[identity]
        if len(active[identity]) > 1:
            raise RuntimeError(f"Ambiguous ordinance inventory for {serial}")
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
            probe(successor)

        control = _control(row, controls[row[ORG]])
        probe(control)
        verified[serial] = {"id": identity, "reason": "upstream_invalid_xml_character",
                            "sha256": errors[serial], "checked_at": datetime.now(UTC).isoformat()}
        logger.warning("Unresolved historical ordinance MST=%s: upstream CDATA error, control=%s; will retry",
                       serial, control[SERIAL])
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
            validate_recovery(row, raw)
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
    if limit == 1 and fresh and any(record.pop("fresh_next", False) for record in pending.values()):
        return fresh[:1]
    slots = min(len(retry), max(1, limit // 2, limit - len(fresh)))
    return retry[:slots] + fresh[:limit - slots]
