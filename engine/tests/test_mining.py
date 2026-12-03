"""Bug mining: which commit messages count as bug fixes, and finding them in real history."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from shipshape.corpus import CorpusProject, fetch_project
from shipshape.mining import (
    MiningError,
    MiningRun,
    history,
    load_run,
    mine_project,
    patient,
    save_run,
    search_github,
    topics_in,
)


def _names(message: str) -> list[str]:
    return [topic.name for topic in topics_in(message)]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Fix data leakage between train and test", ["leakage"]),
        ("fix memory leak in dataloader", []),
        ("Split by patient instead of by beat", ["split"]),
        ("use GroupKFold so subjects don't repeat", ["split"]),
        ("split string on commas", []),
        ("set random_state for reproducibility", ["seed"]),
        ("call model.eval() before validation", ["eval-mode"]),
        ("add optimizer.zero_grad()", ["zero-grad"]),
        ("stop choosing the best epoch on the test set", ["test-set"]),
        ("fit the scaler on the training data only", ["preprocessing"]),
        ("normalize colours in the plot", []),
        ("Shuffle the training loader", ["shuffle"]),
        ("Update README", []),
    ],
)
def test_topics_in_commit_messages(message: str, expected: list[str]) -> None:
    assert _names(message) == expected


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def upstream(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """A repository whose history has one real fix among unrelated commits."""
    repo = tmp_path / "upstream"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    shas = {
        "start": _commit(repo, {"train.py": "x = 1\n", "README.md": "# r\n"}, "start"),
        "seed": _commit(repo, {"train.py": "seed = 0\n"}, "Set the random seed\n\nfor runs"),
        "docs": _commit(repo, {"README.md": "# seeds\n"}, "Document the seed"),
        "new": _commit(repo, {"extra.py": "y = 2\n"}, "add leakage test helper"),
        "other": _commit(repo, {"train.py": "seed = 1\n"}, "tidy"),
    }
    return repo, shas


def _project(commit: str) -> CorpusProject:
    return CorpusProject(
        name="demo",
        url="https://github.com/someone/demo",
        commit=commit,
        category="student",
        licence="MIT",
    )


def test_mining_finds_fixes_in_shallow_clones(
    tmp_path: Path, upstream: tuple[Path, dict[str, str]]
) -> None:
    repo, shas = upstream
    project = _project(shas["other"])
    cache = tmp_path / "cache"
    fetch_project(project, cache, remote=str(repo))
    assert len(history(cache / "demo", shas["other"], 50)) == 1  # depth 1 so far

    searched, found = mine_project(project, cache, depth=50, remote=str(repo))

    # The docs commit changes no code, and the new file has nothing to compare before it;
    # the first commit has no parent to compare with.
    assert searched == 5
    (fix,) = found
    assert (fix.commit, fix.parent) == (shas["seed"], shas["start"])
    assert (fix.subject, fix.topics, fix.checks) == (
        "Set the random seed",
        ["seed"],
        ["repro.missing-seed"],
    )
    assert fix.files == ["train.py"]
    assert fix.key == f"demo@{shas['seed'][:12]}"
    assert (cache / "demo" / "train.py").read_text(encoding="utf-8") == "seed = 1\n"


def test_mining_needs_the_pinned_checkout(tmp_path: Path) -> None:
    with pytest.raises(MiningError, match="corpus fetch"):
        mine_project(_project("b" * 40), tmp_path / "cache")


def test_runs_round_trip(tmp_path: Path) -> None:
    run = MiningRun(depth=10, searched={"demo": 3}, skipped={"lib": "clean control"})
    path = tmp_path / "mining" / "candidates.json"

    save_run(run, path)

    assert load_run(path) == run


def test_only_the_start_of_a_long_message_counts() -> None:
    passing = "Add the race simulator" + chr(10) * 2 + "Faster cache." + chr(10) * 2
    passing += "Evaluation stays leakage-safe and the seed is fixed."
    assert _names(passing) == []
    assert _names("Refactor" + chr(10) * 2 + "This fixes a data leak in the split.") == ["leakage"]


SHA = "c" * 40
PARENT = "d" * 40


def _hit(repo: str, message: str, sha: str = SHA, parents: int = 1, fork: bool = False) -> dict:
    return {
        "sha": sha,
        "parents": [{"sha": PARENT}] * parents,
        "repository": {"fullName": repo, "isFork": fork, "isPrivate": False},
        "commit": {
            "message": message,
            "author": {"date": "2026-01-02T10:00:00Z", "email": "someone@example.com"},
        },
    }


def test_github_search_keeps_real_looking_fixes_in_python_repos() -> None:
    hits = [
        _hit("a/model", "Fix data leakage: split by patient", sha="1" * 40),
        _hit("a/model", "Fix data leakage again", sha="2" * 40),
        _hit("a/model", "fix leakage once more", sha="3" * 40),  # over the per-repo limit
        _hit("b/site", "Fix data leakage", sha="4" * 40),  # a JavaScript repository
        _hit("c/fork", "Fix data leakage", sha="5" * 40, fork=True),
        _hit("d/merge", "Fix data leakage", sha="6" * 40, parents=2),
        _hit("e/mem", "Fix memory leak", sha="7" * 40),
        _hit("f/corpus", "Fix data leakage", sha="8" * 40),  # already in the corpus
        _hit("g/docs", "Fix data leakage", sha="9" * 40),  # changes no code
    ]
    languages = {"a/model": "Python", "b/site": "JavaScript", "g/docs": "Jupyter Notebook"}
    calls: list[list[str]] = []

    def gh(args: list[str]) -> str:
        calls.append(args)
        if args[0] == "search":
            return json.dumps(hits)
        path = args[1]
        if path.count("/") == 2:
            repo = path.removeprefix("repos/")
            return json.dumps({"language": languages[repo], "license": None, "size": 100})
        files = [{"filename": "README.md", "status": "modified"}]
        if path.startswith("repos/a/"):
            files += [
                {"filename": "train.py", "status": "modified"},
                {"filename": "new.py", "status": "added"},
            ]
        return json.dumps({"files": files})

    found, failed = search_github(["leak"], gh, exclude={"https://github.com/f/corpus"}, pause=0)

    assert failed == {}
    assert [c.commit[0] for c in found] == ["1", "2"]
    first = found[0]
    assert (first.project, first.url, first.parent) == (
        "a__model",
        "https://github.com/a/model",
        PARENT,
    )
    assert (first.topics, first.files, first.source, first.licence, first.date) == (
        ["leakage", "split"],
        ["train.py"],
        "github",
        "none",
        "2026-01-02",
    )
    assert "someone@example.com" not in first.model_dump_json()
    assert sum(c[0] == "search" for c in calls) == 1


def test_a_failed_search_is_reported_and_the_rest_kept() -> None:
    def gh(args: list[str]) -> str:
        if args[2] == "broken":
            raise MiningError("gh search: HTTP 422")
        return "[]"

    seen: list[str] = []
    found, failed = search_github(
        ["broken", "fine"], gh, pause=0, progress=lambda query, _: seen.append(query)
    )

    assert seen == ["broken", "fine"]
    assert found == []
    assert failed == {"broken": "gh search: HTTP 422"}


def test_patient_gh_retries_once_after_a_rate_limit() -> None:
    answers = [MiningError("gh api: secondary rate limit"), "ok"]

    def gh(args: list[str]) -> str:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert patient(gh, pause=0, wait=0)(["api", "x"]) == "ok"
    with pytest.raises(MiningError, match="404"):
        patient(lambda args: (_ for _ in ()).throw(MiningError("404")), pause=0, wait=0)(["x"])
