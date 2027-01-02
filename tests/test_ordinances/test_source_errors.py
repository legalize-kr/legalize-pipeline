"""Exercise the real HTTP, detail cache and history batch paths with synthetic serials."""

import sys

import pytest
import requests

from ordinances import api_client, cache, checkpoint, fetch_cache, source_errors


def entry(serial, identity="10", date="20041201", kind="일부개정"):
    return {"자치법규일련번호": serial, "자치법규ID": identity, "지자체기관명": "테스트군",
            "자치법규종류": "규칙", "공포일자": date, "제개정구분명": kind}


OLD = entry("123456")
CURRENT = entry("123457", date="20060322")
CONTROL = entry("234567", "20")


def page(serial="123456", code="0x0"):
    return f"""<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml">
<head><title>Error</title><script>
alert("언마샬링 중 에러 발생 : javax.xml.bind.UnmarshalException
 - with linked exception:
[org.xml.sax.SAXParseException; systemId: file:/SERVER/ORDIN/OrdinInfo/123000/{serial}_KO.xml; lineNumber: 397; columnNumber: 35; An invalid XML character (Unicode: {code}) was found in the CDATA section.]");
history.back();
</script></head><body></body></html>""".encode()


def detail(row, text="제1조 원문"):
    return ("<LawService>" + "".join(f"<{k}>{v}</{k}>" for k, v in row.items())
            + f"<조><조문번호>1</조문번호><조내용>{text}</조내용></조></LawService>").encode()


def response(body, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = body
    return result


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)
    for name, value in {"CACHE_DIR": tmp_path, "HISTORY_DIR": tmp_path / "history",
                        "HISTORY_LIST_PATH": tmp_path / "history.json"}.items():
        monkeypatch.setattr(cache, name, value)
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr(fetch_cache, "append_failure", lambda row: None)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_client, "MAX_RETRIES", 1)
    monkeypatch.setattr(api_client, "BACKOFF_BASE_SECONDS", 0)
    monkeypatch.setattr(api_client._throttle, "wait", lambda: None)
    monkeypatch.setattr(source_errors, "published_serials", lambda repo: {"123457"})
    history = [OLD, CURRENT, CONTROL]
    current = [CURRENT, CONTROL]
    replies = {"123456": page(), "123457": detail(CURRENT), "234567": detail(CONTROL)}
    calls = []

    def get(url, params, **kwargs):
        if url.endswith("lawSearch.do"):
            rows = history if params["nw"] == "2" else current
            # The live list has flat metadata rows. Articles only appear in detail XML.
            payload = "".join("<law>" + "".join(f"<{k}>{v}</{k}>" for k, v in row.items()) + "</law>" for row in rows)
            return response(f"<OrdinSearch><totalCnt>{len(rows)}</totalCnt><page>1</page>{payload}</OrdinSearch>".encode())
        key = params.get("MST") or "ID:" + params["ID"]
        if params["type"] == "JSON":
            key = "JSON:" + key
        calls.append(key)
        body = replies[key]
        if isinstance(body, list):
            body = body.pop(0)
        return body if isinstance(body, requests.Response) else response(body)

    monkeypatch.setattr("core.http.requests.get", get)

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--history", "--workers", "1",
                                         "--skip-quota-check", "--max-new-details", "1", *args])
        fetch_cache.main()

    return run, history, current, replies, calls


@pytest.mark.parametrize("code", ["0x0", "0x5", "0x8", "0xb", "0x19"])
def test_unpublished_history_is_retried_and_raw_recovery_is_preserved(batch, code):
    run, _, _, replies, calls = batch
    replies["123456"] = page(code=code)
    checkpoint.mark_detail_processed("123456")
    checkpoint.mark_detail_processed("999")
    cache.put_detail("10", detail(CURRENT))
    run()
    assert calls.count("123456") == 2
    assert "234567" in calls and "123457" in calls
    assert cache.get_detail("10") == detail(CURRENT)
    assert cache.get_detail("123456", historical=True) is None
    assert cache.get_detail("234567", historical=True) is None
    assert checkpoint.get_processed_ids() == {"999"}
    assert not cache.load_no_result_serials()
    saved = cache.load_unresolved()
    assert set(saved) == {"123456"}
    assert saved["123456"]["sha256"] and saved["123456"]["checked_at"]
    raw = detail(OLD, "제1조  공백 보존&#10;")
    replies["123456"] = raw
    run()
    assert calls.count("123456") == 3
    assert cache.get_detail("123456", historical=True) == raw
    assert cache.load_unresolved() == {}
    assert checkpoint.get_processed_ids() == {"999", "123456"}


@pytest.mark.parametrize("wrong", [b"<html>Maintenance</html>", page("111111"), page(code="0x20"),
                                   page(code="0xa"), page()[:-24], page().replace(b"<body>", b"<body>other"),
                                   page().replace(b"CDATA", b"text"), b"<broken"])
def test_other_errors_do_not_qualify(batch, wrong):
    run, _, _, replies, _ = batch
    replies["123456"] = wrong
    with pytest.raises(SystemExit):
        run()
    assert not cache.load_unresolved()


@pytest.mark.parametrize("second", [page(code="0x1"), response(page(), 500), response(page(), 429)])
def test_changed_responses_fail(batch, second):
    run, _, _, replies, _ = batch
    replies["123456"] = [page(), second] * 2
    with pytest.raises(SystemExit):
        run()
    assert not cache.load_unresolved()


def test_transient_page_followed_by_success(batch):
    run, _, _, replies, _ = batch
    replies["123456"] = [page(), detail(OLD)]
    run()
    assert cache.get_detail("123456", historical=True) == detail(OLD)
    assert not cache.load_unresolved()


def test_empty_body_after_cdata_error_is_not_a_recovery(batch):
    run, _, _, replies, _ = batch
    replies["123456"] = [page(), detail(OLD, "")] * 2
    with pytest.raises(SystemExit):
        run()
    assert cache.get_detail("123456", historical=True) is None
    assert not cache.load_unresolved()


@pytest.mark.parametrize("case", ["current", "published", "repeal", "no_control", "bad_control", "empty_current",
                                  "deferred", "missing_successor", "wrong_id", "empty_control"])
def test_unverified_history_remains_blocking(batch, monkeypatch, case):
    run, history, current, replies, _ = batch
    if case == "current":
        current.append(OLD)
    if case == "published":
        monkeypatch.setattr(source_errors, "published_serials", lambda repo: {"123456"})
    if case == "repeal":
        history[0] = dict(OLD, 제개정구분명="폐지")
    if case == "no_control":
        history.remove(CONTROL)
    if case == "bad_control":
        replies["234567"] = detail(CURRENT)
    if case == "empty_current":
        current.clear()
    if case == "deferred":
        monkeypatch.setattr(fetch_cache.deferred_revisions, "load_entries", lambda: {"123456": OLD})
    if case == "missing_successor":
        replies["123457"] = page("123457")
    if case == "wrong_id":
        replies["123457"] = detail(dict(CURRENT, 자치법규ID="0"))
    if case == "empty_control":
        replies["234567"] = detail(CONTROL, "")
    with pytest.raises((SystemExit, RuntimeError)):
        run()
    assert not cache.load_unresolved() and not cache.load_no_result_serials()


@pytest.mark.parametrize("args", [("--limit", "1"), ("--org", "6110000"), ("--type", "규칙"), ("--skip-list",)])
def test_filtered_or_stale_history_cannot_defer(batch, args):
    run, history, _, _, _ = batch
    cache.put_history_entries(history)
    with pytest.raises(SystemExit):
        run(*args)
    assert not cache.load_unresolved()


@pytest.mark.parametrize("bad", [detail(CURRENT), detail(dict(OLD, 공포일자="20260101")), detail(OLD, ""),
                                 response(b"", 404), "<Law>일치하는 자치법규가 없습니다.</Law>".encode()])
def test_bad_retry_is_not_promoted_or_negative_cached(batch, bad):
    run, _, _, replies, _ = batch
    run()
    prior = cache.load_unresolved()
    replies["123456"] = bad
    with pytest.raises(SystemExit):
        run()
    assert cache.load_unresolved() == prior and not cache.load_no_result_serials()
    assert cache.get_detail("123456", historical=True) is None


def test_publication_refresh_preserves_cached_bytes_and_fails(batch):
    cache.put_detail("123456", b"original", historical=True)
    result = fetch_cache.fetch_details([OLD], workers=1, refresh_cached=True)
    assert result.snapshot() == (0, 0, 1)
    assert cache.get_detail("123456", historical=True) == b"original"
    assert not cache.load_no_result_serials() and not cache.load_unresolved()


@pytest.mark.parametrize("same_day_repeal", [True, False])
def test_inactive_revision_requires_live_absence_and_independent_control(batch, same_day_repeal):
    run, history, current, replies, calls = batch
    history.remove(CURRENT)
    current.remove(CURRENT)
    history.remove(CONTROL)
    history.extend([dict(CONTROL, 공포일자="00000000", 자치법규일련번호="987654"),
                    dict(CONTROL, 공포일자="20050101")])
    replies["234567"] = detail(history[-1])
    replies["ID:10"] = "<Law>일치하는 자치법규가 없습니다.</Law>".encode()
    if same_day_repeal:
        repeal = entry("222222", kind="폐지")
        history.append(repeal)
        replies["222222"] = detail(repeal, "")
    run()
    assert set(cache.load_unresolved()) == {"123456"}
    assert "ID:10" in calls and "234567" in calls
    assert ("222222" in calls) == same_day_repeal
    assert not cache.load_no_result_serials()


def test_disappeared_current_listing_is_not_proof_of_inactivity(batch):
    run, history, current, replies, _ = batch
    history.remove(CURRENT)
    current.remove(CURRENT)
    replies["ID:10"] = detail(CURRENT)
    with pytest.raises(RuntimeError, match="Unexpected current"):
        run()
    assert not cache.load_unresolved()


def test_later_repeal_needs_matching_live_status(batch):
    run, history, current, replies, _ = batch
    current.remove(CURRENT)
    history[1] = dict(CURRENT, 제개정구분명="폐지")
    with pytest.raises(RuntimeError, match="repeal"):
        run()
    replies["123457"] = detail(history[1], "")
    run()
    assert set(cache.load_unresolved()) == {"123456"}


def test_changed_inventory_cannot_drop_unresolved_or_use_another_id(batch):
    run, history, _, _, _ = batch
    run()
    before = cache.load_unresolved()
    history[0] = dict(OLD, 자치법규ID="123")
    with pytest.raises(RuntimeError, match="missing or changed"):
        run()
    history.remove(history[0])
    with pytest.raises(RuntimeError, match="missing or changed"):
        run()
    assert cache.load_unresolved() == before


def test_prior_recovery_in_a_different_fetch_is_revalidated(batch):
    run, _, _, _, calls = batch
    run()
    cache.put_detail("123456", detail(CURRENT), historical=True)
    with pytest.raises(RuntimeError, match="history listing"):
        run()
    cache.put_detail("123456", detail(OLD), historical=True)
    run()
    assert not cache.load_unresolved() and calls.count("123456") == 2


def test_missing_or_shallow_publication_history_cannot_approve(monkeypatch, tmp_path):
    monkeypatch.setattr(source_errors.subprocess, "check_output", lambda *a, **kw: "true\n")
    with pytest.raises(RuntimeError, match="Full published"):
        source_errors.published_serials(tmp_path)
    monkeypatch.setattr(source_errors.subprocess, "check_output", lambda *a, **kw: "false\n")
    with pytest.raises(RuntimeError, match="Could not read"):
        source_errors.published_serials(tmp_path)


def test_incomplete_inventory_does_not_replace_existing_list(batch, monkeypatch):
    run, _, _, _, _ = batch
    cache.put_history_entries([CONTROL])
    monkeypatch.setattr(fetch_cache, "search_ordinances", lambda **kw: {
        "totalCnt": 2, "page": 1, "ordinances": [OLD],
    })
    with pytest.raises(RuntimeError, match="Incomplete"):
        run()
    assert cache.get_history_entries() == [CONTROL]


def test_unrelated_failure_cannot_be_hidden_by_a_verified_response(batch):
    run, _, _, replies, calls = batch
    replies["123457"] = b"<html>maintenance</html>"
    with pytest.raises(SystemExit, match="errors=1"):
        run("--max-new-details", "2")
    assert calls.count("123456") == 2 and calls.count("123457") == 4
    assert not cache.load_unresolved()


def test_small_batches_rotate_retries_and_include_new_work():
    pending = {"123456": {"checked_at": "2026-12-02"}, "123457": {"checked_at": "2026-12-01"}}
    rows = [OLD, CURRENT, CONTROL]
    assert source_errors.select_batch(rows, pending, 2) == [CURRENT, CONTROL]
    assert source_errors.select_batch(rows, pending, 0) == []


def test_single_slot_retry_cannot_starve_new_work(batch):
    run, _, _, _, calls = batch
    run()
    run()
    assert calls.count("123456") == 4
    run()
    assert calls.count("123456") == 4
    assert cache.get_detail("123457", historical=True) == detail(CURRENT)
    run()
    assert calls.count("123456") == 6


@pytest.mark.parametrize("limit", ["1", "2"])
@pytest.mark.parametrize("retry", ["empty", "no-result"])
def test_scheduled_rechecks_leave_room_for_a_new_detail(batch, monkeypatch, limit, retry):
    run, _, _, _, _ = batch
    run()
    run()
    assert cache.load_unresolved()["123456"]["fresh_next"]
    monkeypatch.setattr(fetch_cache, "scheduled_rechecks", lambda _: {"234567"})
    if retry == "empty":
        cache.put_detail("234567", detail(CONTROL, ""), historical=True)
    else:
        cache.add_no_result_serial("234567")

    run("--max-new-details", limit)
    assert cache.get_detail("123457", historical=True) == detail(CURRENT)
    assert cache.get_detail("234567", historical=True) != detail(CONTROL)

    # Once the new work is done, the scheduled check can use that slot.
    run("--max-new-details", "2")
    assert cache.get_detail("234567", historical=True) == detail(CONTROL)
    assert not cache.load_no_result_serials()


@pytest.mark.parametrize("second", [response(b"", 404), "<Law>일치하는 자치법규가 없습니다.</Law>".encode()])
def test_changed_absence_after_error_does_not_create_permanent_skip(batch, second):
    run, _, _, replies, _ = batch
    replies["123456"] = [page(), second] * 2
    with pytest.raises(SystemExit):
        run()
    assert not cache.load_unresolved() and not cache.load_no_result_serials()


@pytest.mark.parametrize("second", [response(b"", 404), page()], ids=["404", "upstream-cdata"])
def test_truncated_then_unavailable_cannot_be_a_confirmed_ordinance_gap(batch, second):
    run, _, _, replies, _ = batch
    replies["123456"] = [b"<LawService>", second, second] * 2
    with pytest.raises(SystemExit):
        run()
    assert not cache.load_unresolved() and not cache.load_no_result_serials()
    assert cache.get_detail("123456", historical=True) is None


@pytest.mark.parametrize("bad", [
    detail(OLD).replace(b"LawService", b"LawSearch"),
    detail(OLD).replace(b"<LawService>", b"<LawService><resultCode>99</resultCode>"),
], ids=["wrong-root", "body-status"])
def test_error_with_real_metadata_is_not_a_detail(batch, bad):
    _, _, _, replies, _ = batch
    assert not cache.matches_detail(bad, "10", "123456", OLD)
    replies["123456"] = bad
    with pytest.raises(RuntimeError):
        api_client.get_ordinance_detail("10", mst="123456", publication_entry=OLD)
    assert cache.get_detail("123456", historical=True) is None


def test_inactivity_check_accounts_for_each_http_attempt_once(batch):
    from core import quota_budget

    _, _, _, replies, _ = batch
    replies["ID:10"] = ["<Law>일치하는 자치법규가 없습니다.</Law>".encode()]
    attempts = []
    source_errors._confirm_inactive(OLD, lambda: attempts.append(1))
    assert len(attempts) == 2 and quota_budget.used_today() == 0


def listed_rule():
    return CURRENT | {"자치법규명": "테스트군 규칙", "공포번호": "12", "시행일자": "20060322"}


@pytest.fixture
def missing_archive(batch):
    run, history, current, replies, calls = batch
    history[0] = OLD | {"자치법규명": "이전 규칙", "공포번호": "1", "시행일자": OLD["공포일자"]}
    history[1] = current[0] = listed_rule()
    replies.update({"123456": response(b"", 404), "JSON:123456": b"{}",
                    "ID:10": detail(current[0]), "123457": detail(current[0])})
    return batch


@pytest.mark.parametrize("known_missing", [False, True])
def test_repeated_empty_404_for_unpublished_history_is_retried(missing_archive, monkeypatch, known_missing):
    run, history, _, replies, calls = missing_archive
    if known_missing:
        cache.add_no_result_serial("123456")
        monkeypatch.setattr(fetch_cache, "scheduled_rechecks", lambda _: {"123456"})
        cache.put_detail("123457", replies["123457"], historical=True)
        cache.put_detail("234567", replies["234567"], historical=True)
    run()
    assert cache.load_unresolved()["123456"]["reason"] == "upstream_http_404"
    assert calls.count("123456") >= 2 and {"JSON:123456", "ID:10", "123457", "234567"} <= set(calls)
    assert cache.get_detail("123456", historical=True) is None
    assert not cache.load_no_result_serials() and "123456" not in checkpoint.get_processed_ids()
    monkeypatch.setattr(fetch_cache, "scheduled_rechecks", lambda _: set())
    replies["123456"] = detail(history[0])
    run()
    assert not cache.load_unresolved()
    assert cache.get_detail("123456", historical=True) == detail(history[0])


def test_exact_mst_recovers_during_archive_check(missing_archive):
    run, history, _, replies, calls = missing_archive
    expected = detail(history[0])
    replies["123456"] = [response(b"", 404), response(b"", 404), expected]
    run()
    assert calls == ["123456", "123456", "ID:10", "123456"]
    assert cache.get_detail("123456", historical=True) == expected
    assert not cache.load_unresolved() and not cache.load_no_result_serials()


@pytest.mark.parametrize("conflict", [
    "published", "current", "no-current", "no-control", "changed-xml", "different-successor",
    "json-detail", "json-error", "nonempty-404", "not-later", "changed-error", "filtered",
    "unpublished-successor", "changed-absence", "no-successor-in-history", "conflicting-issuance",
])
def test_404_without_independent_archive_proof_fails(missing_archive, monkeypatch, conflict):
    run, history, current, replies, _ = missing_archive
    if conflict == "published":
        monkeypatch.setattr(source_errors, "published_serials", lambda _: {"123456", "123457"})
    elif conflict == "unpublished-successor":
        monkeypatch.setattr(source_errors, "published_serials", lambda _: {"234567"})
    elif conflict == "conflicting-issuance":
        history[1] = current[0] | {"공포번호": "99"}
    elif conflict == "no-successor-in-history":
        history.pop(1)
    elif conflict == "current":
        current[0] = history[0]
    elif conflict == "no-current":
        current.pop(0)
    elif conflict == "no-control":
        history.remove(CONTROL)
    elif conflict == "changed-xml":
        replies["123456"] = [response(b"", 404), response(b"", 404), response(b"", 500)] * 2
    elif conflict == "changed-absence":
        missing = "<Law>일치하는 자치법규가 없습니다.</Law>".encode()
        replies["123456"] = [response(b"", 404), response(b"", 404), missing] * 2
    elif conflict == "different-successor":
        replies["123457"] = detail(current[0], "다른 원문")
    elif conflict == "json-detail":
        replies["JSON:123456"] = b'{"LawService":{}}'
    elif conflict == "json-error":
        replies["JSON:123456"] = response(b"{}", 503)
    elif conflict == "nonempty-404":
        replies["123456"] = response(b"<html>Error</html>", 404)
    elif conflict == "not-later":
        history[0] = history[0] | {"공포일자": CURRENT["공포일자"]}
    elif conflict == "changed-error":
        cache.save_unresolved({"123456": {"id": "10", "reason": "upstream_invalid_xml_character",
                                          "sha256": "a" * 64, "checked_at": "2026-10-01"}})
    before = cache.load_unresolved()
    with pytest.raises((SystemExit, RuntimeError, requests.HTTPError)):
        run(*(["--limit", "1"] if conflict == "filtered" else []))
    assert cache.load_unresolved() == before and not cache.load_no_result_serials()
    assert cache.get_detail("123456", historical=True) is None


@pytest.mark.parametrize("failure", ["xml", "404", "502", "timeout", "disconnect"])
def test_use_exact_ordinance_id_response_after_unusable_serial(batch, monkeypatch, failure):
    _, _, _, replies, calls = batch
    row = listed_rule()
    serial = row["자치법규일련번호"]
    expected = detail(row).replace("규칙</자치법규종류>".encode(), b"C0002" + "</자치법규종류>".encode())
    replies["ID:10"] = expected
    attempts = []
    if failure in {"timeout", "disconnect"}:
        fetch = api_client.requests.get

        def interrupted(*args, **kwargs):
            if kwargs["params"].get("MST"):
                calls.append(serial)
                raise requests.ReadTimeout() if failure == "timeout" else requests.ConnectionError()
            return fetch(*args, **kwargs)

        monkeypatch.setattr(api_client.requests, "get", interrupted)
    else:
        replies[serial] = b"<LawService>" if failure == "xml" else response(b"", int(failure))
    result = api_client.get_ordinance_detail("10", mst=serial, publication_entry=row,
                                             on_request_attempt=lambda: attempts.append(1))
    assert calls == [serial, serial, "ID:10"] and len(attempts) == 3
    assert result == cache.get_detail(serial, historical=True) == expected
    assert not cache.load_no_result_serials()


@pytest.mark.parametrize("change", [
    {"자치법규일련번호": "123458"}, {"공포일자": "20060323"}, {"지자체기관명": "다른군"},
    {"시행일자": "20060401"}, {"공포번호": "13"}, {"제개정구분명": "폐지"},
    {"자치법규종류": "조례"}, {"자치법규명": "다른 규칙"}, "absent", "empty", "404",
])
def test_ambiguous_ordinance_lookup_cannot_replace_prior_or_imply_absence(batch, change):
    _, _, _, replies, calls = batch
    row = listed_rule()
    serial = row["자치법규일련번호"]
    original = detail(row)
    cache.put_detail(serial, original, historical=True)
    replies[serial] = b"<LawService>"
    if change == "empty":
        alternate = detail(row, "")
    elif change == "absent":
        alternate = "<Law>일치하는 자치법규가 없습니다.</Law>".encode()
    elif change == "404":
        alternate = response(b"", 404)
    else:
        alternate = detail(row | change)
    replies["ID:10"] = alternate
    with pytest.raises(RuntimeError) as error:
        api_client.get_ordinance_detail("10", mst=serial, refresh=True, publication_entry=row)
    assert not isinstance(error.value, api_client.NoResultError)
    assert calls == [serial, serial, "ID:10"]
    assert cache.get_detail(serial, historical=True) == original and not cache.load_no_result_serials()


@pytest.mark.parametrize("status", [401, 403, 429])
def test_no_ordinance_fallback_on_auth_or_rate_limit(batch, status):
    _, _, _, replies, calls = batch
    replies["123457"] = response(b"", status)
    with pytest.raises(requests.HTTPError):
        api_client.get_ordinance_detail("10", mst="123457", publication_entry=listed_rule())
    assert set(calls) == {"123457"}


def test_recovery_cannot_hide_a_failed_scheduled_retry(batch, monkeypatch):
    run, _, _, replies, calls = batch
    cache.add_no_result_serial("123456")
    monkeypatch.setattr(fetch_cache, "scheduled_rechecks", lambda _: {"123456"})
    maintenance = b"<html>maintenance</html>"
    replies["123456"] = maintenance
    replies["123457"] = [maintenance, maintenance, detail(CURRENT)]
    with pytest.raises(SystemExit, match="errors=1"):
        run("--max-new-details", "3")
    assert calls.count("123456") == 4 and calls.count("123457") == 3 and calls.count("234567") == 1
    assert cache.get_detail("123457", historical=True) == detail(CURRENT)
    assert cache.load_no_result_serials() == {"123456"}


def test_recovery_cannot_turn_mixed_responses_into_a_new_gap(batch):
    run, _, _, replies, _ = batch
    replies["123456"] = [b"<LawService>", b"<LawService>", page(), page()]
    with pytest.raises(SystemExit):
        run()
    assert not cache.load_unresolved() and not cache.load_no_result_serials()
