"""The private corpus: manifest checks and fetching a project at a pinned commit."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from shipshape.corpus import (
    CorpusError,
    CorpusProject,
    FetchStatus,
    fetch_project,
    head_commit,
    load_manifest,
)

SHA = "a" * 40


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def upstream(tmp_path: Path) -> tuple[Path, str, str]:
    """A local repository with two commits; returns (path, first commit, second commit)."""
    repo = tmp_path / "upstream"
    (repo / "src").mkdir(parents=True)
    (repo / "data").mkdir()
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    (repo / "src" / "train.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "data" / "big.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    _git(repo, "init", "--quiet")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "one")
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "train.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "commit", "--quiet", "-am", "two")
    return repo, first, _git(repo, "rev-parse", "HEAD")


def _project(commit: str, paths: list[str] | None = None) -> CorpusProject:
    return CorpusProject(
        name="demo",
        url="https://github.com/someone/demo",
        commit=commit,
        category="student",
        licence="MIT",
        paths=paths or [],
    )


def _manifest(tmp_path: Path, url: str = "https://github.com/o/a", commit: str = SHA) -> Path:
    path = tmp_path / "manifest.yaml"
    path.write_text(
        "cache: ../cache\nprojects:\n"
        f"  - {{name: a, url: '{url}', commit: '{commit}', category: paper, licence: MIT}}\n",
        encoding="utf-8",
    )
    return path


def test_manifest_is_checked(tmp_path: Path) -> None:
    manifest = load_manifest(_manifest(tmp_path))
    assert manifest.cache == (tmp_path.parent / "cache").resolve()
    assert manifest.projects[0].category == "paper"
    with pytest.raises(CorpusError, match="40-character"):
        load_manifest(_manifest(tmp_path, commit="abc123"))
    with pytest.raises(CorpusError, match=r"github.com"):
        load_manifest(_manifest(tmp_path, url="http://example.com/o/a"))


def test_fetch_pins_the_commit_and_skips_when_up_to_date(
    tmp_path: Path, upstream: tuple[Path, str, str]
) -> None:
    repo, first, _ = upstream
    cache = tmp_path / "cache"
    project = _project(first)

    result = fetch_project(project, cache, remote=str(repo))
    assert result.status is FetchStatus.FETCHED, result.detail
    assert head_commit(cache / "demo") == first
    assert (cache / "demo" / "src" / "train.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (cache / "demo" / "data" / "big.csv").exists()  # data files never come
    assert fetch_project(project, cache, remote=str(repo)).status is FetchStatus.UP_TO_DATE


def test_sparse_checkout_keeps_top_level_files_and_named_folders(
    tmp_path: Path, upstream: tuple[Path, str, str]
) -> None:
    repo, _, _ = upstream
    cache = tmp_path / "cache"

    (repo / "tools").mkdir()
    (repo / "tools" / "plot.py").write_text("y = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "three")
    third = _git(repo, "rev-parse", "HEAD")

    result = fetch_project(_project(third, ["src"]), cache, remote=str(repo))
    assert result.status is FetchStatus.FETCHED, result.detail
    assert (cache / "demo" / "README.md").exists()
    assert (cache / "demo" / "src" / "train.py").read_text(encoding="utf-8") == "x = 2\n"
    assert not (cache / "demo" / "tools").exists()
    assert not (cache / "demo" / "data").exists()


def test_a_folder_that_is_not_our_clone_is_never_touched(
    tmp_path: Path, upstream: tuple[Path, str, str]
) -> None:
    repo, first, _ = upstream
    mine = tmp_path / "cache" / "demo"
    mine.mkdir(parents=True)
    (mine / "notes.txt").write_text("keep\n", encoding="utf-8")

    result = fetch_project(_project(first), tmp_path / "cache", remote=str(repo))
    assert result.status is FetchStatus.FAILED
    assert "move it away" in result.detail
    assert (mine / "notes.txt").read_text(encoding="utf-8") == "keep\n"


def test_a_missing_commit_fails_with_a_reason(
    tmp_path: Path, upstream: tuple[Path, str, str]
) -> None:
    repo, _, _ = upstream
    result = fetch_project(_project("b" * 40), tmp_path / "cache", remote=str(repo))
    assert result.status is FetchStatus.FAILED
    assert result.detail.startswith("git fetch")
