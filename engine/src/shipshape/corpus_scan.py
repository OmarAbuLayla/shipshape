"""Scan the whole corpus without AI and summarise it per check and per category.

Each run writes one JSON report per project and a ``summary.json`` into a results folder
named by a label (the engine version unless given). Two summaries can be compared with
:func:`diff_summaries`, so a change to a check shows its effect on every project at once.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, Field

from shipshape import __version__
from shipshape.analyzer import analyze
from shipshape.corpus import Category, CorpusError, Manifest, head_commit
from shipshape.scoring import SCORING_VERSION

# A check that fires in at least this share of projects is probably too noisy.
NOISY_SHARE = 0.8


class ProjectSummary(BaseModel):
    """One project's result: grade, size and places per check."""

    name: str
    category: Category
    commit: str
    grade: str
    lines_of_code: int
    seconds: float
    places: dict[str, int] = Field(default_factory=dict)  # check id -> places flagged
    errors: list[str] = Field(default_factory=list)


class CorpusSummary(BaseModel):
    """Everything one corpus scan found, without the findings themselves."""

    label: str
    engine_version: str
    scoring_version: int
    projects: list[ProjectSummary] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)  # not fetched, or at another commit


@dataclass(frozen=True)
class CheckRow:
    """How one check behaved across the corpus."""

    check_id: str
    projects: int
    places: int
    by_category: dict[Category, int]


def results_dir(manifest_path: Path, label: str) -> Path:
    """Where a scan labelled ``label`` keeps its reports."""
    return manifest_path.parent / "results" / label


def scan_corpus(
    manifest: Manifest, out: Path, label: str = __version__, only: list[str] | None = None
) -> CorpusSummary:
    """Scan every fetched project (no AI), write its report to ``out`` and return a summary.

    Projects that are not fetched, or not at their pinned commit, are listed as missing
    instead of being scanned, so a summary never mixes commits.
    """
    wanted = set(only or [])
    unknown = wanted - {p.name for p in manifest.projects}
    if unknown:
        raise CorpusError(f"not in the manifest: {', '.join(sorted(unknown))}")
    out.mkdir(parents=True, exist_ok=True)
    summary = CorpusSummary(
        label=label, engine_version=__version__, scoring_version=SCORING_VERSION
    )
    for project in manifest.projects:
        if wanted and project.name not in wanted:
            continue
        root = manifest.cache / project.name
        if head_commit(root) != project.commit:
            summary.missing.append(project.name)
            continue
        start = time.perf_counter()
        report = analyze(root)
        seconds = round(time.perf_counter() - start, 1)
        (out / f"{project.name}.json").write_text(
            report.model_dump_json(indent=1), encoding="utf-8"
        )
        places: Counter[str] = Counter()
        for finding in report.findings:
            places[finding.check_id] += len(finding.locations)
        summary.projects.append(
            ProjectSummary(
                name=project.name,
                category=project.category,
                commit=project.commit,
                grade=report.grade,
                lines_of_code=report.stats.lines_of_code,
                seconds=seconds,
                places=dict(sorted(places.items())),
                errors=report.check_errors,
            )
        )
    (out / "summary.json").write_text(summary.model_dump_json(indent=1), encoding="utf-8")
    return summary


def load_summary(path: Path) -> CorpusSummary:
    """A summary from a results folder (or its ``summary.json``)."""
    file = path / "summary.json" if path.is_dir() else path
    try:
        return CorpusSummary.model_validate(json.loads(file.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise CorpusError(f"cannot read a corpus summary at {file}: {exc}") from exc


def check_rows(summary: CorpusSummary, all_checks: list[str]) -> list[CheckRow]:
    """One row per check (including checks that never fired), most widespread first."""
    rows = []
    for check_id in all_checks:
        hits = [p for p in summary.projects if p.places.get(check_id)]
        by_category = Counter(p.category for p in hits)
        rows.append(
            CheckRow(
                check_id=check_id,
                projects=len(hits),
                places=sum(p.places[check_id] for p in hits),
                by_category={c: by_category[c] for c in Category},
            )
        )
    return sorted(rows, key=lambda r: (-r.projects, -r.places, r.check_id))


def grades_by_category(summary: CorpusSummary) -> dict[Category, Counter[str]]:
    """How many projects of each category got each grade ("-" for not graded)."""
    table: dict[Category, Counter[str]] = {c: Counter() for c in Category}
    for project in summary.projects:
        table[project.category][project.grade or "-"] += 1
    return table


@dataclass(frozen=True)
class Attention:
    """Checks worth a look before any labelling."""

    noisy: list[str] = field(default_factory=list)  # fire almost everywhere
    silent: list[str] = field(default_factory=list)  # never fire
    in_clean: list[str] = field(default_factory=list)  # fire in a clean control


def attention(summary: CorpusSummary, rows: list[CheckRow]) -> Attention:
    """Noisy, silent and clean-control checks, from a summary's rows."""
    total = len(summary.projects)
    return Attention(
        noisy=[r.check_id for r in rows if total and r.projects >= NOISY_SHARE * total],
        silent=[r.check_id for r in rows if r.projects == 0],
        in_clean=[r.check_id for r in rows if r.by_category[Category.CLEAN]],
    )


@dataclass(frozen=True)
class CheckChange:
    """A check whose reach changed between two scans."""

    check_id: str
    projects_before: int
    projects_after: int
    places_before: int
    places_after: int


@dataclass(frozen=True)
class SummaryDiff:
    """What changed between two corpus scans."""

    checks: list[CheckChange]
    grades: list[tuple[str, str, str]]  # (project, before, after)
    only_before: list[str]
    only_after: list[str]


def diff_summaries(before: CorpusSummary, after: CorpusSummary) -> SummaryDiff:
    """Per-check and per-project changes, for the projects scanned both times."""
    old = {p.name: p for p in before.projects}
    new = {p.name: p for p in after.projects}
    common = sorted(old.keys() & new.keys())
    check_ids = sorted({c for n in common for c in (*old[n].places, *new[n].places)})
    changes = []
    for check_id in check_ids:
        counts = [
            (
                sum(bool(side[n].places.get(check_id)) for n in common),
                sum(side[n].places.get(check_id, 0) for n in common),
            )
            for side in (old, new)
        ]
        if counts[0] != counts[1]:
            changes.append(
                CheckChange(check_id, counts[0][0], counts[1][0], *(c[1] for c in counts))
            )
    grades = [
        (n, old[n].grade or "-", new[n].grade or "-")
        for n in common
        if old[n].grade != new[n].grade
    ]
    return SummaryDiff(
        checks=changes,
        grades=grades,
        only_before=sorted(old.keys() - new.keys()),
        only_after=sorted(new.keys() - old.keys()),
    )
