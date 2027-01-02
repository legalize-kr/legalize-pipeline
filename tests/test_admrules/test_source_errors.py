"""Collection and rendering invariants for defective source responses."""

import hashlib
import json
import subprocess
from collections import Counter
from xml.etree import ElementTree

import pytest
import requests

from admrules import (
    analyze_cache,
    api_client,
    cache,
    checkpoint,
    fetch_cache,
    snapshot,
    update,
)
from admrules.converter import has_current_content, xml_to_markdown
from admrules.import_admrules import metadata_from_raw

PAGE = """<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml"><head>
<title>Error</title><script type="text/javascript">
alert("XML 파싱중 오류 발생");
history.back();
</script></head><body></body></html>""".encode()
NO_RESULT = "<Law>일치하는 행정규칙이 없습니다.</Law>".encode()


def row(serial, status="연혁"):
    return {"행정규칙일련번호": serial, "행정규칙ID": "7" + serial, "현행연혁구분": status,
            "행정규칙명": "규칙 " + serial, "행정규칙종류": "훈령", "발령일자": "19950501",
            "발령번호": "31", "시행일자": "19950501", "소관부처명": "국무총리", "제개정구분코드": "200401"}


def detail(serial, title="서식", live="N"):
    fields = "".join(f"<{k}>{v}</{k}>" for k, v in row(serial).items())
    return (f"<AdmRulService><행정규칙기본정보>{fields}<현행여부>{live}</현행여부></행정규칙기본정보>"
            "<조문내용>제1조 본문</조문내용><별표><별표단위>"
            f"<별표제목><![CDATA[{title}]]></별표제목><별표내용>표 원문</별표내용>"
            "<별표서식파일링크>/LSW/flDownload.do?flSeq=19</별표서식파일링크>"
            "</별표단위></별표></AdmRulService>").encode()


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "admrule")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr(api_client, "LAW_API_KEY", "test")
    monkeypatch.setattr(fetch_cache, "sleep", lambda _: None)
    monkeypatch.setattr(api_client, "BACKOFF_BASE_SECONDS", 0)
    monkeypatch.setattr(api_client, "MAX_RETRIES", 1)
    monkeypatch.setattr(api_client._throttle, "wait", lambda: None)
    replies = {"1": [PAGE, PAGE], "2": [detail("2", live="Y")]}
    calls = Counter()
    attempts = []
    monkeypatch.setattr(api_client, "record_requests", lambda count, **kw: attempts.append(count))

    def get(url, params, timeout):
        serial = params.get("ID", params.get("LID", params.get("LM")))
        values = replies[serial]
        answer = values[min(calls[serial], len(values) - 1)]
        calls[serial] += 1
        if isinstance(answer, Exception):
            raise answer
        resp = requests.Response()
        resp.status_code, resp._content = answer if isinstance(answer, tuple) else (200, answer)
        return resp

    monkeypatch.setattr(api_client.requests, "get", get)
    history = [row("1"), row("2", "현행")]
    current = [row("2", "현행")]
    monkeypatch.setattr(fetch_cache, "fetch_all_current", lambda **kw: history if kw.get("history", True) else current)
    published = {"2"}
    monkeypatch.setattr(fetch_cache, "committed_serials", lambda repo: published)
    yield replies, calls, history, current, published
    assert sum(calls.values()) == sum(attempts)


def test_original_null_titles_survive_cache_and_archive(server):
    replies, calls, *_ = server
    raw = detail("1", "\0" * 29)
    replies["1"] = [raw]
    assert fetch_cache.fetch_details([row("1")]).snapshot() == (0, 1, 0)
    assert checkpoint.get_processed_serials() == {"1"}
    assert cache.get_detail("1") == raw
    assert metadata_from_raw(raw)["행정규칙ID"] == "71"
    assert has_current_content(raw)
    assert xml_to_markdown(raw) == xml_to_markdown(detail("1", ""))
    assert xml_to_markdown(raw.decode()) == xml_to_markdown(raw)
    assert cache.prune_details(set()) == ["1"]
    assert api_client.get_admrule_detail("1") == raw
    assert analyze_cache.analyze(cache.CACHE_DIR)["total"] == 1
    assert calls == {"1": 1}


def test_full_snapshot_rechecks_malformed_detail_before_writing_cache(server, tmp_path, caplog):
    replies, calls, history, current, _ = server
    history[:] = current
    original = detail("2", live="Y")
    cache.put_detail("2", original)
    damaged = original.replace(b"<![CDATA[", b"\n" * 1351 + b"  \x01<![CDATA[")
    recovered = original.replace("제1조".encode(), "제2조".encode())
    replies["2"] = [damaged, recovered]

    fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True, verify_current=True)

    assert calls == {"2": 2}
    assert cache.get_detail("2") == recovered
    assert snapshot.load_current_snapshot()["rules"] == {"72": "2"}
    assert "ID=2" in caplog.text and hashlib.sha256(damaged).hexdigest() in caplog.text
    assert f"bytes={len(damaged)}" in caplog.text and "position=(1352, 2)" in caplog.text
    assert "제1조 본문" not in caplog.text and "OC=" not in caplog.text


def test_repeated_malformed_current_xml_can_recover_the_exact_listing(server, tmp_path, caplog):
    replies, calls, history, current, _ = server
    history[:] = current
    original = detail("2", live="Y")
    cache.put_detail("2", original)
    damaged = original.replace(b"<![CDATA[", b"\n" * 1351 + b"  \x01<![CDATA[")
    replies["2"] = [damaged]
    confirmed = original.replace("제1조".encode(), "제2조".encode())
    replies["72"] = [confirmed]

    fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True, verify_current=True)

    assert calls == {"2": 2, "72": 1}
    assert cache.get_detail("2") == confirmed
    assert snapshot.load_current_snapshot()["rules"] == {"72": "2"}
    assert "position=(1352, 2)" in caplog.text and "format=xml" in caplog.text
    assert "ID=2" in caplog.text and "LID=72" in caplog.text and "제1조 본문" not in caplog.text


def test_joint_issuance_recovers_first_pair_and_preserves_detail_whitespace(server):
    replies, calls, *_ = server
    listing = dict(row("2", "현행"), 소관부처명="국무총리,법무부", 발령번호="31,20")
    alternate = detail("2", live="Y").replace("규칙 2<".encode(), "규칙 2 <".encode())
    replies["2"] = [b"<AdmRulService>"]
    replies["72"] = [alternate]
    assert api_client.get_admrule_detail("2", listing=listing) == alternate
    assert calls == {"2": 2, "72": 1} and cache.get_detail("2") == alternate


@pytest.mark.parametrize("agencies,numbers,title", [
    ("법무부,국무총리", "31,20", "규칙 2"), ("국무총리,법무부", "20,31", "규칙 2"),
    ("법무부,국무총리", "20,31", "규칙 2"), ("국무총리", "31,20", "규칙 2"),
    ("국무총리,법무부", "31", "규칙 2"), ("국무총리,", "31,20", "규칙 2"),
    ("국무총리,법무부", "31, ", "규칙 2"), ("국무총리,법무부", "31,20", "규칙2"),
])
def test_joint_issuance_rejects_unconfirmed_listing(server, agencies, numbers, title):
    replies, calls, *_ = server
    listing = dict(row("2", "현행"), 소관부처명=agencies, 발령번호=numbers, 행정규칙명=title)
    previous = detail("2")
    cache.put_detail("2", previous)
    replies["2"] = [b"<AdmRulService>"]
    replies["72"] = [detail("2", live="Y")]
    with pytest.raises(ElementTree.ParseError):
        api_client.get_admrule_detail("2", refresh=True, listing=listing)
    assert calls == {"2": 2, "72": 1} and cache.get_detail("2") == previous


@pytest.mark.parametrize("alternate", [
    NO_RESULT, detail("2", live="N"), detail("2", live="Y").replace(b">2<", b">3<"),
    detail("2", live="Y").replace(b"19950501", b"19950502"),
    detail("2", live="Y").replace("제1조 본문".encode(), b""), b"<AdmRulService>",
], ids=["absent", "non-current", "different-serial", "date", "empty-body", "malformed"])
def test_malformed_xml_requires_confirmed_current_detail(server, tmp_path, alternate):
    replies, calls, history, current, _ = server
    history[:] = current
    previous = detail("2", live="Y")
    cache.put_detail("2", previous)
    snapshot.write_current_snapshot(current, history_entries=history)
    saved = (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).read_bytes()
    replies["2"] = [b"<AdmRulService>"]
    replies["72"] = [alternate]
    with pytest.raises((ElementTree.ParseError, api_client.SourceChanged)) as exc:
        fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True, verify_current=True)
    assert not isinstance(exc.value, api_client.NoResultError)
    assert calls["72"] and cache.get_detail("2") == previous
    assert (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).read_bytes() == saved


@pytest.mark.parametrize("retry", [
    detail("2", live="Y").replace(b">72<", b">73<"),
    detail("2", live="Y").replace("제1조 본문".encode(), b""),
], ids=["different-rule", "empty-body"])
def test_parseable_retry_cannot_overwrite_a_valid_current_detail(server, retry):
    replies, calls, *_ = server
    original = detail("2", live="Y")
    cache.put_detail("2", original)
    replies["2"] = [b"<AdmRulService>", retry]
    with pytest.raises(RuntimeError):
        api_client.get_admrule_detail("2", refresh=True, listing=row("2", "현행"))
    assert calls == {"2": 2} and cache.get_detail("2") == original


@pytest.mark.parametrize("status", ["현행", "연혁"])
@pytest.mark.parametrize("bad", [
    b"<AdmRulService>truncated", PAGE, NO_RESULT, detail("3", live="Y"),
], ids=["truncated", "html", "no-result", "wrong-serial"])
def test_invalid_cached_detail_is_refetched_and_preserved(server, status, bad):
    replies, calls, *_ = server
    cache.put_detail("2", bad)
    counts = fetch_cache.fetch_details([row("2", status)], workers=1, refresh_current=True)
    assert counts.snapshot() == (0, 1, 0)
    assert cache.get_detail("2") == replies["2"][0] and calls == {"2": 1}
    saved = cache.CACHE_DIR / "superseded" / "2" / (hashlib.sha256(bad).hexdigest() + ".xml")
    assert saved.read_bytes() == bad


def test_malformed_cached_detail_is_not_replaced_by_a_different_rule(server):
    replies, _, *_ = server
    bad = b"<AdmRulService>"
    cache.put_detail("2", bad)
    replies["2"] = [detail("2", live="Y").replace(b">72<", b">73<")]
    with pytest.raises(api_client.SourceChanged, match="identity mismatch"):
        fetch_cache.fetch_details([row("2", "현행")], workers=1, refresh_current=True)
    assert cache.get_detail("2") == bad and not checkpoint.get_processed_serials()


@pytest.mark.parametrize("bad", [
    b'<?xml version="1.0" encoding="unsupported"?><x/>', b"<x>\xff\0</x>",
    b'<?xml version="1.0" encoding="unsupported"?><html/>',
])
def test_invalid_response_encoding_uses_the_same_xml_recheck(server, bad):
    replies, calls, *_ = server
    replies["2"] = [bad, detail("2")]
    assert api_client.get_admrule_detail("2") == detail("2")
    assert calls["2"] == 2


@pytest.mark.parametrize("second,error", [
    (b"<AdmRulService>", ElementTree.ParseError),
    (detail("3"), RuntimeError),
    (NO_RESULT, api_client.SourceChanged),
    (PAGE, api_client.SourceChanged),
], ids=["malformed", "different-serial", "no-match", "error-page"])
def test_malformed_detail_cannot_confirm_absence_or_replace_cached_xml(server, second, error):
    replies, calls, *_ = server
    original = detail("1")
    cache.put_detail("1", original)
    replies["1"] = [b"<AdmRulService>", second]
    with pytest.raises(error) as exc:
        api_client.get_admrule_detail("1", refresh=True, listing=row("1"))
    assert not isinstance(exc.value, (api_client.NoResultError, api_client.UpstreamXMLFailure))
    assert calls == {"1": 3 if second == PAGE else 2}
    assert cache.get_detail("1") == original
    assert not checkpoint.get_processed_serials()


@pytest.mark.parametrize("bad", [
    detail("1", "문자\0"), detail("1", "\0").replace(b"<![CDATA[", b"other<![CDATA["),
    detail("1", "\0").replace("별표단위".encode(), b"other"),
    detail("1", "\0").replace("본문".encode(), b"\0"),
    detail("1", "\0").replace(b"71", b"7\0"),
    detail("1", "\0")[:-15], detail("1", "\0").replace(b"\0", b"\x01"),
    b"<AdmRulService><!--" + "<별표제목><![CDATA[\0]]></별표제목>".encode() + b"--></AdmRulService>",
])
def test_only_complete_null_title_cdata_is_recoverable(bad):
    with pytest.raises(ElementTree.ParseError):
        xml_to_markdown(bad)


@pytest.mark.parametrize("bad", [
    detail("1", "\0").replace(b"71", b"99"),
    detail("1", "\0").replace(b"19950501", b"19950502"),
    detail("1", "\0").replace("제1조 본문".encode(), b""),
    detail("9", "\0"), detail("1", "본문\0"),
])
def test_invalid_repair_cannot_overwrite_cached_bytes(server, bad):
    replies, *_ = server
    cache.put_detail("1", detail("1"))
    replies["1"] = [bad]
    assert fetch_cache.fetch_details([row("1")], unpublished={"1"}).snapshot() == (0, 0, 1)
    assert cache.get_detail("1") == detail("1")
    assert not checkpoint.get_processed_serials()


def test_verified_source_error_clears_only_its_stale_checkpoint(server, tmp_path):
    checkpoint.save({"processed_serials": ["1", "9"], "processed_pages": ["old"]})
    fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    assert checkpoint.get_processed_serials() == {"2", "9"}
    assert checkpoint.load()["processed_pages"] == ["old"]


def test_only_full_history_can_defer_and_recovered_response_is_retried(server, tmp_path, monkeypatch):
    replies, calls, *_ = server
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True) == {"1", "2"}
    assert calls["1"] == 2 and calls["2"] >= 1
    assert cache.get_detail("1") is None
    assert checkpoint.get_processed_serials() == {"2"}
    assert snapshot.load_current_snapshot()["rules"] == {"72": "2"}
    assert snapshot.load_current_snapshot()["unresolved_history"] == [
        {"id": "71", "serial": "1", "reason": "upstream_xml_parse_error",
         "sha256": hashlib.sha256(PAGE).hexdigest(), "control_serial": "2"}]
    report = summary.read_text()
    assert "upstream XML" in report and "admRulSeq=1" in report
    assert "71" in report and "control" in report and "`2`" in report
    assert "alert(" not in report and "OC=" not in report
    pending = snapshot.load_current_snapshot()["unresolved_history"]
    daily = snapshot.write_current_snapshot([row("2", "현행")], history_entries=[])
    assert daily["unresolved_history"] == pending
    assert calls["1"] == 2
    replies["1"] = [detail("1")]
    fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    assert calls["1"] == 3
    assert cache.get_detail("1") == detail("1")
    assert checkpoint.get_processed_serials() == {"1", "2"}
    assert not snapshot.load_current_snapshot().get("unresolved_history")


@pytest.mark.parametrize("returned_id", [b"99", b""])
def test_wrong_identity_cannot_resolve_pending_history(server, tmp_path, returned_id):
    replies, calls, history, *_ = server
    # An earlier revision of an already selected rule bypasses current-body checks.
    history[0]["행정규칙ID"] = "72"
    fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    previous = snapshot.load_current_snapshot()
    assert previous["unresolved_history"][0]["id"] == "72"
    replies["1"] = [detail("1").replace(b"71", returned_id)]
    calls_before = calls["1"]
    with pytest.raises(api_client.SourceChanged, match="identity mismatch"):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    assert calls["1"] - calls_before == 2
    assert cache.get_detail("1") is None
    assert "1" not in checkpoint.get_processed_serials()
    assert snapshot.load_current_snapshot() == previous


def test_name_lookup_cannot_classify_an_error_without_a_serial(server):
    with pytest.raises(requests.RequestException, match="HTML instead of XML"):
        api_client._request("https://example.org/lawService.do", {"type": "XML", "LM": "1"})


def test_two_errors_share_one_verified_control(server, tmp_path):
    replies, calls, history, _, published = server
    history.insert(0, row("4"))
    published.add("4")
    cache.put_detail("4", detail("4"))
    replies["4"] = [detail("4")]
    history.append(row("3"))
    replies["3"] = [PAGE, PAGE]
    fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    pending = snapshot.load_current_snapshot()["unresolved_history"]
    assert [(item["serial"], item["control_serial"]) for item in pending] == [("1", "4"), ("3", "4")]
    assert calls["4"] == 1


@pytest.mark.parametrize("case", ["current", "published", "previous", "control", "wrong_control_id", "cached", "no_repo"])
def test_protected_or_uncorroborated_history_stops_refresh(server, tmp_path, case):
    replies, _, _, current, published = server
    prior = {"71": "1"} if case == "previous" else {"72": "2"}
    cache.CACHE_DIR.mkdir()
    path = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME
    before = json.dumps({"schema_version": 1, "rules": prior, "observed_on": "2026-01-01"}).encode()
    path.write_bytes(before)
    if case == "current":
        current.append(row("1", "현행"))
        replies["71"] = [NO_RESULT]
    if case == "published":
        published.add("1")
    if case in {"control", "wrong_control_id"}:
        cache.put_detail("2", detail("2", live="Y"))
        replies["2"] = [PAGE if case == "control" else detail("2").replace(b"72", b"99")]
    if case == "cached":
        cache.put_detail("1", detail("1"))
    with pytest.raises((SystemExit, RuntimeError)):
        fetch_cache.refresh(published_repo=None if case == "no_repo" else tmp_path, workers=1, skip_quota_check=True)
    assert path.read_bytes() == before
    assert cache.get_detail("1") == (detail("1") if case == "cached" else None)


@pytest.mark.parametrize("second", [
    b"<html>maintenance</html>", (500, PAGE), (404, PAGE), requests.Timeout(),
    PAGE.replace(b"back()", b"forward()"), b"<other/>", b"<AdmRulService>",
    PAGE.replace(b"<body>", b"<body>outage"),
])
def test_changed_errors_fail_instead_of_deferring(server, second, tmp_path):
    replies, calls, *_ = server
    replies["1"] = [PAGE, second]
    with pytest.raises(SystemExit):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    # A transport retry can return malformed XML, which gets its own recheck.
    assert calls["1"] == (3 if second == b"<AdmRulService>" else 2)
    assert cache.get_detail("1") is None
    assert not snapshot.load_current_snapshot()


def test_limited_probe_is_strict_and_transient_error_can_recover(server):
    replies, calls, *_ = server
    assert fetch_cache.fetch_details([row("1")], limit=1).snapshot() == (0, 0, 1)
    assert calls["1"] == 2
    replies["1"] = [PAGE] * 3 + [detail("1")]
    assert fetch_cache.fetch_details([row("1")], limit=1).snapshot() == (0, 1, 0)
    assert calls["1"] == 4
    assert cache.get_detail("1") == detail("1")


def test_rule_id_lookup_rechecks_malformed_xml_without_writing_cache(server, caplog):
    replies, calls, *_ = server
    recovered = detail("2", live="Y")
    replies["72"] = [b"<AdmRulService>", recovered]
    assert api_client.current_detail_by_id("72") == recovered
    assert "LID=72" in caplog.text
    assert calls == {"72": 2}
    assert cache.get_detail("2") is None


def test_listed_revision_recovers_only_its_own_xml_by_rule_id(server, tmp_path):
    replies, calls, history, *_ = server
    history[:] = [row("2", "현행")]
    replies["2"] = [NO_RESULT]
    replies["72"] = [detail("2", live="Y")]
    fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    assert calls["2"] == 4 and calls["72"] == 2
    assert cache.get_detail("2") == replies["72"][0]
    assert checkpoint.get_processed_serials() == {"2"}
    assert snapshot.load_current_snapshot()["rules"] == {"72": "2"}


@pytest.mark.parametrize("alternate", [
    NO_RESULT, detail("1", live="Y"), detail("2", live="Y").replace(b">2<", b">3<"),
    detail("2", live="Y").replace(b"19950501", b"19950502"), detail("2", live="N"),
    detail("2", live="Y").replace("제1조 본문".encode(), b""),
    (206, detail("2", live="Y")), b"<AdmRulService>", PAGE,
], ids=["empty", "other-id", "other-serial", "date", "not-current", "empty-body", "partial", "truncated", "error"])
def test_bad_alternate_cannot_replace_cached_revision(server, alternate):
    replies, calls, *_ = server
    previous = detail("2")
    cache.put_detail("2", previous)
    replies["2"] = [NO_RESULT]
    replies["72"] = [alternate]
    with pytest.raises((RuntimeError, requests.RequestException, ElementTree.ParseError)):
        api_client.get_admrule_detail("2", refresh=True, listing=row("2", "현행"))
    assert calls["72"] >= 1
    assert cache.get_detail("2") == previous
    assert not checkpoint.get_processed_serials()


@pytest.mark.parametrize("warm_cache", [False, True])
def test_rule_id_can_find_an_effective_revision_missing_from_both_lists(server, tmp_path, warm_cache):
    replies, calls, *_ = server
    if warm_cache:
        cache.put_detail("2", detail("2", live="Y"))
        snapshot.write_current_snapshot([row("2", "현행")], history_entries=[])
    replies["2"] = [detail("2")]
    newer = detail("3", live="Y").replace(b">73<", b">72<").replace(b"19950501", b"19950502")
    replies["72"] = replies["3"] = [newer]
    fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=warm_cache, skip_quota_check=True)
    assert calls["72"] == calls["3"] == 1
    assert cache.get_detail("3") == newer
    assert cache.get_detail("2") == detail("2")
    selection = snapshot.load_current_snapshot()
    assert selection["rules"] == {"72": "3"}
    assert selection["conflicts"] == [{"id": "72", "listed_serial": "2", "serial": "3",
                                       "reason": "older_current_list_revision"}]


def test_published_current_reissued_under_another_serial(server, tmp_path, monkeypatch):
    replies, calls, history, current, published = server
    history[:] = current
    original = detail("2", live="Y")
    cache.put_detail("2", original)
    replacement = original.replace(b">2<", b">3<")
    replies["2"] = [NO_RESULT]
    replies["72"] = replies["3"] = [replacement]
    repo = tmp_path / "published"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "initial"], check=True)
    assert update.import_from_cache(repo, commit=True, serials=["2"])["committed"] == 1

    fetch_cache.refresh(published_repo=repo, workers=1, verify_current=True, skip_quota_check=True)
    selection = snapshot.load_current_snapshot()
    assert selection["rules"] == {"72": "3"}
    assert selection["conflicts"] == [{"id": "72", "listed_serial": "2", "serial": "3",
                                       "reason": "reissued_current_revision"}]
    assert calls["2"] == 2 and calls["72"] == calls["3"] == 1
    assert cache.get_detail("2") == original and cache.get_detail("3") == replacement

    monkeypatch.setattr(update, "fetch_all_current", fetch_cache.fetch_all_current)
    assert update.run(repo=repo, workers=1, commit=True)["committed"] == 1
    assert update.run(repo=repo, workers=1, commit=True)["committed"] == 0
    assert update._committed_serials(repo) == {"2", "3"}
    snapshot.require_current_snapshot(repo, snapshot.load_current_snapshot())
    assert cache.get_detail("2") == original and cache.get_detail("3") == replacement

    # Once both inventories catch up, the old XML moves to the history archive.
    published.add("3")
    current[0]["행정규칙일련번호"] = "3"
    checks = calls["2"]
    fetch_cache.refresh(published_repo=repo, workers=1, skip_quota_check=True)
    assert snapshot.load_current_snapshot()["conflicts"] == []
    assert calls["2"] == checks
    assert (cache.CACHE_DIR / "retired" / "2.xml").read_bytes() == original
    assert cache.get_detail("3") == replacement


@pytest.mark.parametrize("fault", [
    "unpublished", "not-current", "issuance", "agency", "missing-number", "different-bytes",
    "wrong-id", "other-cache", "future", "malformed", "missing-alternate", "nul", "earlier", "prior-number",
])
def test_unconfirmed_reissue_preserves_previous_snapshot(server, tmp_path, fault):
    replies, _, history, current, published = server
    history[:] = current
    original = detail("2", live="Y")
    if fault == "future":
        original = original.replace(b"19950501", b"20990101")
        current[0].update({"발령일자": "20990101", "시행일자": "20990101"})
    if fault == "missing-number":
        current[0]["발령번호"] = ""
    if fault == "prior-number":
        original = original.replace(b">31<", b">30<")
    cache.put_detail("2", original)
    before = snapshot.write_current_snapshot(current, history_entries=history)
    replacement = original.replace(b">2<", b">3<")
    if fault == "unpublished":
        published.clear()
    elif fault == "issuance":
        replacement = replacement.replace(b">31<", b">33<")
    elif fault == "prior-number":
        replacement = replacement.replace(b">30<", b">31<")
    elif fault == "earlier":
        replacement = replacement.replace(b">3<", b">1<")
    elif fault == "agency":
        replacement = replacement.replace("국무총리".encode(), "교육부".encode())
    elif fault == "not-current":
        replacement = replacement.replace(b">Y<", b">N<")
    elif fault == "wrong-id":
        replacement = replacement.replace(b">72<", b">73<")
    elif fault == "other-cache":
        cache.put_detail("3", detail("3"))
    elif fault == "nul":
        replacement = replacement.replace("CDATA[서식".encode(), b"CDATA[\0")
    replies["2"] = [b"<AdmRulService>" if fault == "malformed" else NO_RESULT]
    replies["72"] = [replacement]
    replies["3"] = [NO_RESULT if fault == "missing-alternate" else
                    replacement + (b" " if fault == "different-bytes" else b"")]

    with pytest.raises(ElementTree.ParseError if fault == "malformed" else api_client.SourceChanged):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=True, skip_quota_check=True)
    assert snapshot.load_current_snapshot() == before
    assert cache.get_detail("2") == original
    assert cache.get_detail("3") == (detail("3") if fault == "other-cache" else None)


@pytest.mark.parametrize("fault", [
    None, "unpublished", "no-file", "body", "history", "truncated", "current", "number", "agency", "different-id",
    "revised", "future", "generation", "title-result", "lid-mismatch", "malformed", "mixed", "other-history",
])
def test_keep_only_an_unchanged_published_enactment_while_detail_is_unavailable(server, tmp_path, monkeypatch, fault):
    replies, calls, history, current, published = server
    entry = current[0]
    entry.update({"행정규칙종류": "국무총리훈령", "생성일자": "19950502", "제개정구분명": "제정"})
    raw = detail("2", live="Y").replace("<현행여부>".encode(), "<생성일자>19950502</생성일자><현행여부>".encode())
    if fault == "unpublished":
        published.clear()
    if fault == "revised":
        entry["제개정구분코드"] = "200402"
        raw = raw.replace(b"200401", b"200402")
    if fault == "future":
        entry["시행일자"] = "20990101"
        raw = raw.replace("<시행일자>19950501".encode(), "<시행일자>20990101".encode())
    if fault == "generation":
        entry["생성일자"] = "19950503"
    history[:] = [entry.copy()]
    if fault == "other-history":
        history.append({**entry, "행정규칙일련번호": "1", "현행연혁구분": "연혁", "발령일자": "19920101"})
    cache.put_detail("2", raw)
    repo = tmp_path / "published"
    path = repo / "rule" / "본문.md"
    path.parent.mkdir(parents=True)
    if fault != "no-file":
        path.write_bytes(xml_to_markdown(raw).encode() + (b" " if fault == "body" else b""))
    replies["2"] = replies["72"] = replies["규칙 2"] = [NO_RESULT]
    if fault == "title-result":
        replies["규칙 2"] = [raw]
    if fault == "lid-mismatch":
        replies["72"] = [raw.replace(b">31<", b">32<")]
    if fault == "malformed":
        replies["규칙 2"] = [b"<broken>"]
    if fault == "mixed":
        replies["2"] = [b"<broken>", NO_RESULT]
    queries = []

    def search(*, query, history):
        assert query == entry["행정규칙명"]
        queries.append(history)
        rows = [entry.copy()]
        if fault == "history" and history:
            rows.append(row("1"))
        if fault == "current" and not history:
            rows.clear()
        if fault in {"number", "agency", "different-id"} and history:
            rows[0][{"number": "발령번호", "agency": "소관부처명", "different-id": "행정규칙ID"}[fault]] = "99"
        return {"totalCnt": len(rows) + (fault == "truncated"), "admrules": rows}

    monkeypatch.setattr(api_client, "search_admrules", search)
    before = snapshot.write_current_snapshot(current, history_entries=history)
    if fault:
        with pytest.raises(ElementTree.ParseError if fault == "malformed" else api_client.SourceChanged):
            snapshot.write_current_snapshot(current, history_entries=history, repo=repo, workers=1,
                                            published_serials=published, verify_current=True)
        assert snapshot.load_current_snapshot() == before and cache.get_detail("2") == raw
        return
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    for full in (True, False):
        fetch_cache.refresh(published_repo=repo, workers=1, verify_current=full, skip_quota_check=True)
        selected = snapshot.load_current_snapshot()
        assert selected["rules"] == {"72": "2"} and not selected["excluded"]
        assert selected["conflicts"] == [{"id": "72", "serial": "2", "reason": "listed_detail_unavailable"}]
        assert cache.get_detail("2") == raw and path.read_bytes() == xml_to_markdown(raw).encode()
    assert summary.read_text().count("72/2") == 2
    assert queries == [False, True] * 2
    assert calls == {"2": 4, "72": 2, "규칙 2": 2}
    replies["2"] = [raw]
    fetch_cache.refresh(published_repo=repo, workers=1, skip_quota_check=True)
    assert calls["2"] == 5 and not snapshot.load_current_snapshot()["conflicts"]


def _restored_rule(server):
    replies, _, history, current, published = server
    listed = detail("2", live="Y").replace("<현행여부>".encode(), "<생성일자>20230605</생성일자><현행여부>".encode())
    earlier = (listed.replace(b">2<", b">1<").replace(b">31<", b">27<").replace(b"19950501", b"19940103")
               .replace(b"20230605", b"20010611").replace(b">Y<", b">N<"))
    restored = earlier.replace(b"20010611", b"20240131").replace(b">N<", b">Y<")
    current[0]["생성일자"] = "20230605"
    history[0].update({"행정규칙ID": "72", "행정규칙명": "규칙 2", "발령일자": "19940103", "시행일자": "19940103", "발령번호": "27"})
    published.add("1")
    cache.put_detail("2", listed)
    cache.put_detail("1", earlier)
    replies["2"] = [NO_RESULT]
    replies["72"] = replies["1"] = replies["규칙 2"] = [restored]
    return listed, earlier, restored


def test_restored_earlier_issue_rechecks_all_three_lookups_and_keeps_both_events(server, tmp_path, monkeypatch):
    listed, earlier, restored = _restored_rule(server)
    replies, calls, history, current, published = server
    repo = tmp_path / "published"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "initial"], check=True)
    assert update.import_from_cache(repo, commit=True, serials=["1", "2"])["committed"] == 2
    before = snapshot.write_current_snapshot(current, history_entries=history)
    snapshot.require_current_snapshot(repo, before)
    fetch_cache.refresh(published_repo=repo, workers=1, verify_current=True, skip_quota_check=True)
    selected = snapshot.load_current_snapshot()
    assert selected["rules"] == {"72": "1"}
    assert selected["conflicts"] == [{"id": "72", "listed_serial": "2", "serial": "1",
                                      "reason": "restored_current_revision"}]
    assert calls == {"2": 2, "72": 1, "1": 1, "규칙 2": 1}
    assert cache.get_detail("1") == restored and cache.get_detail("2") == listed
    archive = cache.CACHE_DIR / "superseded" / "1" / f"{hashlib.sha256(earlier).hexdigest()}.xml"
    assert archive.read_bytes() == earlier
    # A transient empty LID response during the daily update must trigger a live recheck.
    replies["72"] = [restored, NO_RESULT, restored]
    monkeypatch.setattr(update, "fetch_all_current", lambda **kw: [] if kw.get("date_range") else current)
    with pytest.raises(snapshot.RebuildRequired):
        update.run(repo=repo, workers=1, commit=True)
    assert update._committed_serials(repo) == published
    snapshot.require_current_snapshot(repo, before)
    assert snapshot.load_current_snapshot() == selected and calls["규칙 2"] == 2
    assert calls["2"] == 6 and calls["72"] == 3
    replies["2"] = [listed]
    assert update.run(repo=repo, workers=1, commit=True)["committed"] == 0
    assert snapshot.load_current_snapshot()["rules"] == {"72": "2"}
    assert snapshot.load_current_snapshot()["conflicts"] == []


def test_restored_earlier_issue_can_be_confirmed_after_a_list_restart(server, tmp_path):
    _, _, restored = _restored_rule(server)
    replies, calls, _, _, _ = server
    replies["72"] = [NO_RESULT, restored]
    fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=True, skip_quota_check=True)
    assert snapshot.load_current_snapshot()["rules"] == {"72": "1"}
    assert calls == {"2": 4, "72": 2, "1": 1, "규칙 2": 1}


@pytest.mark.parametrize("fault", [None, "generation", "history", "number", "other-list", "duplicate",
                                   "truncated", "stale", "body", "title"])
def test_restoration_from_a_cache_older_than_the_intervening_issue(server, tmp_path, monkeypatch, fault):
    listed, earlier, restored = _restored_rule(server)
    replies, calls, history, current, _ = server
    earlier = earlier.replace(b">N<", b">Y<")
    if fault == "stale":
        earlier = earlier.replace(b"20010611", b"20230605")
    if fault == "body":
        earlier = earlier.replace("본문".encode(), "변경".encode())
    if fault == "title":
        replies["규칙 2"] = [restored + b" "]
    cache.put_detail("1", earlier)
    previous = snapshot.write_current_snapshot(current, history_entries=history)
    # The cached Y predates both the later issue and the earlier one's transition to history.
    old = {**history[0], "생성일자": "20230605"}
    rows = [old, current[0].copy()]
    if fault == "generation":
        old["생성일자"] = "20230604"
    if fault == "history":
        old["현행연혁구분"] = "현행"
    if fault == "number":
        old["발령번호"] = "26"
    if fault == "other-list":
        rows[1]["행정규칙일련번호"] = "3"
    if fault == "duplicate":
        rows.append(old)

    def search(*, query, history):
        assert history and query == "규칙 2"
        return {"totalCnt": len(rows) + (fault == "truncated"), "admrules": rows}

    monkeypatch.setattr(api_client, "search_admrules", search)
    if fault:
        with pytest.raises(api_client.NoResultError):
            fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=True, skip_quota_check=True)
        assert snapshot.load_current_snapshot() == previous
        assert cache.get_detail("1") == earlier and cache.get_detail("2") == listed
        assert not list(cache.superseded_details("1"))
        return
    for full in (True, False):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=full, skip_quota_check=True)
        assert snapshot.load_current_snapshot()["rules"] == {"72": "1"}
        assert cache.get_detail("1") == restored and cache.get_detail("2") == listed
        assert list(cache.superseded_details("1")) == [earlier]
    assert calls == {"2": 4, "1": 2, "72": 2, "규칙 2": 2}


@pytest.mark.parametrize("fault", [
    None, "title", "agency", "type", "missing", "extra", "generation", "intervening", "stale", "title-lookup",
    "other-current", "invalid-date", "new-generation", "split-history",
])
def test_restoration_after_an_agency_prefix_change(server, tmp_path, monkeypatch, fault):
    listed, earlier, restored = _restored_rule(server)
    replies, _, history, current, _ = server
    title, old_title = "(국무총리) 규칙 2", "(구기관) 규칙 2"
    if fault == "title":
        old_title += " 별도"
    if fault == "agency":
        title = "(다른기관) 규칙 2"
    listed = listed.replace("규칙 2".encode(), title.encode()).replace(b"19950501", b"20230601")
    earlier = earlier.replace("규칙 2".encode(), old_title.encode()).replace(b">N<", b">Y<")
    restored = restored.replace("규칙 2".encode(), old_title.encode())
    if fault == "stale":
        earlier = earlier.replace(b"20010611", b"20230602")
    current[0].update({"행정규칙명": title, "행정규칙종류": "국무총리훈령", "발령일자": "20230601", "시행일자": "20230601"})
    history[1] = current[0].copy()
    history[0].update({"행정규칙명": old_title, "행정규칙종류": "구기관훈령", "생성일자": "20230604"})
    cache.put_detail("1", earlier)
    cache.put_detail("2", listed)
    replies[old_title] = [restored + (b" " if fault == "title-lookup" else b"")]
    replies["72"] = replies["1"] = [restored]
    previous = snapshot.write_current_snapshot(current, history_entries=history)
    queries = []

    def search(*, query, history):
        assert history
        queries.append(query)
        rows = [row.copy() for row in server[2]]
        rows.append({**rows[0], "행정규칙일련번호": "0", "발령일자": "19910101", "생성일자": "19940104"})
        if fault == "other-current":
            rows[-1]["현행연혁구분"] = "현행"
        if fault == "invalid-date":
            rows[-1]["발령일자"] = ""
        if fault == "new-generation":
            rows[1]["생성일자"] = "20230606"
        if fault == "split-history" and query == old_title:
            rows[-1]["발령번호"] = "33"
        if fault == "type":
            rows[0]["행정규칙종류"] = "다른기관훈령"
        if fault == "generation":
            rows[0]["생성일자"] = "20230531"
        if fault == "intervening":
            rows.append({**rows[0], "행정규칙일련번호": "3", "생성일자": "20230603"})
        if fault == "missing" and query == old_title:
            rows.pop(1)
        return {"totalCnt": len(rows) + (fault == "extra" and query == old_title), "admrules": rows}

    monkeypatch.setattr(api_client, "search_admrules", search)
    if fault:
        with pytest.raises(api_client.NoResultError):
            fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=True, skip_quota_check=True)
        assert snapshot.load_current_snapshot() == previous
        assert cache.get_detail("1") == earlier and cache.get_detail("2") == listed
        assert not list(cache.superseded_details("1"))
        return
    for full in (True, False):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=full, skip_quota_check=True)
        assert snapshot.load_current_snapshot()["rules"] == {"72": "1"}
        assert cache.get_detail("1") == restored and cache.get_detail("2") == listed
        assert list(cache.superseded_details("1")) == [earlier]
    assert queries == [title, old_title] * 2


@pytest.mark.parametrize("fault", [
    None, "agency", "number", "split-pair", "missing", "type", "prefix", "suffix", "heading", "generation",
    "extra", "truncated", "stale", "wrong-issue", "other-current", "title", "empty", "duplicate",
])
def test_restoring_a_joint_issue_after_a_ministry_change(server, tmp_path, monkeypatch, fault):
    listed, earlier, restored = _restored_rule(server)
    replies, _, history, current, _ = server
    listed = listed.replace(b"19950501", b"20230601")
    current[0].update({"행정규칙종류": "국무총리훈령", "발령일자": "20230601", "시행일자": "20230601"})
    history[1] = current[0].copy()
    history[0].update({"소관부처명": "국무총리,다른부", "발령번호": "27,15", "생성일자": "20230604",
                       "행정규칙종류": "구기관훈령,다른부훈령"})
    heading = "\u2299구기관 훈령 제27호" if fault != "heading" else "본문 속 구기관 훈령 제27호"
    addition = f"<개정문><개정문내용>\n{heading}\n\n원문</개정문내용></개정문></AdmRulService>".encode()
    earlier = earlier.replace(b">N<", b">Y<").replace(b"</AdmRulService>", addition)
    restored = restored.replace(b"</AdmRulService>", addition)
    if fault == "stale":
        earlier = earlier.replace(b"20010611", b"20230602")
    cache.put_detail("1", earlier)
    cache.put_detail("2", listed)
    replies["72"] = replies["1"] = replies["규칙 2"] = [restored]
    previous = snapshot.write_current_snapshot(current, history_entries=history)

    def search(*, query, history):
        assert history and query == "규칙 2"
        old, latest = [v.copy() for v in server[2]]
        old.update({
            "agency": {"소관부처명": "다른부,국무총리"}, "number": {"발령번호": "15,27"},
            "split-pair": {"발령번호": "27"}, "missing": {"행정규칙종류": "구기관훈령"},
            "type": {"행정규칙종류": "구기관고시,다른부훈령"}, "prefix": {"행정규칙종류": "다른기관훈령,다른부훈령"},
            "suffix": {"행정규칙종류": "구기관훈령,다른부고시"}, "generation": {"생성일자": "20230531"},
            "wrong-issue": {"행정규칙일련번호": "11"}, "other-current": {"현행연혁구분": "현행"},
            "title": {"행정규칙명": "다른 규칙"}, "empty": {"발령번호": "27,"},
            "duplicate": {"소관부처명": "국무총리,국무총리"},
        }.get(fault, {}))
        rows = [old, latest]
        if fault == "extra":
            rows.append({**old, "행정규칙일련번호": "3", "발령일자": "20230501"})
        return {"admrules": rows, "totalCnt": len(rows) + (fault == "truncated")}

    monkeypatch.setattr(api_client, "search_admrules", search)
    if fault:
        with pytest.raises(api_client.NoResultError):
            fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=True, skip_quota_check=True)
        assert snapshot.load_current_snapshot() == previous and not list(cache.superseded_details("1"))
        assert cache.get_detail("1") == earlier and cache.get_detail("2") == listed
        return
    for full in (True, False):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=full, skip_quota_check=True)
        assert snapshot.load_current_snapshot()["rules"] == {"72": "1"}
        assert cache.get_detail("1") == restored and cache.get_detail("2") == listed
        assert list(cache.superseded_details("1")) == [earlier]


@pytest.mark.parametrize("fault", [
    None, "available", "second-available", "middle-unpublished", "missing-cache", "type", "foreign",
    "wrong-generation", "wrong-number", "same-date", "late-history", "stale", "missing-history", "extra-current",
    "malformed", "wrong-serial", "missing-body", "history-only",
])
def test_restoration_past_an_unavailable_intermediate_issuance(server, tmp_path, monkeypatch, fault):
    listed, prior, restored = _restored_rule(server)
    replies, calls, history, current, published = server
    prior = prior.replace(b">N<", b">Y<")
    if fault == "stale":
        prior = prior.replace(b"20010611", b"20230510")
    # Serial 1 was current until 2, which was current until 3. The list still selects 3.
    middle = listed.replace(b"19950501", b"20230501").replace(b"20230605", b"20230502")
    if fault == "missing-body":
        middle = middle.split("<조문내용>".encode())[0] + b"</AdmRulService>"
    if fault == "history-only":
        middle = middle.replace(b">Y<", b">N<")
    listed = listed.replace(b">2<", b">3<").replace(b">31<", b">32<").replace(b"19950501", b"20230601")
    history[0]["생성일자"] = "20230502"
    history[1].update({"현행연혁구분": "연혁", "발령일자": "20230501", "시행일자": "20230501", "생성일자": "20230603"})
    current[0].update({"행정규칙일련번호": "3", "발령일자": "20230601", "시행일자": "20230601", "발령번호": "32"})
    history.append(current[0].copy())
    published.add("3")
    cache.put_detail("1", prior)
    cache.put_detail("2", middle)
    cache.put_detail("3", listed)
    replies["3"] = [NO_RESULT]
    replies["2"] = [NO_RESULT]
    rows = [x.copy() for x in history]
    if fault == "available":
        replies["2"] = [middle]
    if fault == "second-available":
        replies["2"] = [NO_RESULT, middle]
    if fault == "malformed":
        replies["2"] = [NO_RESULT, b"<broken>"]
    if fault == "wrong-serial":
        rows[1]["행정규칙일련번호"] = "1"
    if fault == "middle-unpublished":
        published.remove("2")
    if fault == "missing-cache":
        monkeypatch.setattr(cache, "get_detail", lambda n, get=cache.get_detail: None if n == "2" else get(n))
    if fault == "type":
        rows[1]["행정규칙종류"] = "예규"
    if fault == "foreign":
        rows[1]["소관부처명"] = "다른부처"
    if fault == "wrong-generation":
        rows[0]["생성일자"] = "20230503"
    if fault == "wrong-number":
        rows[1]["발령번호"] = "77"
    if fault == "same-date":
        rows[1]["발령일자"] = "20230601"
    if fault == "late-history":
        rows[1]["생성일자"] = "20230606"
    if fault == "missing-history":
        rows[1].pop("생성일자")
    if fault == "extra-current":
        rows[1]["현행연혁구분"] = "현행"
    monkeypatch.setattr(api_client, "search_admrules", lambda **kw: {"totalCnt": len(rows), "admrules": rows[::-1]})
    before = snapshot.write_current_snapshot(current, history_entries=history)
    if fault:
        with pytest.raises(ElementTree.ParseError if fault == "malformed" else api_client.NoResultError):
            snapshot.write_current_snapshot(current, history_entries=history, repo=tmp_path, workers=1,
                                            published_serials=published, verify_current=True)
        assert snapshot.load_current_snapshot() == before
        assert cache.get_detail("1") == prior and cache.get_detail("3") == listed
        assert not list(cache.superseded_details("1"))
        return
    for full in (True, False):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=full, skip_quota_check=True)
        assert snapshot.load_current_snapshot()["rules"] == {"72": "1"}
        assert cache.get_detail("1") == restored and cache.get_detail("2") == middle and cache.get_detail("3") == listed
        assert list(cache.superseded_details("1")) == [prior]
    assert calls == {"3": 4, "2": 4, "72": 2, "1": 2, "규칙 2": 2}


@pytest.mark.parametrize("fault", [
    "unpublished", "stale", "future", "missing-date", "different-id", "title-lookup", "serial-lookup",
    "body-change", "repeal", "already-current", "no-proof", "agency", "unknown-status", "malformed",
    "missing-title", "bad-archive", "changed-list", "ambiguous-flag", "missing-listed-date",
])
def test_unverified_earlier_issue_cannot_replace_a_listed_revision(server, tmp_path, monkeypatch, fault):
    listed, earlier, restored = _restored_rule(server)
    replies, _, history, current, published = server
    if fault == "unpublished":
        published.remove("1")
        history.pop(0)
    if fault in {"stale", "future", "missing-date"}:
        restored = restored.replace(b"20240131", {"stale": b"20230501", "future": b"20990101", "missing-date": b""}[fault])
    if fault == "changed-list":
        current[0]["생성일자"] = "20230301"
    if fault == "missing-listed-date":
        current[0].pop("생성일자")
    if fault == "ambiguous-flag":
        earlier, restored = (v.replace("<현행여부>".encode(), "<현행여부>N</현행여부><현행여부>".encode())
                             for v in (earlier, restored))
    if fault == "body-change":
        restored = restored.replace("본문".encode(), "변경".encode())
    if fault in {"repeal", "agency", "different-id"}:
        a, b = {"repeal": ("200401", "200404"), "agency": ("국무총리", "교육부"), "different-id": (">72<", ">73<")}[fault]
        earlier, restored = (v.replace(a.encode(), b.encode()) for v in (earlier, restored))
        if fault == "different-id":
            history[0]["행정규칙ID"] = "73"
    if fault in {"already-current", "unknown-status", "no-proof"}:
        earlier = restored if fault == "no-proof" else earlier.replace(b">N<", b">Y<" if fault == "already-current" else b">?<")
    if fault == "already-current":
        monkeypatch.setattr(api_client, "search_admrules", lambda **kw: {"totalCnt": len(history), "admrules": history})
    if fault == "malformed":
        replies["2"] = [b"<AdmRulService>"]
    if fault == "bad-archive":
        archive = cache.CACHE_DIR / "superseded" / "1"
        archive.mkdir(parents=True)
        (archive / "wrong.xml").write_bytes(earlier)
        earlier = restored
    cache.put_detail("1", earlier)
    replies["72"] = [restored]
    replies["1"] = [restored + (b" " if fault == "serial-lookup" else b"")]
    replies["규칙 2"] = [restored + (b" " if fault == "title-lookup" else b"")]
    if fault == "missing-title":
        replies["규칙 2"] = [NO_RESULT]
    before = snapshot.write_current_snapshot(current, history_entries=history)
    with pytest.raises(ElementTree.ParseError if fault == "malformed" else api_client.SourceChanged):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=True, skip_quota_check=True)
    assert snapshot.load_current_snapshot() == before
    assert cache.get_detail("1") == earlier and cache.get_detail("2") == listed
    assert (cache.CACHE_DIR / "superseded").exists() == (fault == "bad-archive")


@pytest.mark.parametrize("fault", ["unlisted", "mismatch", "another-date", "listed-date", "repeal", "two-current", "future"])
def test_earlier_issue_cannot_displace_a_listing_without_confirmed_activation(server, tmp_path, fault):
    replies, _, history, current, published = server
    cache.put_detail("2", detail("2", live="Y"))
    previous = snapshot.write_current_snapshot(current, history_entries=[])
    effective = "20991231" if fault == "future" else "19950502"
    candidate = {**row("1"), "행정규칙ID": "72", "발령일자": "19950319", "시행일자": effective}
    if fault != "unlisted":
        current.append(candidate)
        published.add("1")
    history[:] = current
    earlier = detail("1", live="Y").replace(b">71<", b">72<").replace(b"19950501", b"19950319")
    earlier = earlier.replace("시행일자>19950319".encode(), f"시행일자>{effective}".encode())
    if fault == "another-date":
        earlier = earlier.replace(b"19950502", b"19950503")
    if fault == "repeal":
        earlier = earlier.replace(b"200401", b"200404")
    listed = detail("2", live="Y" if fault == "two-current" else "N")
    if fault == "listed-date":
        listed = listed.replace("시행일자>19950501".encode(), "시행일자>19950503".encode())
    replies["2"] = [listed]
    replies["1"] = [earlier]
    replies["72"] = [earlier.replace("본문".encode(), "다른 본문".encode()) if fault == "mismatch" else earlier]
    with pytest.raises(api_client.SourceChanged):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=True, skip_quota_check=True)
    assert snapshot.load_current_snapshot() == previous


@pytest.mark.parametrize("in_history", [False, True])
def test_confirmed_future_detail_keeps_the_current_list_selection(server, tmp_path, in_history):
    replies, calls, history, current, _ = server
    history[:] = current
    if in_history:
        history.append({**row("3"), "행정규칙ID": "72", "발령일자": "19950502", "시행일자": "20991231"})
    cache.put_detail("2", detail("2", live="Y"))
    snapshot.write_current_snapshot(current, history_entries=current)
    replies["2"] = [detail("2")]
    future = detail("3", live="Y").replace(b">73<", b">72<").replace(b"19950501", b"19950502")
    future = future.replace("시행일자>19950502".encode(), "시행일자>20991231".encode())
    replies["72"] = replies["3"] = [future]

    fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=True, skip_quota_check=True)

    assert calls["72"] == 1 and calls["3"] == 1 + int(in_history)
    selection = snapshot.load_current_snapshot()
    assert selection["rules"] == {"72": "2"}
    assert selection["conflicts"] == [{"id": "72", "serial": "2", "reason": "current_list_detail_disagreement"}]
    assert cache.get_detail("2") == detail("2")
    assert cache.get_detail("3") == (future if in_history else None)


@pytest.mark.parametrize("fault", ["different-body", "future-issue", "future-mismatch", "repeal", "no-date", "nul", "old-id"])
def test_rule_id_discovery_requires_independent_serial_confirmation(server, tmp_path, fault):
    replies, *_ = server
    cache.put_detail("2", detail("2", live="Y"))
    previous = snapshot.write_current_snapshot([row("2", "현행")], history_entries=[])
    replies["2"] = [detail("2")]
    newer = detail("3", live="Y").replace(b">73<", b">72<").replace(b"19950501", b"19950502")
    if fault == "future-issue":
        newer = newer.replace(b"19950502", b"20991231")
    elif fault == "future-mismatch":
        newer = newer.replace("시행일자>19950502".encode(), "시행일자>20991231".encode())
    elif fault == "repeal":
        newer = newer.replace(b"200401", b"200404")
    elif fault == "no-date":
        newer = newer.replace("시행일자>19950502".encode(), "시행일자>".encode())
    elif fault == "nul":
        newer = newer.replace("CDATA[서식".encode(), b"CDATA[\0")
    elif fault == "old-id":
        cache.put_detail("3", detail("3"))
    replies["72"] = [newer]
    mismatch = fault in {"different-body", "future-mismatch"}
    replies["3"] = [newer.replace("본문".encode(), "다른 본문".encode()) if mismatch else newer]
    with pytest.raises(api_client.SourceChanged):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, verify_current=True, skip_quota_check=True)
    assert snapshot.load_current_snapshot() == previous
    assert cache.get_detail("3") == (detail("3") if fault == "old-id" else None)


def test_daily_import_commits_a_confirmed_successor_once(server, tmp_path, monkeypatch):
    replies, _, history, current, _ = server
    history[:] = current
    monkeypatch.setattr(update, "fetch_all_current", fetch_cache.fetch_all_current)
    replies["2"] = [detail("2")]
    newer = detail("3", live="Y").replace(b">73<", b">72<").replace(b"19950501", b"19950502")
    replies["72"] = replies["3"] = [newer]
    repo = tmp_path / "published"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "initial"], check=True)
    assert update.run(repo=repo, workers=1, commit=True)["committed"] == 2
    assert update._committed_serials(repo) == {"2", "3"}
    snapshot.require_current_snapshot(repo, snapshot.load_current_snapshot())
    assert update.run(repo=repo, workers=1, commit=True)["committed"] == 0


@pytest.mark.parametrize("failure", [b"<AdmRulService>", PAGE, (404, b"")], ids=["xml", "parser-page", "404"])
def test_duplicate_across_lists_uses_verified_current_lookup(server, failure):
    replies, calls, *_ = server
    replies["2"] = [failure]
    replies["72"] = [detail("2", live="Y")]
    counts = fetch_cache.fetch_details([row("2"), row("2", "현행")], workers=1, refresh_current=True)
    assert counts.snapshot() == (0, 1, 0)
    assert calls == {"2": 2, "72": 1}
    assert cache.get_detail("2") == replies["72"][0]


@pytest.mark.parametrize("failure", [PAGE, (404, b"")], ids=["parser-page", "404"])
@pytest.mark.parametrize("alternate", [NO_RESULT, detail("3", live="Y").replace(b">73<", b">72<"),
                                      detail("2", live="Y").replace("국무총리".encode(), "법무부".encode())],
                         ids=["missing", "other-serial", "other-agency"])
def test_detail_errors_cannot_promote_a_different_or_missing_issuance(server, failure, alternate):
    replies, calls, *_ = server
    previous = detail("2")
    cache.put_detail("2", previous)
    replies["2"] = [failure]
    replies["72"] = [alternate]
    with pytest.raises((api_client.UpstreamXMLFailure, requests.HTTPError)):
        api_client.get_admrule_detail("2", refresh=True, listing=row("2", "현행"))
    assert calls == {"2": 2, "72": 1}
    assert cache.get_detail("2") == previous


@pytest.mark.parametrize("direct", [True, False])
def test_current_identity_mismatch_in_a_warm_cache_is_revalidated(server, direct):
    replies, calls, *_ = server
    wrong = detail("2", live="Y").replace(b">72<", b">77<")
    cache.put_detail("2", wrong)
    if direct:
        api_client.get_admrule_detail("2", listing=row("2", "현행"))
    else:
        fetch_cache.fetch_details([row("2", "현행")], workers=1, refresh_current=True)
    assert calls == {"2": 1} and cache.get_detail("2") == replies["2"][0]
    saved = cache.CACHE_DIR / "superseded" / "2" / (hashlib.sha256(wrong).hexdigest() + ".xml")
    assert saved.read_bytes() == wrong


def test_concurrent_missing_current_serials_are_retried_together(server, tmp_path):
    replies, calls, history, current, published = server
    published.add("3")
    history[:] = current[:] = [row(i, "현행") for i in sorted(published)]
    for i in published:
        cache.put_detail(i, detail(i, live="Y"))
        replies[i] = replies["7" + i] = [NO_RESULT]
    with pytest.raises(api_client.NoResultError) as exc:
        fetch_cache.refresh(published_repo=tmp_path, workers=2, skip_quota_check=True, verify_current=True)
    assert exc.value.serials == published
    assert calls == {"2": 6, "3": 6, "72": 3, "73": 3}
    assert not snapshot.load_current_snapshot()


def test_refresh_restarts_on_transient_identity_change_in_detail_worker(server, tmp_path):
    replies, calls, history, current, _ = server
    history[:] = current
    original = detail("2", live="Y")
    replies["2"] = [original.replace(b">72<", b">77<"), original]
    fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    # First conflict, fresh collection, then the selected body recheck.
    assert calls == {"2": 3}
    assert cache.get_detail("2") == original
    assert snapshot.load_current_snapshot()["rules"] == {"72": "2"}


def test_daily_update_enforces_the_http_guard_in_worker_threads(server, tmp_path, monkeypatch):
    _, calls, *_ = server
    monkeypatch.setattr(update, "fetch_all_current", lambda **kw: [row("2")])

    def deny(**kwargs):
        raise fetch_cache.DailyQuotaExhausted("too many", "2027-01-02")

    monkeypatch.setattr(fetch_cache, "ensure_headroom", deny)
    with pytest.raises(fetch_cache.DailyQuotaExhausted):
        update.run(repo=tmp_path, limit=1)
    assert not calls
    assert api_client.request_guard.get() is None


@pytest.mark.parametrize("failure", [requests.ReadTimeout(), requests.ConnectionError(), (502, b"")])
def test_current_rule_transport_error_can_recover_by_verified_lid(server, failure):
    replies, calls, *_ = server
    replies["2"] = [failure]
    replies["72"] = [detail("2", live="Y")]
    assert api_client.get_admrule_detail("2", listing=row("2", "현행")) == replies["72"][0]
    assert calls == {"2": 2, "72": 1}


def test_interrupted_attempts_cannot_replace_either_of_two_required_responses(server, monkeypatch):
    replies, calls, *_ = server
    monkeypatch.setattr(api_client, "MAX_RETRIES", 3)
    replies["1"] = [requests.ReadTimeout(), PAGE, requests.ConnectionError(), PAGE]
    with pytest.raises(api_client.UpstreamXMLFailure):
        api_client.get_admrule_detail("1")
    assert calls == {"1": 4}
    assert cache.get_detail("1") is None
