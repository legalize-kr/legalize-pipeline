"""An unstable source can recover, but the old and new pages cannot be combined."""

from types import SimpleNamespace

import pytest

from laws import api_client, cache
from laws import fetch_cache as laws
from ordinances import fetch_cache as ordinances
from precedents import fetch_cache as precedents
from precedents import update


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr(precedents, "PREC_CACHE_DIR", tmp_path)
    monkeypatch.setattr(precedents, "_IDS_PATH", tmp_path / "ids.json")
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)


@pytest.mark.parametrize("corpus", ["laws", "precedents", "ordinances", "recent"])
@pytest.mark.parametrize("fault", ["short", "changed"])
def test_discard_whole_scan_after_list_drift(monkeypatch, corpus, fault):
    calls = []
    key = "precedents" if corpus == "recent" else corpus
    serial = {"laws": "법령일련번호", "precedents": "판례일련번호", "ordinances": "자치법규일련번호"}[key]

    def page(*, page, display, **kw):
        calls.append(page)
        first_read = len(calls) <= 2
        changed = first_read and page == 2
        start = (1000 if first_read else 2000) + (page - 1) * display
        size = display if page == 1 else (0 if changed and fault == "short" else 1)
        rows = [{serial: str(start + i), "자치법규ID": "23", "자치법규종류": "조례",
                 "공포일자": "20260101", "제개정구분명": "제정"} for i in range(size)]
        return {"page": page, "totalCnt": display + (2 if changed and fault == "changed" else 1), key: rows}

    if corpus == "laws":
        monkeypatch.setattr(laws, "search_laws", page)
        rows = laws.fetch_all_msts()
    elif corpus == "ordinances":
        monkeypatch.setattr(ordinances, "search_ordinances", page)
        rows = ordinances.fetch_all_current(history=True, check_quota=True, require_complete=True, display=2)
    elif corpus == "recent":
        monkeypatch.setattr(update, "search_precedents", page)
        rows = update._collect_recent_ids(7)
    else:
        monkeypatch.setattr(precedents, "search_precedents", page)
        rows = [{serial: i} for i in precedents.fetch_all_ids(display=2)]
        assert "1000" not in precedents._IDS_PATH.read_text()
    assert calls == [1, 2, 1, 2]
    assert len(rows) == {"laws": 101, "recent": 501}.get(corpus, 3)
    assert min(int(r[serial]) for r in rows) == 2000


@pytest.mark.parametrize("which", ["laws", "ordinances", "recent"])
def test_persistent_incomplete_inventory_is_bounded(monkeypatch, which):
    calls = []

    def page(**kw):
        calls.append(kw["page"])
        return {"page": 1, "totalCnt": 1, "laws": [], "ordinances": [], "precedents": []}

    monkeypatch.setattr(laws, "search_laws", page)
    monkeypatch.setattr(ordinances, "search_ordinances", page)
    monkeypatch.setattr(update, "search_precedents", page)
    with pytest.raises(RuntimeError, match="ncomplete"):
        if which == "laws":
            laws.fetch_all_msts()
        elif which == "ordinances":
            ordinances.fetch_all_current(require_complete=True)
        else:
            update._collect_recent_ids(7)
    assert calls == [1, 1, 1]


def _history(total, start, count):
    html = f"<div>총 <strong>{total}</strong>건</div>"
    for i in range(start, start + count):
        fields = (i, f'<a href="?MST={i}">법</a>', "기관", "개정", "법률", "제 1호", "2020.1.1", "2020.1.1", "연혁")
        html += "<tr>" + "".join(f"<td>{v}</td>" for v in fields) + "</tr>"
    return SimpleNamespace(text=html)


def test_history_total_avoids_a_spurious_extra_page(monkeypatch):
    calls = []

    def request(url, params):
        calls.append(params["page"])
        return _history(19, 1, 19) if len(calls) == 1 else _history(19, 1, 0)

    monkeypatch.setattr(api_client, "_request", request)
    assert len(api_client.get_law_history("법")) == 19
    assert calls == ["1"]


@pytest.mark.parametrize("complete", [True, False])
def test_law_history_drift_does_not_replace_valid_cache(monkeypatch, complete):
    previous = [{"법령일련번호": "999", "법령명한글": "법", "공포일자": "19990101"}]
    cache.put_history("법", previous)
    calls = []

    def request(url, params):
        calls.append(params["page"])
        if complete and len(calls) > 2:
            return _history(1, 1, 1)
        return _history(101, 1, 100) if params["page"] == "1" else _history(101, 1, 1)

    monkeypatch.setattr(api_client, "_request", request)
    if complete:
        assert [r["법령일련번호"] for r in api_client.get_law_history("법", refresh=True)] == ["999", "1"]
        assert calls == ["1", "2", "1"]
    else:
        with pytest.raises(RuntimeError, match="history"):
            api_client.get_law_history("법", refresh=True)
        assert cache.get_history("법") == previous and calls == ["1", "2"] * 3


def test_ordinance_cache_conflicting_duplicate_restarts_before_saving(monkeypatch):
    calls = []
    row = {"자치법규ID": "41", "자치법규일련번호": "85", "공포일자": "20270101",
           "자치법규종류": "규칙", "제개정구분명": "제정"}

    def page(**kw):
        calls.append(kw["page"])
        other = row | ({"공포일자": "20261231"} if len(calls) == 1 else {"참조데이터구분": "1"})
        return {"totalCnt": 2, "page": 1, "ordinances": [row, other]}

    monkeypatch.setattr(ordinances, "search_ordinances", page)
    result = ordinances.fetch_all_current(history=True, require_complete=True)
    assert calls == [1, 1] and {r["공포일자"] for r in result} == {"20270101"}


def test_ordinance_restarts_both_lists_when_they_disagree(monkeypatch):
    from ordinances import update as daily

    calls = []
    row = {"자치법규ID": "41", "자치법규일련번호": "85", "공포일자": "20270101"}

    def page(*args, history, **kw):
        calls.append(history)
        if len(calls) == 1:
            return [row | {"공포일자": "20261231"}]
        return [row]

    monkeypatch.setattr(daily, "fetch_all_current", page)
    current, listed = daily._read_inventory(1)
    assert current == [row] and listed == {"85": row}
    assert calls == [False, True] * 2


@pytest.mark.parametrize("conflict", ["법령ID", "공포일자", "공포번호", "법령명한글", "소관부처명", "제개정구분명"])
def test_different_effective_dates_are_allowed_but_conflicting_issuances_restart(monkeypatch, conflict):
    current = {"법령일련번호": "123", "법령ID": "001", "법령명한글": "예시법", "공포일자": "20260301",
               "공포번호": "00031", "소관부처명": "법무부", "제개정구분명": "일부개정",
               "시행일자": "20260601", "현행연혁코드": "현행"}
    future = current | {"현행연혁코드": "시행예정", "시행일자": "20270301"}
    calls = []

    def search(**params):
        calls.append(params["page"])
        rows = [current, future | {conflict: "different"} if len(calls) == 1 else future]
        return {"totalCnt": 2, "laws": rows}

    monkeypatch.setattr("time.sleep", lambda _: None)
    assert api_client.collect_laws(search) == [current, future]
    assert calls == [1, 1]


@pytest.mark.parametrize("last", ["100", "unknown"])
def test_law_page_can_lose_a_row_even_with_unchanged_total_and_size(last):
    calls = []

    def search(*, page, **kwargs):
        calls.append(page)
        serials = range(1, 101) if page == 1 else [last if len(calls) == 2 else "101"]
        return {"page": page, "totalCnt": 101, "laws": [
            {"법령일련번호": str(s), "현행연혁코드": "현행", "시행일자": "20260101"} for s in serials
        ]}

    rows = api_client.collect_laws(search)
    assert calls == [1, 2, 1, 2]
    assert [row["법령일련번호"] for row in rows] == [str(s) for s in range(1, 102)]
