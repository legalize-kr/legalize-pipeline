"""Daily law publication must also see rows absent from current-law search."""

import hashlib
import subprocess
from datetime import datetime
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
    class Today(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 30, tzinfo=tz)

    monkeypatch.setattr(update, "datetime", Today)
    monkeypatch.setattr(api_client, "ensure_headroom", lambda **kw: None)
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(failures, "FAILED_FILE", tmp_path / "failures.json")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")


@pytest.mark.parametrize("second", [
    _page(2), _page(2, (1, "101", "현행", "2021.1.1")),
    _page(3, (2, "102", "연혁", "2022.1.1")),
    _page(2, (2, "102", "unknown", "2022.1.1")),
])
def test_rejects_incomplete_history_before_publication(monkeypatch, second):
    monkeypatch.setattr("time.sleep", lambda _: None)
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

    def detail(mst, *, live=False):
        day = next(day for _, s, _, day in rows if mst == s)
        return {"raw_xml": b"<raw/>",
                "metadata": {"법령명한글": f"법령{mst}", "법령구분": "법률", "법령MST": mst, "법령ID": mst, "공포번호": "1",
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


def _daily_laws(monkeypatch, tmp_path, *, numbers="00810,00842", kinds="농림축산식품부령,해양수산부령", ordinary=False):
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
    rows = [("293659", "해양수산부령", "00842", "현행")] if ordinary else [
        ("293659", "해양수산부령,", "00842,", "현행"),
        ("293725", kinds, numbers, "연혁"),
    ]
    html = f"총<strong>{len(rows)}</strong>건"
    xml = {}
    for index, (mst, kind, number, status) in enumerate(rows, 1):
        fields = (index, f'<a href="?MST={mst}">{name}</a>', "농림축산식품부,해양수산부", "일부개정",
                  kind, f"제 {number}호", "2026.12.29", "2026.12.29", status)
        html += "<tr>" + "".join(f"<td>{v}</td>" for v in fields) + "</tr>"
        joint = ("<공동부령><공동부령구분>해양수산부령</공동부령구분><공포번호>00842</공포번호></공동부령>"
                 if mst == "293725" else "")
        primary, ministry = ("00810", "농림축산식품부령") if joint else ("00842", "해양수산부령")
        xml[mst] = (
            f"<법령><기본정보><법령ID>006972</법령ID><법령명_한글>{name}</법령명_한글>"
            f"<법종구분>{ministry}</법종구분><공포일자>20261229</공포일자><공포번호>{primary}</공포번호>"
            f"<시행일자>20261229</시행일자><공동부령정보>{joint}</공동부령정보></기본정보>"
            f"<조문><조문단위><조문번호>1</조문번호><조문여부>조문</조문여부>"
            f"<조문내용>제1조 본문 {mst}</조문내용></조문단위></조문></법령>"
        ).encode()
        cache.put_detail(mst, xml[mst].replace("본문".encode(), b"stale"))
    calls = []

    def request(url, params, **kwargs):
        if params["target"] == "lsHistory":
            return SimpleNamespace(text=html)
        calls.append(params["MST"])
        return SimpleNamespace(content=xml[params["MST"]])

    monkeypatch.setattr(api_client, "_request", request)
    return repo, xml, calls


@pytest.mark.parametrize("numbers,kinds", [
    ("00810,00842", "농림축산식품부령,해양수산부령"),
    ("842,810", "해양수산부령,농림축산식품부령"),
])
def test_joint_orders_follow_primary_xml_number_and_preserve_history(tmp_path, monkeypatch, numbers, kinds):
    repo, xml, calls = _daily_laws(monkeypatch, tmp_path, numbers=numbers, kinds=kinds)
    assert update.update(check_full_list=True) == 2
    path = "kr/농수산물품질관리법/시행규칙.md"
    for ref, mst, number in [("HEAD~1", "293725", "00810"), ("HEAD", "293659", "00842")]:
        body = subprocess.check_output(["git", "show", f"{ref}:{path}"], cwd=repo, text=True)
        assert f"본문 {mst}" in body and f"공포번호: '{number}'" in body
    rows = cache.get_history("농수산물 품질관리법 시행규칙")
    assert {row["법령일련번호"]: row["공포번호"] for row in rows} == {"293725": numbers, "293659": "00842,"}
    assert update.update(check_full_list=True) == 0
    assert sorted(calls) == sorted(xml)
    # Restore a runner's stale copy of an earlier issuance of the same law.
    cache.put_detail("293725", xml["293725"].replace("본문".encode(), b"stale"))
    assert update.update(check_full_list=True) == 0
    assert calls[2:] == ["293725"]
    assert cache.get_detail("293725") == xml["293725"]


@pytest.mark.parametrize("numbers", ["00842,00810", "00810,99999", "00810,", "00810,,00842", "00810,00842,00842"])
def test_joint_order_must_match_every_ministry_number_pair(tmp_path, monkeypatch, numbers):
    _daily_laws(monkeypatch, tmp_path, numbers=numbers)
    with pytest.raises(RuntimeError, match="293725"):
        update.update(check_full_list=True)
    assert "293725" not in update._committed_msts()
    assert b"stale" in cache.get_detail("293725")


def test_publication_checks_live_xml_before_replacing_cache(tmp_path, monkeypatch):
    repo, xml, calls = _daily_laws(monkeypatch, tmp_path, ordinary=True)
    mst = "293659"
    previous = cache.get_detail(mst)
    assert update.update(check_full_list=True) == 1
    assert calls == [mst]
    assert cache.get_detail(mst) == xml[mst]
    archive = cache.CACHE_DIR / "superseded" / "laws" / mst / (hashlib.sha256(previous).hexdigest() + ".xml")
    assert archive.read_bytes() == previous
    assert "본문 293659" in (repo / "kr/농수산물품질관리법/시행규칙.md").read_text()
    assert update.update(check_full_list=True) == 0
    assert calls == [mst]


@pytest.mark.parametrize("bad", [
    lambda raw: b"<broken",
    lambda raw: raw.replace("<기본정보>".encode(), "<기본정보><법령일련번호>123</법령일련번호>".encode()),
    lambda raw: raw.replace(b"006972", b"006971"),
    lambda raw: raw.replace(b"20261229", b"20261228"),
    lambda raw: raw.replace(b"00842", b"00843"),
    lambda raw: raw.split("<조문>".encode())[0] + "</법령>".encode(),
])
def test_does_not_publish_or_cache_invalid_live_response(tmp_path, monkeypatch, bad):
    repo, xml, _ = _daily_laws(monkeypatch, tmp_path, ordinary=True)
    previous = cache.get_detail("293659")
    xml["293659"] = bad(xml["293659"])
    with pytest.raises(RuntimeError, match="293659"):
        update.update(check_full_list=True)
    assert cache.get_detail("293659") == previous
    assert not update._committed_msts()
    assert not (repo / "kr").exists()


def test_cache_only_backfill_keeps_unlisted_source(tmp_path, monkeypatch):
    _, _, calls = _daily_laws(monkeypatch, tmp_path, ordinary=True)
    previous = cache.get_detail("293659")
    monkeypatch.setattr(update, "fetch_history_inventory", dict)
    record = SimpleNamespace(mst="293659", law_name="농수산물 품질관리법 시행규칙", amendment="일부개정",
                             law_type="해양수산부령", promulgation_date="20261229", promulgation_number="00842")
    monkeypatch.setattr(update, "audit_history_vs_git", lambda **kw: SimpleNamespace(
        missing_in_git_with_valid_detail=[record],
    ))
    assert update.update(check_full_list=True, backfill_missing_from_cache=True) == 1
    assert calls == []
    assert cache.get_detail("293659") == previous


@pytest.mark.parametrize("has_xml", [False, True])
def test_published_law_restores_missing_history_on_another_runner(tmp_path, monkeypatch, has_xml):
    _, xml, calls = _daily_laws(monkeypatch, tmp_path, ordinary=True)
    assert update.update(check_full_list=True) == 1
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "second-runner")
    if has_xml:
        cache.put_detail("293659", xml["293659"])
    assert update.update(check_full_list=True) == 0
    rows = cache.get_history("농수산물 품질관리법 시행규칙")
    assert rows and [row["법령일련번호"] for row in rows] == ["293659"]
    assert cache.get_detail("293659") == xml["293659"]
    assert calls == ["293659"] * (1 if has_xml else 2)


@pytest.mark.parametrize("damaged", [False, True])
def test_published_cache_recovery_requires_exact_git_content(tmp_path, monkeypatch, caplog, damaged):
    repo, xml, calls = _daily_laws(monkeypatch, tmp_path, ordinary=True)
    mst = "293659"
    previous = b"<broken" if damaged else cache.get_detail(mst)
    assert update.update(check_full_list=True) == 1
    cache.put_detail(mst, previous)
    cache.put_history("농수산물 품질관리법 시행규칙", [])
    xml[mst] = xml[mst].replace("본문".encode(), b"different")
    assert update.update(check_full_list=True, days=0) == 0
    assert calls == [mst]
    assert update.update(check_full_list=True) == 0
    assert calls == [mst, mst]
    assert "293659" in caplog.text
    assert cache.get_detail(mst) == previous
    assert cache.get_history("농수산물 품질관리법 시행규칙") == []
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)
