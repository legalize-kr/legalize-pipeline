"""Daily law publication must also see rows absent from current-law search."""

import subprocess
from types import SimpleNamespace

import pytest

from laws import (
    api_client,
    cache,
    checkpoint,
    failures,
    fetch_cache,
    git_engine,
    update,
)


def _page(total, *rows):
    html = f'<div class="num">총<strong>{total}</strong>건</div>'
    for index, serial, status, day in rows:
        fields = (index, f'<a href="?MST={serial}">법령{serial}</a>', "법무부", "제정",
                  "법률", "제 1호", day, "2030.1.1", status)
        html += "<tr>" + "".join(f"<td>{v}</td>" for v in fields) + "</tr>"
    return SimpleNamespace(text=html)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(api_client, "ensure_headroom", lambda **kw: None)
    monkeypatch.setattr(api_client, "record_requests", lambda *a, **kw: None)
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(failures, "FAILED_FILE", tmp_path / "failures.json")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")


@pytest.mark.parametrize("second", [
    _page(2), _page(2, (1, "101", "현행", "2021.1.1")),
    _page(3, (2, "102", "연혁", "2022.1.1")),
    _page(2, (2, "102", "unknown", "2022.1.1")),
])
def test_rejects_incomplete_history_before_publication(monkeypatch, second):
    pages = [_page(2, (1, "101", "현행", "2021.1.1")), second]
    monkeypatch.setattr(api_client, "_request", lambda url, params: pages[int(params["page"]) - 1])
    with pytest.raises(RuntimeError, match="law history"):
        api_client.fetch_history_inventory(display=1)


def test_cache_fetch_includes_laws_not_in_effect_yet(monkeypatch):
    def request(url, params):
        assert params["nw"] == "1"
        return SimpleNamespace(content=(
            "<LawSearch><totalCnt>1</totalCnt><page>1</page>"
            "<law><법령일련번호>123</법령일련번호></law></LawSearch>"
        ).encode())

    monkeypatch.setattr(api_client, "_request", request)
    assert [row["법령일련번호"] for row in fetch_cache.fetch_all_msts()] == ["123"]


def test_published_title_does_not_pull_old_spellings_into_daily_history(tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(update, "LAW_API_KEY", "test")
    monkeypatch.setattr(update, "_committed_msts", lambda: {"202"})
    monkeypatch.setattr(update, "search_laws", lambda **kw: {"totalCnt": 0, "laws": []})
    page = _page(2, (1, "201", "연혁", "1962.1.1"), (2, "202", "현행", "2021.1.1"))
    page.text = page.text.replace("법령201", "국민투표법시행령").replace("법령202", "국민투표법 시행령")
    monkeypatch.setattr(api_client, "_request", lambda url, params: page)
    monkeypatch.setattr(update, "get_law_detail", lambda mst: pytest.fail(f"unexpected detail {mst}"))
    assert update.update(check_full_list=True) == 0
    assert cache.get_history("국민투표법시행령") is None
    assert "201" in summary.read_text()
    assert "| Distinct revisions flagged for rebuild review | 1 |" in summary.read_text()


def test_daily_recovers_future_and_history_only_laws(tmp_path, monkeypatch):
    from datetime import datetime

    class Today(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 26, tzinfo=tz)

    monkeypatch.setattr(update, "datetime", Today)
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q", "-b", "main"], ["config", "user.name", "Test"],
                 ["config", "user.email", "test@example.invalid"], ["commit", "--allow-empty", "-qm", "initial"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    monkeypatch.setattr(update, "KR_DIR", repo / "kr")
    monkeypatch.setattr(git_engine, "LAW_REPO", repo)
    monkeypatch.setattr(update, "LAW_API_KEY", "test")
    monkeypatch.setattr(update, "search_laws", lambda **kw: {"totalCnt": 0, "laws": []})
    monkeypatch.setattr(update, "clear_failed", lambda mst: None)
    monkeypatch.setattr(update, "get_law_history", lambda *a, **kw: [])
    rows = [(1, "101", "연혁", "2021.1.1"), (2, "101", "시행예정", "2021.1.1"),
            (3, "102", "연혁", "2026.4.1"), (4, "103", "연혁", "2011.1.1")]
    monkeypatch.setattr(api_client, "_request", lambda url, params: _page(len(rows), *rows))

    def detail(mst):
        day = next(day for _, s, _, day in rows if mst == s)
        return {"metadata": {"법령명한글": f"법령{mst}", "법령구분": "법률", "법령MST": mst, "법령ID": mst,
                             "공포일자": api_client._parse_dot_date(day), "시행일자": "20300101"}}

    monkeypatch.setattr(update, "get_law_detail", detail)
    monkeypatch.setattr(update, "law_to_markdown", lambda d: f"---\n법령ID: '{d['metadata']['법령ID']}'\n---\ntext")
    assert update.update(check_full_list=True) == 2
    assert update._committed_msts() == {"101", "102"}
    assert [row["법령일련번호"] for row in cache.get_history("법령101")] == ["101"]
    assert update.update(check_full_list=True) == 0
    rows.append((5, "104", "연혁", "2019.1.1"))
    assert update.update(check_full_list=True) == 1
    assert update._committed_msts() == {"101", "102", "104"}
    rows.append((6, "105", "시행예정", "2023.1.1"))
    monkeypatch.setattr(update, "commit_law", lambda *a, **kw: None)
    with pytest.raises(RuntimeError, match="105"):
        update.update(check_full_list=True)


def _joint_law(monkeypatch, tmp_path, *, numbers="00810,00842", kinds="농림축산식품부령,해양수산부령"):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for args in (["config", "user.name", "Test"], ["config", "user.email", "test@example.invalid"],
                 ["commit", "--allow-empty", "-qm", "initial"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    monkeypatch.setattr(update, "KR_DIR", repo / "kr")
    monkeypatch.setattr(git_engine, "LAW_REPO", repo)
    monkeypatch.setattr(update, "LAW_API_KEY", "test")
    monkeypatch.setattr(update, "search_laws", lambda **kw: {"totalCnt": 0, "laws": []})
    name = "농수산물 품질관리법 시행규칙"
    html = "총<strong>2</strong>건"
    for index, (mst, kind, number, status) in enumerate([
        ("293659", "해양수산부령,", "00842,", "현행"),
        ("293725", kinds, numbers, "연혁"),
    ], 1):
        fields = (index, f'<a href="?MST={mst}">{name}</a>', "농림축산식품부,해양수산부", "일부개정",
                  kind, f"제 {number}호", "2026.12.29", "2026.12.29", status)
        html += "<tr>" + "".join(f"<td>{v}</td>" for v in fields) + "</tr>"
        joint = ("<공동부령><공동부령구분>해양수산부령</공동부령구분><공포번호>00842</공포번호></공동부령>"
                 if mst == "293725" else "")
        primary, ministry = ("00810", "농림축산식품부령") if joint else ("00842", "해양수산부령")
        cache.put_detail(mst, (
            f"<법령><기본정보><법령ID>006972</법령ID><법령명_한글>{name}</법령명_한글>"
            f"<법종구분>{ministry}</법종구분><공포일자>20261229</공포일자><공포번호>{primary}</공포번호>"
            f"<시행일자>20261229</시행일자><공동부령정보>{joint}</공동부령정보></기본정보>"
            f"<조문><조문단위><조문번호>1</조문번호><조문여부>조문</조문여부>"
            f"<조문내용>제1조 본문 {mst}</조문내용></조문단위></조문></법령>"
        ).encode())
    monkeypatch.setattr(api_client, "_request", lambda url, params: SimpleNamespace(text=html))
    return repo


@pytest.mark.parametrize("numbers,kinds", [
    ("00810,00842", "농림축산식품부령,해양수산부령"),
    ("842,810", "해양수산부령,농림축산식품부령"),
])
def test_joint_orders_follow_primary_xml_number_and_preserve_history(tmp_path, monkeypatch, numbers, kinds):
    repo = _joint_law(monkeypatch, tmp_path, numbers=numbers, kinds=kinds)
    assert update.update(check_full_list=True) == 2
    path = "kr/농수산물품질관리법/시행규칙.md"
    for ref, mst, number in [("HEAD~1", "293725", "00810"), ("HEAD", "293659", "00842")]:
        body = subprocess.check_output(["git", "show", f"{ref}:{path}"], cwd=repo, text=True)
        assert f"본문 {mst}" in body and f"공포번호: '{number}'" in body
    rows = cache.get_history("농수산물 품질관리법 시행규칙")
    assert {row["법령일련번호"]: row["공포번호"] for row in rows} == {"293725": numbers, "293659": "00842,"}
    assert update.update(check_full_list=True) == 0


@pytest.mark.parametrize("numbers", ["00842,00810", "00810,99999", "00810,", "00810,,00842", "00810,00842,00842"])
def test_joint_order_must_match_every_ministry_number_pair(tmp_path, monkeypatch, numbers):
    _joint_law(monkeypatch, tmp_path, numbers=numbers)
    with pytest.raises(RuntimeError, match="293725"):
        update.update(check_full_list=True)
    assert "293725" not in update._committed_msts()
