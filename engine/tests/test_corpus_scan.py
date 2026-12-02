"""Scanning the corpus without AI, the per-check summary, and comparing two scans."""

from __future__ import annotations

import subprocess
from pathlib import Path

from shipshape.corpus import Category, CorpusProject, Manifest
from shipshape.corpus_scan import (
    CorpusSummary,
    ProjectSummary,
    attention,
    check_rows,
    diff_summaries,
    grades_by_category,
    load_summary,
    scan_corpus,
)

SEEDLESS = "import random\n\n\ndef pick(items):\n    return random.choice(items)\n"


def _repo(folder: Path, files: dict[str, str]) -> str:
    folder.mkdir(parents=True)
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "--quiet"], ["add", "."], ["commit", "--quiet", "-m", "one"]):
        subprocess.run([*git, *args], cwd=folder, check=True, capture_output=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], cwd=folder, capture_output=True, text=True)
    return head.stdout.strip()


def _project(name: str, commit: str, category: str = "student") -> CorpusProject:
    return CorpusProject(
        name=name,
        url=f"https://github.com/o/{name}",
        commit=commit,
        category=category,
        licence="MIT",
    )


def test_scan_writes_reports_and_skips_projects_at_another_commit(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    sha = _repo(cache / "seedless", {"pick.py": SEEDLESS})
    manifest = Manifest(
        cache=cache,
        projects=[
            _project("seedless", sha),
            _project("not-fetched", "b" * 40, "clean"),
        ],
    )
    out = tmp_path / "results" / "v1"

    summary = scan_corpus(manifest, out, "v1")

    (project,) = summary.projects
    assert project.name == "seedless" and project.commit == sha
    assert project.places["repro.missing-seed"] == 1
    assert summary.missing == ["not-fetched"]
    assert (out / "seedless.json").exists()
    assert load_summary(out) == summary


def _summary(label: str, *projects: ProjectSummary) -> CorpusSummary:
    return CorpusSummary(
        label=label, engine_version="0", scoring_version=1, projects=list(projects)
    )


def _p(name: str, category: str, grade: str, **places: int) -> ProjectSummary:
    return ProjectSummary(
        name=name,
        category=category,
        commit="a" * 40,
        grade=grade,
        lines_of_code=10,
        seconds=0.1,
        places={k.replace("_", "-").replace("--", "."): v for k, v in places.items()},
    )


def test_rows_grades_and_what_needs_a_look() -> None:
    summary = _summary(
        "v1",
        _p("a", "paper", "B", repro__missing_seed=2, lint__unused_import=5),
        _p("b", "clean", "A", lint__unused_import=1),
        _p("c", "student", "", lint__unused_import=3),
    )
    checks = ["lint.unused-import", "repro.missing-seed", "structure.import-cycle"]

    rows = {r.check_id: r for r in check_rows(summary, checks)}
    assert (rows["lint.unused-import"].projects, rows["lint.unused-import"].places) == (3, 9)
    assert rows["repro.missing-seed"].by_category[Category.PAPER] == 1
    grades = grades_by_category(summary)
    assert grades[Category.CLEAN]["A"] == 1 and grades[Category.STUDENT]["-"] == 1

    look = attention(summary, list(rows.values()))
    assert look.noisy == ["lint.unused-import"]
    assert look.silent == ["structure.import-cycle"]
    assert look.in_clean == ["lint.unused-import"]


def test_diff_shows_check_and_grade_changes() -> None:
    before = _summary(
        "old", _p("a", "paper", "C", repro__missing_seed=2), _p("gone", "kaggle", "B")
    )
    after = _summary(
        "new",
        _p("a", "paper", "B", repro__missing_seed=1, lint__unused_import=1),
        _p("added", "ai", "A"),
    )

    changes = diff_summaries(before, after)

    by_check = {c.check_id: c for c in changes.checks}
    assert (
        by_check["repro.missing-seed"].places_before,
        by_check["repro.missing-seed"].places_after,
    ) == (2, 1)
    assert by_check["lint.unused-import"].projects_after == 1
    assert changes.grades == [("a", "C", "B")]
    assert (changes.only_before, changes.only_after) == (["gone"], ["added"])
