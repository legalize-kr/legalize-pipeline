"""Tests for the mixed legacy-ID and serial-key ordinance cache layout."""

import pytest

from ordinances import cache
from .test_converter import SAMPLE_XML


def test_seed_history_from_current_preserves_legacy_file(tmp_path, monkeypatch):
    history_dir = tmp_path / "history"
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "HISTORY_DIR", history_dir)
    source = tmp_path / "2000111.xml"
    source.write_text(SAMPLE_XML, encoding="utf-8")

    stats = cache.seed_history_from_current()

    assert stats == {"seeded": 1, "cached": 0, "skipped": 0, "errors": 0}
    assert source.exists()
    assert (history_dir / "12345.xml").read_bytes() == source.read_bytes()


def test_reassigned_serial_preserves_old_raw_without_duplicate_compiler_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "history")
    old = SAMPLE_XML.encode()
    new = old.replace(b"2000111", b"2000222")
    cache.put_detail("2000111", old)
    cache.seed_history_from_current()
    cache.put_detail("12345", new, historical=True)

    assert cache.get_detail("12345", historical=True) == new
    assert cache.list_cached_ids() == ["history/12345"]
    assert [p.read_bytes() for p in (tmp_path / "superseded/12345").glob("*.xml")] == [old]
    assert cache.seed_history_from_current()["seeded"] == 0


def test_reassignment_keeps_legacy_file_for_another_issuance(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "history")
    old = SAMPLE_XML.encode()
    other = old.replace(b"12345", b"99999")
    cache.put_detail("2000111", other)
    cache.put_detail("12345", old, historical=True)
    cache.put_detail("12345", old.replace(b"2000111", b"2000222"), historical=True)

    assert cache.get_detail("2000111") == other
    assert [p.read_bytes() for p in (tmp_path / "superseded/12345").glob("*.xml")] == [old]


def test_same_issuance_text_correction_preserves_original_and_updates_both_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "history")
    old = SAMPLE_XML.replace("테스트를", "720명을").encode()
    new = old.replace(b"720", b"748")
    cache.put_detail("2000111", old)
    cache.seed_history_from_current()
    cache.put_detail("12345", new, historical=True)
    cache.put_detail("12345", new, historical=True)
    assert cache.get_detail("12345", historical=True) == cache.get_detail("2000111") == new
    assert [p.read_bytes() for p in (tmp_path / "superseded/12345").glob("*.xml")] == [old]


def test_metadata_change_cannot_erase_last_copy_of_legacy_text(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "history")
    empty = (SAMPLE_XML.split("<조문단위>")[0] + "</자치법규>").encode()
    cache.put_detail("2000111", SAMPLE_XML.encode())
    cache.put_detail("12345", empty, historical=True)
    with pytest.raises(ValueError, match="existing ordinance text"):
        cache.put_detail("12345", empty.replace(b"7825", b"7826"), historical=True)
    assert cache.get_detail("12345", historical=True) == empty
    assert cache.get_detail("2000111") == SAMPLE_XML.encode()


def test_historical_lookup_does_not_return_colliding_legacy_id(tmp_path, monkeypatch):
    history_dir = tmp_path / "history"
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "HISTORY_DIR", history_dir)
    (tmp_path / "12345.xml").write_text(
        SAMPLE_XML.replace("<자치법규일련번호>12345</자치법규일련번호>", "<자치법규일련번호>99999</자치법규일련번호>"),
        encoding="utf-8",
    )

    assert cache.get_detail("12345", historical=True) is None


def test_history_entry_list_round_trip(tmp_path, monkeypatch):
    path = tmp_path / "ordinance_history_entries.json"
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "HISTORY_LIST_PATH", path)
    entries = [{"자치법규ID": "1", "자치법규일련번호": "2"}]

    cache.put_history_entries(entries)

    assert cache.get_history_entries() == entries


def test_no_result_serials_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)

    cache.add_no_result_serial("111")
    cache.add_no_result_serial("222")
    cache.add_no_result_serial("111")

    assert cache.load_no_result_serials() == {"111", "222"}
