"""Bug mining, step two: scan the code just before and just after each mined fix.

For a candidate whose topic has checks, the relevant places are that topic's findings in the
files the fix changed (or about the whole project). Then:

- flagged before and fewer such places after: **caught**, Shipshape saw the bug the fix removed;
- nothing flagged before: **missed**, the bug was there and Shipshape said nothing;
- flagged before and as many places after: **still flagged**, a person has to look (the flag
  may be about something else, or the fix incomplete);
- the topic has no check yet: **no rule**, a miss by definition, not scanned.

None of this says whether the commit really fixed a bug; that is judged separately, and only
judged cases count. Fetched code is never run (see :mod:`shipshape.corpus`).
"""

from __future__ import annotations

import json
import random
from collections import defaultdict
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from shipshape import __version__
from shipshape.analyzer import analyze
from shipshape.corpus import (
    Category,
    CorpusError,
    CorpusProject,
    FetchStatus,
    _git,
    fetch_project,
)
from shipshape.mining import TOPICS, Candidate, MiningError, MiningRun, deepen, mining_dir
from shipshape.models import Report

SEED = 82
PER_TOPIC = 10
MINED_CACHE = "_mined"  # sub-folder of the corpus cache for repositories found by mining


class Outcome(StrEnum):
    """What the before and after scans say about one fix."""

    CAUGHT = "caught"
    MISSED = "missed"
    STILL_FLAGGED = "still flagged"
    NO_RULE = "no rule"
    FAILED = "failed"


class Place(BaseModel):
    """One flagged place, as much as is needed to compare and show it."""

    check_id: str
    path: str
    line: int | None = None
    cell: int | None = None
    id: str = ""


class MinedCase(BaseModel):
    """One mined fix with its before and after scans."""

    key: str
    project: str
    url: str
    commit: str
    parent: str
    subject: str
    topics: list[str]
    checks: list[str]
    files: list[str]
    source: str
    outcome: Outcome
    before: list[Place] = Field(default_factory=list)
    after: list[Place] = Field(default_factory=list)
    detail: str = ""
    engine_version: str = __version__


def primary_topic(candidate: Candidate) -> str:
    """The first of a candidate's topics in :data:`TOPICS` order, for balanced picking."""
    order = [topic.name for topic in TOPICS]
    return min(candidate.topics, key=order.index)


def select(run: MiningRun, per_topic: int = PER_TOPIC, seed: int = SEED) -> list[Candidate]:
    """Every corpus candidate, plus up to ``per_topic`` GitHub ones per topic, one per project.

    The draw is seeded, so the same run gives the same selection.
    """
    chosen = [c for c in run.candidates if c.source == "corpus"]
    by_topic: dict[str, list[Candidate]] = defaultdict(list)
    for candidate in run.candidates:
        if candidate.source != "corpus":
            by_topic[primary_topic(candidate)].append(candidate)
    rng = random.Random(seed)
    used = {c.project for c in chosen}
    for topic in TOPICS:
        pool = sorted(by_topic[topic.name], key=lambda c: c.key)
        rng.shuffle(pool)
        taken = 0
        for candidate in pool:
            if taken == per_topic:
                break
            if candidate.project in used:
                continue
            chosen.append(candidate)
            used.add(candidate.project)
            taken += 1
    return chosen


def relevant(report: Report, checks: list[str], files: list[str]) -> list[Place]:
    """Places of ``checks`` in the changed ``files`` or about the whole project."""
    wanted = set(files) | {"."}
    return [
        Place(
            check_id=finding.check_id,
            path=location.path,
            line=location.start_line,
            cell=location.cell,
            id=location.id,
        )
        for finding in report.findings
        if finding.check_id in checks
        for location in finding.locations
        if location.path in wanted
    ]


def classify(before: list[Place], after: list[Place]) -> Outcome:
    """Caught, missed or still flagged, from the relevant places before and after a fix."""
    if not before:
        return Outcome.MISSED
    return Outcome.CAUGHT if len(after) < len(before) else Outcome.STILL_FLAGGED


def _checkout(folder: Path, sha: str, remote: str | None) -> None:
    extra = ["-c", "protocol.file.allow=always"] if remote else []
    result = _git([*extra, "checkout", "--quiet", "--detach", sha], folder)
    if result.returncode != 0:
        lines = (result.stderr or result.stdout).strip().splitlines()
        raise MiningError(f"git checkout: {lines[-1] if lines else '?'}")


def _case(candidate: Candidate, outcome: Outcome, **extra: object) -> MinedCase:
    return MinedCase.model_validate(
        {
            **candidate.model_dump(include=set(MinedCase.model_fields)),
            "key": candidate.key,
            "outcome": outcome,
            **extra,
        }
    )


def has_commits(folder: Path, *shas: str) -> bool:
    """Whether ``folder`` is a git checkout that holds all of these commits."""
    if not (folder / ".git").exists():
        return False
    return all(
        _git(["cat-file", "-e", f"{sha}^{{commit}}"], folder).returncode == 0 for sha in shas
    )


def fetch_fix(name: str, url: str, commit: str, cache: Path, remote: str | None = None) -> Path:
    """Check out ``commit`` in ``cache/name`` with its parent fetched too; returns the folder.

    Raises :class:`MiningError` if the repository cannot be fetched.
    """
    project = CorpusProject(
        name=name,
        url=url,
        commit=commit,
        category=Category.STUDENT,  # not used: mined repositories are never summarised
        licence="none",
    )
    fetched = fetch_project(project, cache, remote)
    if fetched.status is FetchStatus.FAILED:
        raise MiningError(fetched.detail)
    folder = cache / name
    deepen(folder, commit, 2, remote)
    return folder


def scan_case(candidate: Candidate, cache: Path, remote: str | None = None) -> MinedCase:
    """Fetch a fix and its parent into ``cache``, scan both, and compare the relevant places.

    Only code and config files are checked out, as for the corpus. ``remote`` overrides the
    repository URL (tests use a local repository).
    """
    if not candidate.checks:
        return _case(candidate, Outcome.NO_RULE)
    try:
        folder = fetch_fix(candidate.project, candidate.url, candidate.commit, cache, remote)
        _checkout(folder, candidate.parent, remote)
        before = relevant(analyze(folder), candidate.checks, candidate.files)
        _checkout(folder, candidate.commit, remote)
        after = relevant(analyze(folder), candidate.checks, candidate.files)
    except (MiningError, OSError) as exc:
        return _case(candidate, Outcome.FAILED, detail=str(exc)[:300])
    return _case(candidate, classify(before, after), before=before, after=after)


class CaseFile(BaseModel):
    """All scanned cases, kept between runs."""

    cases: list[MinedCase] = Field(default_factory=list)


def cases_path(manifest_path: Path) -> Path:
    """Where the scanned cases are kept, next to the candidates."""
    return mining_dir(manifest_path) / "cases.json"


def load_cases(path: Path) -> list[MinedCase]:
    """The cases scanned so far, or none."""
    if not path.exists():
        return []
    try:
        return CaseFile.model_validate(json.loads(path.read_text(encoding="utf-8"))).cases
    except (OSError, ValueError, ValidationError) as exc:
        raise CorpusError(f"{path} is not a mining case file: {exc}") from exc


def save_cases(cases: list[MinedCase], path: Path) -> None:
    """Write the cases (sorted by key, so the file diffs well)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(cases, key=lambda c: c.key)
    path.write_text(CaseFile(cases=ordered).model_dump_json(indent=1), encoding="utf-8")


def outcome_table(cases: list[MinedCase]) -> dict[str, dict[Outcome, int]]:
    """Per topic (each case under its primary topic), how many cases had each outcome."""
    order = [topic.name for topic in TOPICS]
    table: dict[str, dict[Outcome, int]] = {name: dict.fromkeys(Outcome, 0) for name in order}
    for case in cases:
        topic = min(case.topics, key=order.index)
        table[topic][case.outcome] += 1
    return table
