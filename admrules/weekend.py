"""Build a separate publication candidate without rewriting issued XML from today's cache."""

import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import NamedTuple
from zoneinfo import ZoneInfo

from core.config import BOT_AUTHOR
from core.git_engine import historical_commit_env

from . import cache, snapshot
from .converter import admrule_identity, format_date, get_admrule_path, is_repeal_revision, reset_path_registry, xml_to_markdown
from .import_admrules import _frontmatter_from_markdown, build_commit_msg, metadata_from_raw
from .validate import validate_current_snapshot

PROJECTION = "build(admrules): 현행 트리 생성"


class Revision(NamedTuple):
    timestamp: int
    serial: str
    identity: str
    message: str
    path: str
    blob: str


def git(repo: Path, *args: str, data: bytes | None = None) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], input=data).decode().rstrip("\n")


def read_history(repo: Path) -> tuple[str, list[Revision]]:
    """Read one linear chain. A repeal can delete a path or have an empty diff."""
    log = git(repo, "log", "--reverse", "--raw", "-z", "--no-abbrev", "--no-renames",
              "--format=%x00REV%x00%H%x00%P%x00%at%x00%B", "HEAD")
    events = []
    seen = set()
    root = None
    projection = False
    for record in log.split("\0REV\0")[1:]:
        sha, parents, timestamp, message, raw = record.split("\0", 4)
        if not parents and not root and message.strip() == "initial commit":
            root = sha
            continue
        if not root or len(parents.split()) != 1:
            raise RuntimeError(f"Unexpected administrative rule history at {sha}")
        if not projection and message.strip() == PROJECTION:
            projection = True
            continue
        fields = raw.strip("\0\n").split("\0") if raw.strip("\0\n") else []
        # Documentation is part of the final tree, never an issuance.
        if (message.startswith("docs(admrules): ") and len(fields) == 2 and fields[1] == "README.md"
                and fields[0].split()[1] == "100644" and fields[0].split()[-1] in ("A", "M")
                and "행정규칙일련번호:" not in message):
            continue
        match = re.search(r"^행정규칙일련번호: ([0-9]+)\n행정규칙ID: (.+)\n?\Z", message, re.M)
        if not match or match[1] in seen:
            raise RuntimeError(f"Unexpected or duplicated administrative rule revision at {sha}")
        serial, identity = match.groups()
        seen.add(serial)
        path = blob = ""
        deletions = 0
        for header, name in zip(fields[::2], fields[1::2], strict=True):
            _, mode, _, oid, status = header.split()
            if not name.endswith("/본문.md"):
                raise RuntimeError(f"Unexpected revision path at {sha}")
            if status == "D" and not deletions:
                deletions += 1
            elif status in ("A", "M") and mode == "100644" and not path:
                path, blob = name, oid
            else:
                raise RuntimeError(f"Unexpected revision diff at {sha}")
        events.append(Revision(int(timestamp), serial, identity, message, path, blob))
    if not root:
        raise RuntimeError("Missing initial commit")
    return root, events


def _new_revisions(repo: Path, published: list[Revision], serials: set[str]) -> list[Revision]:
    owners = {}
    for event in published:
        if event.path and owners.setdefault(event.path, event.identity) != event.identity:
            raise RuntimeError(f"Conflicting historical path ownership: {event.path}")
    reset_path_registry(owners)
    new = []
    for serial in sorted(serials):
        raw = cache.get_detail(serial)
        meta = metadata_from_raw(raw)
        if not serial.isascii() or not serial.isdecimal() or meta["행정규칙일련번호"] != serial or not meta["행정규칙ID"]:
            raise RuntimeError(f"Invalid new revision identity for {serial}")
        date = format_date(meta["발령일자"]) or "2000-01-01"
        timestamp = int(datetime.fromisoformat(historical_commit_env(date)["GIT_AUTHOR_DATE"]).timestamp())
        path = blob = ""
        if not is_repeal_revision(meta):
            path = get_admrule_path(meta)
            blob = git(repo, "hash-object", "-w", "--stdin", data=xml_to_markdown(raw).encode())
        new.append(Revision(timestamp, serial, admrule_identity(meta), build_commit_msg(meta), path, blob))
    return new


def _replay(repo: Path, root: str, events: list[Revision]) -> None:
    # Git already owns the published blobs. Refer to them directly, including
    # revisions subsequently corrected or withdrawn by the provider.
    paths = {}
    with TemporaryFile() as stream:
        for index, event in enumerate(events):
            message = event.message.encode()
            stream.write(f"commit refs/heads/rebuilt\ncommitter {BOT_AUTHOR} {event.timestamp} +0900\n"
                         f"data {len(message)}\n".encode() + message + b"\n")
            if not index:
                stream.write(f"from {root}\n".encode())
            previous = paths.pop(event.identity, None)
            if previous and previous != event.path:
                stream.write(f"D {json.dumps(previous, ensure_ascii=False)}\n".encode())
            if event.path:
                path = json.dumps(event.path, ensure_ascii=False)
                stream.write(f"M 100644 {event.blob} {path}\n".encode())
                paths[event.identity] = event.path
            stream.write(b"\n")
        stream.write(b"done\n")
        stream.seek(0)
        subprocess.run(["git", "-C", str(repo), "-c", "core.ignorecase=false", "fast-import", "--quiet", "--done"], stdin=stream, check=True)
    git(repo, "switch", "rebuilt")


def verified_new_serials(listed: set[str], selection: dict, published: set[str], cached: set[str]) -> set[str]:
    """Only confirmed, unpublished historical source errors may lack XML."""
    current = set(selection["rules"].values())
    eligible = listed | current
    pending = {row["serial"] for row in selection.get("unresolved_history", [])
               if row.get("reason") == "upstream_xml_parse_error" and row.get("id")}
    missing = eligible - cached
    allowed_missing = pending - current - published
    unexpected = missing - allowed_missing
    if unexpected:
        raise RuntimeError(f"Missing administrative rule XML for {len(unexpected)} revisions: {sorted(unexpected)[:10]}")
    return eligible - published - missing


def build_candidate(published: Path, candidate: Path, listed: set[str]) -> dict:
    """Only operate on a fresh private clone. Never update publication refs."""
    selection = snapshot.load_current_snapshot()
    if not selection or git(published, "status", "--porcelain"):
        raise RuntimeError("A verified current selection and clean published checkout are required")
    base = git(published, "rev-parse", "HEAD")
    # A reused blobless checkout has all commit IDs but lacks the original
    # bodies. Hydrate it while origin still points to the source repository.
    if git(published, "rev-parse", "--is-shallow-repository") == "true":
        raise RuntimeError("Rebuild requires the complete publication history")
    inventory = ("rev-list", "--objects", "--missing=print", "--quiet", base)
    if git(published, *inventory):
        print("Fetching missing publication objects for the rebuild", flush=True)
        git(published, "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
            "--no-auto-maintenance", "--refetch", "--no-filter", "origin", base)
        if git(published, *inventory):
            raise RuntimeError("Incomplete publication history after fetching missing objects")
    candidate.mkdir()
    git(published, "clone", "--no-checkout", "--single-branch", "--no-tags", ".", str(candidate.resolve()))
    if git(candidate, "rev-parse", "HEAD") != base:
        raise RuntimeError("Publication changed while cloning")
    git(candidate, "branch", "-m", "published")
    root, existing = read_history(candidate)
    # Reuse every published event. Admit new events from the same inventory as
    # the incremental trial, independent of a runner's withdrawn XML archive.
    cached = set(cache.list_cached_serials())
    recorded = {event.serial for event in existing}
    eligible = listed | set(selection["rules"].values())
    new = _new_revisions(candidate, existing, verified_new_serials(listed, selection, recorded, cached))
    events = sorted(existing + new, key=lambda e: (e.timestamp, int(e.serial)))
    if not set(selection["rules"].values()).issubset({event.serial for event in events}):
        raise RuntimeError("Current selection contains an unrecorded revision")
    _replay(candidate, root, events)
    readme = published / "README.md"
    stats = snapshot.reconcile_current_snapshot(candidate, commit=True,
                                                readme=readme.read_bytes() if readme.is_file() else None)
    if read_history(candidate) != (root, events):
        raise RuntimeError("Candidate lost or changed a publication event")
    snapshot.require_current_snapshot(candidate, selection)
    errors = validate_current_snapshot(candidate, cache.CACHE_DIR / snapshot.SNAPSHOT_NAME)
    if errors or git(candidate, "status", "--porcelain") or snapshot.load_current_snapshot() != selection:
        raise RuntimeError(f"Candidate or input changed during validation: {errors[:5]}")
    git(candidate, "fsck", "--full", "--no-dangling")
    diff = git(candidate, "-c", "core.quotePath=false", "diff", "--no-renames", "--name-status", base, "HEAD")
    removed = []
    excluded = {item["id"]: item["reason"] for item in selection.get("excluded", [])}
    for path in git(candidate, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=D", base, "HEAD").split("\0"):
        if not path:
            continue
        previous = _frontmatter_from_markdown(published / path)
        identity = admrule_identity(previous)
        reason = "path_changed" if identity in selection["rules"] else excluded.get(identity, "absent_from_current_selection")
        removed.append({"path": path, "id": identity, "serial": previous["행정규칙일련번호"], "reason": reason})
    return {"base": base, "candidate": git(candidate, "rev-parse", "HEAD"), "revisions": len(events),
            "selection": selection,
            "listed_without_xml": sorted(listed - cached),
            "unlisted_unpublished_serials": sorted(cached - recorded - eligible),
            "new_serials": [event.serial for event in new], "changes": diff.splitlines(), "removed": removed, **stats}


def is_weekend() -> bool:
    return datetime.now(ZoneInfo("Asia/Seoul")).weekday() >= 5


def verify_bundle(published: Path, bundle: Path, base: str, candidate: str) -> None:
    """Restore using the publication's objects, without access to the builder's new objects."""
    with TemporaryDirectory(prefix="admrule-verify-") as temporary:
        check = Path(temporary) / "restore.git"
        git(published, "clone", "--bare", "--shared", "--single-branch", "--no-tags", ".", str(check))
        if git(check, "rev-parse", "HEAD") != base:
            raise RuntimeError("Publication changed before bundle verification")
        git(check, "bundle", "verify", str(bundle.resolve()))
        git(check, "-c", "fetch.fsckObjects=true", "fetch", "--no-tags", str(bundle.resolve()), "refs/heads/rebuilt")
        if git(check, "rev-parse", "FETCH_HEAD") != candidate:
            raise RuntimeError("Bundle does not restore the verified candidate")
        git(check, "fsck", "--connectivity-only", "--no-dangling", candidate)


def stage_review(published: Path, directory: Path, reason: snapshot.RebuildRequired, listed: set[str]) -> None:
    base = git(published, "rev-parse", "HEAD")
    if git(published, "status", "--porcelain"):
        raise RuntimeError("Withheld update left a dirty publication checkout")
    artifacts = directory / "review"
    artifacts.mkdir(parents=True)
    report = {"base": base, "reason": str(reason), "writes": reason.writes, "removals": reason.removals}
    candidate = directory / "candidate"
    report.update(build_candidate(published, candidate, listed))
    bundle = (artifacts / "candidate.bundle").resolve()
    git(candidate, "bundle", "create", str(bundle), "refs/heads/rebuilt", f"^{base}")
    verify_bundle(published, bundle, base, report["candidate"])
    if report["base"] != base or git(published, "rev-parse", "HEAD") != base:
        raise RuntimeError("Publication changed while staging review")
    if snapshot.load_current_snapshot() != report["selection"]:
        raise RuntimeError("Current selection changed while staging review")
    report["status"] = "candidate"
    (artifacts / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print("::warning::Publication withheld (candidate). Inspect the administrative rule review artifact.")
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print("review=candidate", file=output)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            print(f"### Administrative rule publication withheld\n\nBase `{base}`\n", file=summary)
            print(f"Daily comparison recorded {len(reason.writes)} writes and {len(reason.removals)} removals. "
                  "See report.json for the reason and affected paths.\n", file=summary)
            current = set(report["selection"]["rules"].values())
            added = report["new_serials"]
            print(f"Restored candidate `{report['candidate']}` with {report['revisions']} revisions.\n\n"
                  f"- {len(added)} new revisions, {len(current.intersection(added))} selected as current\n"
                  f"- {len(report['changes'])} changed paths, including {len(report['removed'])} removals\n"
                  f"- {len(report['listed_without_xml'])} historical revisions awaiting XML\n\n"
                  "No changes published. Replacement requires separate review and approval.", file=summary)
