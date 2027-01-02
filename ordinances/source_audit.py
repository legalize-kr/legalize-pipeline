"""Read-only comparison of live ordinance details with the complete search inventory."""

import hashlib
import html
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree.ElementTree import ParseError

import requests

from core.inventory import scheduled_rechecks
from core.quota_budget import ensure_headroom

from . import api_client, cache
from .config import STORAGE_TYPES
from .converter import parse_ordinance_xml
from .fetch_cache import _QuotaBatch

logger = logging.getLogger(__name__)
IDENTITY = "자치법규ID"
SERIAL = "자치법규일련번호"


def _differences(row: dict, detail: dict, raw: bytes) -> list[str]:
    changes = []
    for field in (IDENTITY, "공포번호", "공포일자", "시행일자", "제개정구분명", "자치법규종류", "지자체기관명", "자치법규명"):
        listed = row.get(field, "")
        actual = detail["제개정구분" if field == "제개정구분명" else field]
        if not api_client.matches_listing_field(field, listed, actual, raw):
            changes.append(f"{field} listed={listed[:100]!r} detail={actual[:100]!r}")
    return changes


def _evidence(raw: bytes) -> str:
    digest, articles, addenda = cache.recovery_evidence(raw)
    return f"xml_sha256={digest} articles={articles} addenda={addenda}"


def _report(stats: dict, findings: list[str]) -> None:
    counts = ", ".join(f"{key}={value}" for key, value in stats.items())
    logger.info("Ordinance source audit: %s", counts)
    for line in findings:
        logger.warning("Ordinance source audit: %s", line)
    if findings:
        print(f"::warning title=Ordinance source audit::{counts}. See the job summary.")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(f"### Ordinance source audit (read only)\n\n{counts}\n\n")
            if findings:
                summary.write("<pre>" + html.escape("\n".join(findings[:100])) + "</pre>\n\n")
                if len(findings) > 100:
                    summary.write("Showing the first 100 findings. See the log for all results.\n\n")


def audit(
    current: list[dict], listed: dict[str, dict], *, since: str, workers: int,
    required: set[str], committed: set[str], reserve: int,
) -> dict[str, int]:
    # An amendment can introduce a sibling issuance visible only via the ID endpoint.
    amendments = {
        s: row for s, row in listed.items()
        if row["제개정구분명"] in {"타법개정", "타법폐지", "일괄개정"}
        and row["자치법규종류"] in STORAGE_TYPES
        and (row["공포일자"] >= since or since <= row.get("시행일자", "") < "9999")
    }
    agencies = {
        row["지자체기관명"] for row in amendments.values()
        if row["제개정구분명"] in {"타법개정", "타법폐지"} and row.get("지자체기관명")
    }
    rotating = scheduled_rechecks(row[IDENTITY] for row in listed.values())
    current_msts = {
        row[IDENTITY]: row[SERIAL] for row in current
        if row["자치법규종류"] in STORAGE_TYPES
        and (row[IDENTITY] in rotating or row.get("지자체기관명") in agencies)
    }
    # Check all in-scope versions of a rotating ID, including non-current and repealed ones.
    due = set(amendments) | {s for s in required if s not in committed or listed[s][IDENTITY] in rotating}
    stats = {"source_ids": 0, "source_msts": 0, "source_mismatches": 0, "source_unlisted": 0, "source_incomplete": 0}
    try:
        # Allow one extra MST confirmation per ID without spending the publication budget.
        ensure_headroom(expected_requests=reserve + 2 * len(current_msts) + len(due), corpus="ordinances")
    except RuntimeError:
        stats["source_incomplete"] = len(current_msts) + len(due)
        _report(stats, ["Skipped source audit to preserve quota for publication."])
        return stats

    quota = _QuotaBatch()
    findings = []

    def probe(key: tuple[str, str]) -> tuple[str, str, str]:
        identity, mst = key
        serial = ""
        label = f"ID={identity} MST={mst or '-'}"
        try:
            raw = api_client.live_detail(
                identity, mst=mst, retry_not_found=bool(mst), on_request_attempt=quota.record_attempt,
            )
            parsed = parse_ordinance_xml(raw)
            detail = parsed["metadata"]
            serial = detail[SERIAL]
            if not serial.isdecimal():
                return "", "source_incomplete", f"{label} invalid detail serial"
            label = f"ID={identity} MST={serial}"
            row = listed.get(serial)
            if row:
                changes = _differences(row, detail, raw)
                if changes:
                    return serial, "source_mismatches", f"{label} {', '.join(changes)} {_evidence(raw)}"

                # Same serial and issuance fields can conceal a corrected article.
                cached = cache.get_detail(serial, historical=True) if serial in committed else None
                if cached is None or cached == raw:
                    return serial, "", ""
                label += f" cached_sha256={hashlib.sha256(cached).hexdigest()}"
                if not cache.matches_detail(cached, identity, serial):
                    return serial, "source_incomplete", f"{label} invalid prior XML {_evidence(raw)}"
                prior = parse_ordinance_xml(cached)
                fields = [k for k in ("articles", "addenda", "source_fields") if prior[k] != parsed[k]]
                if not fields:
                    return serial, "", ""
                label += f" cached_changes={','.join(fields)} {_evidence(raw)}"
                status = "source_mismatches"
            else:
                label += f" current_MST={current_msts[identity]} {_evidence(raw)}"
                label += " absent from current and historical inventories"
                status = "source_unlisted"

            # ID can resolve to another version. Confirm any new evidence by serial.
            if not mst:
                confirmed = api_client.live_detail(identity, mst=serial, on_request_attempt=quota.record_attempt)
                if confirmed != raw:
                    digest = hashlib.sha256(confirmed).hexdigest()
                    return serial, "source_incomplete", f"{label} different_mst_sha256={digest}"
            return serial, status, label
        except (OSError, ParseError, RuntimeError, ValueError) as exc:
            message = f"{label} {type(exc).__name__}"
            if isinstance(exc, requests.HTTPError) and exc.response is not None:
                message += f" status={exc.response.status_code}"
            return serial, "source_incomplete", message

    def collect(pool, keys, counter):
        for serial, status, message in pool.map(probe, keys):
            stats[counter] += 1
            due.discard(serial)
            if status:
                stats[status] += 1
                findings.append(f"{status} {message}")

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            collect(pool, [(i, "") for i in sorted(current_msts)], "source_ids")
            collect(pool, [(listed[s][IDENTITY], s) for s in sorted(due)], "source_msts")
    finally:
        quota.flush()
    _report(stats, findings)
    return stats
