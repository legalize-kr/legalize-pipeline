"""GitHub Actions reporting helpers."""

import logging
import os
from pathlib import Path


def report_rebuild_review(dataset: str, groups: dict[str, set[str]]) -> int:
    """Report overlapping groups once per source serial in the total."""
    review = set().union(*groups.values())
    if not review:
        return 0
    logging.getLogger(__name__).warning("%s revisions requiring review: %s", dataset, ", ".join(sorted(review)))
    print(f"::warning title={dataset} rebuild review required::{len(review)} revisions. See the job summary.")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(f"### {dataset} revisions awaiting rebuild review\n\n")
            for label, serials in groups.items():
                if serials:
                    summary.write(f"**{label}** ({len(serials)})\n\n{', '.join(sorted(serials))}\n\n")
    return len(review)


def report_revision_coverage(dataset: str, stats: dict[str, int]) -> None:
    """Keep source gaps and rebuild work visible even on a successful daily run."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    labels = {
        "listed": "Distinct source records",
        "recent": "Promulgated in the lookback period",
        "required": "In scope for daily publication",
        "covered": "Confirmed in HEAD",
        "committed": "Commits added",
        "unavailable": "Detail unavailable (including recorded no-match responses)",
        "retried": "Older no-match responses checked again",
        "restored": "Previously unavailable details recovered",
        "deferred": "Deferred for source review",
        "missing": "Missing from HEAD without an exception",
        "older": "Earlier versions requiring a rebuild",
        "archived": "Pre-existing history-only backlog",
        "replacements": "Possible same-day source replacements",
        "source_changes": "Published revisions with a changed ID or promulgation date",
        "published_without_text": "Published files without articles or addenda before this run",
        "recovered_text": "Articles or addenda now available for previously empty revisions",
        "unsupported": "Unsupported source types",
        "current_review": "Current records in the rebuild or replacement counts",
        "review": "Distinct revisions flagged for rebuild review",
        "metadata_only": "Newly recorded without article or addendum text",
        "fetch_errors": "Detail fetch failures",
        "errors": "Import errors",
    }
    with Path(summary_path).open("a", encoding="utf-8") as summary:
        summary.write(f"### {dataset} coverage\n\n| Status | Count |\n|---|---:|\n")
        for key, label in labels.items():
            if key in stats:
                summary.write(f"| {label} | {stats[key]:,} |\n")
        summary.write("\n")


def report_unresolved_history(dataset: str, count: int, *, details: list[str] | None = None) -> None:
    """Show confirmed source gaps that remain eligible for a later fetch."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if count and summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(
                f"### {dataset} history awaiting source retry\n\n"
                f"A later cache refresh can retry the missing source details ({count}).\n\n"
            )
            if details:
                summary.writelines(f"- {line}\n" for line in details)
                summary.write("\n")


def report_partial_fetch(dataset: str, stats: dict[str, int]) -> None:
    """Report unclassified fetch errors without blocking successful imports."""
    errors = stats.get("fetch_errors", 0)
    if not errors:
        return

    message = (
        f"{dataset} update completed with {errors} unclassified fetch error(s); "
        "successful cached entries were still imported. "
        "Check for recurrence before adding an allowlist entry."
    )
    print(f"::warning title=Partial cache fetch::{message}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(
                f"### {dataset} partial cache fetch\n\n"
                f"- Unclassified fetch errors: {errors}\n"
                "- Successful cached entries were still imported.\n"
                "- Check for recurrence before adding an allowlist entry.\n\n"
            )
