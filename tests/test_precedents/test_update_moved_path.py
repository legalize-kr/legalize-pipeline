"""A refreshed precedent keeps one file when upstream corrects a field of its path."""

import subprocess
from pathlib import Path

import pytest

import precedents.update as update_mod

OLD_PATH = "민사/대법원/대법원_2024-01-01_2024다1.md"
NEW_PATH = "민사/대법원/대법원_2024-01-01_2024다2.md"


def _prec_xml(serial: str, case_no: str) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<PrecService>
  <판례정보일련번호>{serial}</판례정보일련번호>
  <사건명>테스트</사건명>
  <사건번호>{case_no}</사건번호>
  <선고일자>20240101</선고일자>
  <법원명>대법원</법원명>
  <법원종류코드>400201</법원종류코드>
  <사건종류명>민사</사건종류명>
  <판례내용>본문</판례내용>
</PrecService>
""".encode("utf-8")


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotePath=false", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _tracked(repo: Path) -> list[str]:
    return sorted(_git(repo, "ls-files").splitlines())


def _publish(repo: Path, source: dict[str, bytes], case_numbers: dict[str, str]) -> None:
    """Publish each serial under its original case number."""
    for serial, case_no in case_numbers.items():
        source[serial] = _prec_xml(serial, case_no)
    stats = update_mod.run(output_dir=repo, check_full_list=True)
    assert stats["committed"] == len(case_numbers)


@pytest.fixture
def source(monkeypatch) -> dict[str, bytes]:
    """Detail XML by serial, standing in for the listing and the detail API."""
    source: dict[str, bytes] = {}
    monkeypatch.setattr(update_mod, "fetch_all_ids", lambda **kwargs: list(source))
    monkeypatch.setattr(update_mod, "get_precedent_detail", lambda prec_id, *, refresh=False: source[prec_id])
    return source


@pytest.fixture
def repo(tmp_path, monkeypatch, source):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in [("user.name", "Test"), ("user.email", "test@example.invalid")]:
        _git(repo, "config", key, value)
    # The README quotes a serial on the line where a precedent stores its own.
    (repo / "README.md").write_text("---\n판례일련번호: '101'\n---\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "initial")
    monkeypatch.setattr(update_mod.cache, "PREC_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: [])
    monkeypatch.setattr(update_mod, "ensure_headroom", lambda **kwargs: None)
    monkeypatch.setattr(update_mod, "record_requests", lambda *args, **kwargs: None)
    return repo


@pytest.mark.parametrize("mode", ["date-window", "refresh-all"])
def test_refresh_replaces_the_file_of_a_precedent_whose_path_changed(repo, source, monkeypatch, mode):
    _publish(repo, source, {"101": "2024다1"})
    assert _tracked(repo) == ["README.md", OLD_PATH]
    source["101"] = _prec_xml("101", "2024다2")
    if mode == "date-window":
        monkeypatch.setattr(
            update_mod,
            "_collect_recent_ids",
            lambda days: [{"판례일련번호": "101", "선고일자": "20240101", "_source": "date"}],
        )

    def refresh() -> dict:
        return update_mod.run(
            output_dir=repo,
            check_full_list=True,
            refresh_recent=True,
            refresh_all=mode == "refresh-all",
        )

    stats = refresh()

    assert stats["committed"] == stats["covered"] == 1
    assert stats["missing"] == stats["errors"] == 0
    assert _tracked(repo) == ["README.md", NEW_PATH]
    assert _git(repo, "status", "--porcelain") == ""
    # One commit carries both sides, so no revision publishes the decision twice.
    changes = _git(repo, "show", "--no-renames", "--name-status", "--format=", "HEAD")
    assert sorted(changes.splitlines()) == [f"A\t{NEW_PATH}", f"D\t{OLD_PATH}"]
    assert refresh()["committed"] == 0


def test_refresh_keeps_another_precedent_that_already_uses_the_new_path(repo, source):
    _publish(repo, source, {"101": "2024다1", "102": "2024다2"})
    moved = "민사/대법원/대법원_2024-01-01_2024다2_101.md"
    source["101"] = _prec_xml("101", "2024다2")

    stats = update_mod.run(output_dir=repo, check_full_list=True, refresh_recent=True, refresh_all=True)

    assert stats["committed"] == 1
    assert stats["covered"] == 2
    assert _tracked(repo) == sorted(["README.md", NEW_PATH, moved])
    assert update_mod._frontmatter_serial(repo / NEW_PATH) == "102"
    assert update_mod._frontmatter_serial(repo / moved) == "101"
    assert _git(repo, "status", "--porcelain") == ""


def test_dry_run_leaves_the_previous_file_in_place(repo, source):
    _publish(repo, source, {"101": "2024다1"})
    head = _git(repo, "rev-parse", "HEAD")
    source["101"] = _prec_xml("101", "2024다2")

    update_mod.run(output_dir=repo, check_full_list=True, refresh_recent=True, refresh_all=True, dry_run=True)

    assert _git(repo, "rev-parse", "HEAD") == head
    assert _tracked(repo) == ["README.md", OLD_PATH]
    assert _git(repo, "status", "--porcelain") == ""


def test_published_paths_must_be_readable_before_anything_is_removed(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    # No commit yet, so HEAD cannot say where a decision is published.
    with pytest.raises(RuntimeError, match="precedent paths"):
        update_mod._repo_paths_by_serial(tmp_path)


def test_previous_path_is_removed_literally_not_as_a_wildcard(repo, source):
    # Git would read the brackets of the first path as a set that matches the second file.
    _publish(repo, source, {"101": "[2024다1]", "102": "2"})
    bracketed = "민사/대법원/대법원_2024-01-01_[2024다1].md"
    other = "민사/대법원/대법원_2024-01-01_2.md"
    assert _tracked(repo) == sorted(["README.md", bracketed, other])
    source["101"] = _prec_xml("101", "2024다3")

    stats = update_mod.run(output_dir=repo, check_full_list=True, refresh_recent=True, refresh_all=True)

    assert stats["committed"] == 1
    assert _tracked(repo) == sorted(["README.md", other, "민사/대법원/대법원_2024-01-01_2024다3.md"])
    assert update_mod._frontmatter_serial(repo / other) == "102"
    assert _git(repo, "status", "--porcelain") == ""


def test_two_precedents_can_exchange_paths_in_one_run(repo, source):
    _publish(repo, source, {"101": "2024다1", "102": "2024다2"})
    source["101"] = _prec_xml("101", "2024다2")
    source["102"] = _prec_xml("102", "2024다1")

    stats = update_mod.run(output_dir=repo, check_full_list=True, refresh_recent=True, refresh_all=True)

    assert stats["committed"] == stats["covered"] == 2
    assert stats["missing"] == stats["errors"] == 0
    # 101 arrives while 102 still holds the path, so it keeps the serial suffix.
    moved = "민사/대법원/대법원_2024-01-01_2024다2_101.md"
    assert _tracked(repo) == sorted(["README.md", OLD_PATH, moved])
    assert update_mod._frontmatter_serial(repo / OLD_PATH) == "102"
    assert update_mod._frontmatter_serial(repo / moved) == "101"
    assert _git(repo, "status", "--porcelain") == ""


def test_file_that_carries_another_serial_is_never_removed(repo, source, monkeypatch):
    _publish(repo, source, {"101": "2024다1", "102": "2024다5"})
    other = "민사/대법원/대법원_2024-01-01_2024다5.md"
    # The snapshot of HEAD is taken once, so it can name a path that another decision holds by now.
    monkeypatch.setattr(update_mod, "_repo_paths_by_serial", lambda output_dir: {"101": [OLD_PATH, other]})
    source["101"] = _prec_xml("101", "2024다2")

    stats = update_mod.run(output_dir=repo, check_full_list=True, refresh_recent=True, refresh_all=True)

    assert stats["committed"] == 1
    assert stats["errors"] == 0
    assert _tracked(repo) == sorted(["README.md", NEW_PATH, other])
    assert update_mod._frontmatter_serial(repo / other) == "102"


def test_only_the_frontmatter_serial_identifies_a_published_file(repo, source):
    _publish(repo, source, {"101": "2024다1"})
    # A document that quotes the serial below its own frontmatter is not that precedent.
    (repo / "인용.md").write_text("---\n판례일련번호: '555'\n---\n판례일련번호: '101'\n", encoding="utf-8")
    _git(repo, "add", "인용.md")
    _git(repo, "commit", "-qm", "quote")

    assert update_mod._repo_paths_by_serial(repo) == {"101": [OLD_PATH], "555": ["인용.md"]}
