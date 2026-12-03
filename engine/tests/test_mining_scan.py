"""Bug mining, step two: picking fixes and scanning the code before and after each."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from shipshape.mining import Candidate, MiningRun
from shipshape.mining_scan import (
    MinedCase,
    Outcome,
    Place,
    classify,
    load_cases,
    outcome_table,
    save_cases,
    scan_case,
    select,
)

UNSEEDED = "import numpy as np\n\nx = np.random.rand(10)\nprint(x)\n"
SEEDED = "import numpy as np\n\nnp.random.seed(0)\nx = np.random.rand(10)\nprint(x)\n"


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _repo(tmp_path: Path, after: str) -> tuple[Path, str, str]:
    """A repository whose second commit changes train.py from UNSEEDED to ``after``."""
    repo = tmp_path / "upstream"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    (repo / "train.py").write_text(UNSEEDED, encoding="utf-8")
    (repo / "results.csv").write_text("a\n1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "start")
    parent = _git(repo, "rev-parse", "HEAD")
    (repo / "train.py").write_text(after, encoding="utf-8")
    _git(repo, "commit", "--quiet", "-am", "Set the random seed")
    return repo, parent, _git(repo, "rev-parse", "HEAD")


def _candidate(
    commit: str = "c" * 40,
    parent: str = "d" * 40,
    project: str = "o__r",
    topics: tuple[str, ...] = ("seed",),
    checks: tuple[str, ...] = ("repro.missing-seed",),
    source: str = "github",
) -> Candidate:
    return Candidate(
        project=project,
        url=f"https://github.com/{project.replace('__', '/')}",
        commit=commit,
        parent=parent,
        date="2026-01-01",
        subject="Set the random seed",
        message="Set the random seed",
        topics=list(topics),
        checks=list(checks),
        files=["train.py"],
        source=source,
    )


def test_a_fix_that_removes_the_flag_is_caught(tmp_path: Path) -> None:
    repo, parent, commit = _repo(tmp_path, SEEDED)
    cache = tmp_path / "cache"

    case = scan_case(_candidate(commit, parent), cache, remote=str(repo))

    assert case.outcome is Outcome.CAUGHT, case.detail
    assert [(p.check_id, p.path, p.line) for p in case.before] == [
        ("repro.missing-seed", "train.py", 3)
    ]
    assert case.after == []
    assert not (cache / "o__r" / "results.csv").exists()  # data files never checked out


def test_a_fix_shipshape_never_flagged_is_missed(tmp_path: Path) -> None:
    repo, parent, commit = _repo(tmp_path, SEEDED)
    leak = _candidate(
        commit, parent, topics=("leakage",), checks=("correctness.missing-eval-mode",)
    )

    case = scan_case(leak, tmp_path / "cache", remote=str(repo))

    assert case.outcome is Outcome.MISSED


def test_topics_without_a_rule_are_not_scanned(tmp_path: Path) -> None:
    case = scan_case(_candidate(topics=("shuffle",), checks=()), tmp_path / "cache")

    assert case.outcome is Outcome.NO_RULE
    assert not (tmp_path / "cache").exists()


def test_an_unreachable_repository_fails_softly(tmp_path: Path) -> None:
    missing = str(tmp_path / "nowhere")

    case = scan_case(_candidate(), tmp_path / "cache", remote=missing)

    assert case.outcome is Outcome.FAILED
    assert case.detail


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (0, 0, Outcome.MISSED),
        (2, 1, Outcome.CAUGHT),
        (1, 1, Outcome.STILL_FLAGGED),
        (1, 2, Outcome.STILL_FLAGGED),
    ],
)
def test_classify(before: int, after: int, expected: Outcome) -> None:
    place = Place(check_id="repro.missing-seed", path="train.py")
    assert classify([place] * before, [place] * after) is expected


def test_selection_is_balanced_seeded_and_one_per_project() -> None:
    candidates = (
        [_candidate(commit=f"{n:040d}", project=f"o__seed{n}") for n in range(30)]
        + [
            _candidate(commit=f"{n + 100:040d}", project="o__same", topics=("leakage",))
            for n in range(3)
        ]
        + [_candidate(commit="f" * 40, project="corpusproject", source="corpus")]
    )
    run = MiningRun(candidates=candidates)

    chosen = select(run, per_topic=5)

    assert chosen[0].project == "corpusproject"
    assert sum(c.project == "o__same" for c in chosen) == 1
    assert sum(c.topics == ["seed"] and c.source == "github" for c in chosen) == 5
    assert [c.key for c in select(run, per_topic=5)] == [c.key for c in chosen]


def test_cases_round_trip_and_table(tmp_path: Path) -> None:
    case = MinedCase.model_validate(
        {**_candidate().model_dump(), "key": "o__r@cccc", "outcome": "caught"}
    )
    path = tmp_path / "cases.json"

    save_cases([case], path)

    assert load_cases(path) == [case]
    assert load_cases(tmp_path / "none.json") == []
    assert outcome_table([case])["seed"][Outcome.CAUGHT] == 1
