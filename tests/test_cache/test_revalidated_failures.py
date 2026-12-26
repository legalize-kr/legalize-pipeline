"""Replay independently observed errors through the detail fetch tasks."""

import json
from datetime import date
from pathlib import Path
from unittest.mock import Mock

from admrules import fetch_cache as admrules
from core.counter import Counter
from ordinances import fetch_cache as ordinances


class ProbeDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 11, 2)


def _records(target):
    evidence = json.loads(
        Path("tests/fixtures/detail_failures_20261102.json").read_text(encoding="utf-8")
    )
    return [record for record in evidence["records"] if record["target"] == target]


def test_historical_admrule_errors_without_live_evidence_are_failures(monkeypatch):
    records = _records("admrul")
    assert records
    monkeypatch.setattr(admrules.cache, "get_detail", lambda serial: None)
    processed = Mock()
    monkeypatch.setattr(admrules.checkpoint, "mark_detail_processed", processed)
    counter = Counter()
    for record in records:
        monkeypatch.setattr(admrules, "get_admrule_detail", Mock(side_effect=RuntimeError(record["error"])))
        admrules._fetch_detail_task(record["id"], counter)
    assert counter.snapshot() == (0, 0, len(records))
    processed.assert_not_called()


def test_only_revalidated_malformed_xml_remains_quarantined(monkeypatch):
    records = _records("ordin")
    allowlist = ordinances.detail_failure_allowlist
    allowlist.load_allowlist.cache_clear()
    monkeypatch.setattr(allowlist, "date", ProbeDate)
    monkeypatch.setattr(ordinances.cache, "get_detail", lambda *args, **kwargs: None)
    processed = Mock()
    monkeypatch.setattr(ordinances.checkpoint, "mark_detail_processed", processed)
    monkeypatch.setattr(ordinances, "append_failure", Mock())
    counter = Counter()
    for record in records:
        serial = record.get("mst", record["id"])
        error = RuntimeError(record["error"])
        monkeypatch.setattr(ordinances, "get_ordinance_detail", Mock(side_effect=error))
        entry = {"자치법규ID": record["id"], "자치법규일련번호": serial}
        ordinances._fetch_detail_task(entry, counter, Mock())
        if record["error_type"] == "RuntimeError":
            assert serial not in allowlist.load_allowlist()
        assert allowlist.accepted_entry(serial, error, today=date(2027, 1, 31)) is None
        assert allowlist.accepted_entry(serial, RuntimeError("new failure")) is None
    malformed = sum(record["error_type"] == "ParseError" for record in records)
    assert counter.snapshot_all() == {
        "cached": 0, "fetched": 0, "errors": len(records) - malformed, "known_failures": malformed,
    }
    processed.assert_not_called()


def test_unverified_failures_are_not_extended():
    for serial in ("722942", "866942"):
        allowlist = ordinances.detail_failure_allowlist
        allowlist.load_allowlist.cache_clear()
        assert allowlist.accepted_entry(
            serial, RuntimeError("invalid 자치법규일련번호=<missing> 500 Server Error"),
            today=date(2026, 11, 2),
        ) is None
