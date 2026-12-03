"""Bug mining, step three: judging mined fixes and counting only the real ones."""

from __future__ import annotations

import subprocess
from pathlib import Path

from shipshape.corpus_label import Labeller
from shipshape.mining_judge import (
    AIJudgement,
    Real,
    Static,
    agreement,
    case_diff,
    judge_sheet,
    judged_rows,
    load_judgements,
    spot_check,
    static_misses,
    store,
)
from shipshape.mining_scan import MinedCase, Outcome


def _case(
    key: str, outcome: Outcome, topics: tuple[str, ...] = ("seed",), **extra: str
) -> MinedCase:
    return MinedCase(
        key=key,
        project=key.split("@")[0],
        url="https://github.com/o/r",
        commit=extra.get("commit", "c" * 40),
        parent=extra.get("parent", "d" * 40),
        subject="Set the seed",
        topics=list(topics),
        checks=["repro.missing-seed"],
        files=["train.py", "nb.ipynb"],
        source="github",
        outcome=outcome,
    )


def _answer(key: str, real: str, static: str = "maybe") -> AIJudgement:
    return AIJudgement(key=key, real=Real(real), static=Static(static), reason=f"r-{key}")


def test_a_person_overrides_an_ai_and_keeps_its_verdict(tmp_path: Path) -> None:
    path = tmp_path / "judgements.yaml"
    cases = [_case("a@1", Outcome.CAUGHT), _case("b@2", Outcome.MISSED)]

    assert store(path, [_answer("a@1", "y"), _answer("zz@9", "y")], cases, Labeller.AI) == (1, 1)
    assert store(path, [_answer("a@1", "n")], cases, Labeller.PERSON) == (1, 0)
    assert store(path, [_answer("a@1", "y")], cases, Labeller.AI) == (0, 1)  # person wins

    stored = load_judgements(path)["a@1"]
    assert (stored.real, stored.judge, stored.ai_real, stored.ai_reason) == (
        Real.NO,
        Labeller.PERSON,
        Real.YES,
        "r-a@1",
    )
    assert agreement(load_judgements(path)) == (0, 1)


def test_only_real_fixes_count(tmp_path: Path) -> None:
    path = tmp_path / "judgements.yaml"
    cases = [
        _case("a@1", Outcome.CAUGHT),
        _case("b@2", Outcome.MISSED),
        _case("c@3", Outcome.MISSED),  # judged not a real fix
        _case("d@4", Outcome.NO_RULE, topics=("preprocessing",)),
        _case("e@5", Outcome.MISSED),  # not judged
    ]
    answers = [
        _answer("a@1", "y"),
        _answer("b@2", "y", "yes"),
        _answer("c@3", "n"),
        _answer("d@4", "y", "yes"),
    ]
    store(path, answers, cases, Labeller.AI)
    judgements = load_judgements(path)

    rows = {row.topic: row for row in judged_rows(cases, judgements)}

    assert (rows["seed"].real, rows["seed"].judged) == (2, 3)
    assert rows["seed"].outcomes[Outcome.CAUGHT] == 1
    assert rows["seed"].outcomes[Outcome.MISSED] == 1
    assert rows["preprocessing"].outcomes[Outcome.NO_RULE] == 1
    assert static_misses(cases, judgements) == {
        ("seed", Static.YES): 1,
        ("preprocessing", Static.YES): 1,
    }


def test_spot_check_mixes_yes_and_other_and_is_seeded(tmp_path: Path) -> None:
    path = tmp_path / "judgements.yaml"
    cases = [_case(f"p{n}@{n}", Outcome.MISSED) for n in range(30)]
    store(
        path,
        [_answer(c.key, "y" if n % 2 else "n") for n, c in enumerate(cases)],
        cases,
        Labeller.AI,
    )
    judgements = load_judgements(path)

    keys = spot_check(judgements, count=10)

    assert len(keys) == 10
    assert sum(judgements[k].real is Real.YES for k in keys) == 5
    assert spot_check(judgements, count=10) == keys


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_the_judge_sees_the_diff_without_notebook_noise(tmp_path: Path) -> None:
    repo = tmp_path / "p"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    (repo / "train.py").write_text("x = 1\n", encoding="utf-8")
    nb = '{\n "cells": [\n  {\n   "execution_count": 3,\n   "source": ["x = 1"]\n  }\n ]\n}\n'
    (repo / "nb.ipynb").write_text(nb, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "one")
    parent = _git(repo, "rev-parse", "HEAD")
    (repo / "train.py").write_text("import random\nrandom.seed(0)\nx = 1\n", encoding="utf-8")
    nb2 = nb.replace('"execution_count": 3', '"execution_count": 9').replace("x = 1", "x = 2")
    (repo / "nb.ipynb").write_text(nb2, encoding="utf-8")
    _git(repo, "commit", "--quiet", "-am", "Set the seed")
    commit = _git(repo, "rev-parse", "HEAD")
    case = _case("p@1", Outcome.CAUGHT, commit=commit, parent=parent)

    diff = case_diff(repo, case)
    sheet = judge_sheet([case], tmp_path, {"p@1": "Set the seed\n\nso runs repeat"})

    assert "+random.seed(0)" in diff
    assert '+   "source": ["x = 2"]' in diff
    assert "execution_count" not in diff
    assert "> so runs repeat" in sheet
    assert "caught" not in sheet.lower()
