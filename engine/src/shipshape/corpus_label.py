"""Label a fair sample of corpus findings and measure each check's precision.

Labelling every finding would take days, so :func:`build_sample` draws a few places per
check (at most two per project, so one messy repository doesn't dominate). A person marks
each place as a real problem, a false alarm, intended by the author, or unclear; labels are
keyed by project, check and stable location id, so they stay attached to the right place
when the engine changes. :func:`precision_rows` turns them into a per-check table.
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError

from shipshape.corpus import CorpusError
from shipshape.models import Finding, Location, Report
from shipshape.project import read_source

FIRST_SCREEN = 10  # labels per check before deciding whether a check needs more
MAX_PER_PROJECT = 2  # places per project per check in the first screen
SEED = 82  # fixed, so the queue is the same in every sitting
# Checks labelled first: the ones most likely to be wrong in a way that matters.
PRIORITY = ("correctness.grouped-split-leakage",)
CONTEXT_RADIUS = 7  # lines shown above and below the flagged line
# Verdict thresholds on the Wilson 95% interval of precision (real / (real + false alarm)).
KEEP_LOW = 0.7  # 10 of 10 correct reaches about 0.72
TARGET = 0.8  # the precision a check should have
DROP_HIGH = 0.5  # even the optimistic end is a coin flip
INTENDED_SHARE = 0.3  # this many "intended" labels: phrase the finding as a question


class SampleItem(BaseModel):
    """One flagged place to label."""

    project: str
    check_id: str
    location_id: str
    path: str
    start_line: int | None = None
    cell: int | None = None
    title: str
    message: str
    evidence: str = ""

    @property
    def key(self) -> str:
        """Project, check and location id: what a label is attached to."""
        return label_key(self.project, self.check_id, self.location_id)


class Sample(BaseModel):
    """The labelling queue, drawn from one corpus scan."""

    scan: str  # label of the scan the places come from
    items: list[SampleItem] = Field(default_factory=list)
    available: dict[str, int] = Field(default_factory=dict)  # check id -> places in the scan


class Verdict(StrEnum):
    """What a person decided about one place."""

    REAL = "y"  # a real problem
    FALSE_ALARM = "n"
    INTENDED = "i"  # the author did it on purpose
    UNSURE = "?"  # can't tell from what Shipshape shows


class Labeller(StrEnum):
    """Who gave the current verdict."""

    PERSON = "person"
    AI = "ai"


class Label(BaseModel):
    """The verdict on one place, by a person or an AI labeller.

    An AI's verdict and reason stay in ``ai_verdict`` and ``ai_reason`` when a person later
    labels the same place, so the two can be compared (see :func:`agreement`).
    """

    project: str
    check_id: str
    location_id: str
    verdict: Verdict
    note: str = ""
    engine_version: str = ""
    labelled_on: str = ""  # ISO date
    labeller: Labeller = Labeller.PERSON
    ai_verdict: Verdict | None = None
    ai_reason: str = ""

    @property
    def key(self) -> str:
        """Project, check and location id."""
        return label_key(self.project, self.check_id, self.location_id)


def label_key(project: str, check_id: str, location_id: str) -> str:
    """The key a label is stored under."""
    return f"{project}::{check_id}::{location_id}"


def _place_id(location: Location) -> str:
    """The location's stable id, or a stand-in for old reports and project-wide findings."""
    return location.id or f"{location.path}:{location.start_line or 0}"


def _candidates(reports: dict[str, Report]) -> dict[str, dict[str, list[SampleItem]]]:
    """check id -> project -> every flagged place, in report order."""
    found: dict[str, dict[str, list[SampleItem]]] = defaultdict(lambda: defaultdict(list))
    seen: set[str] = set()
    for project, report in sorted(reports.items()):
        for finding in report.findings:
            for location in finding.locations:
                item = _item(project, finding, location)
                if item.key not in seen:  # one place can be listed by two findings
                    seen.add(item.key)
                    found[finding.check_id][project].append(item)
    return found


def _item(project: str, finding: Finding, location: Location) -> SampleItem:
    return SampleItem(
        project=project,
        check_id=finding.check_id,
        location_id=_place_id(location),
        path=location.path,
        start_line=location.start_line,
        cell=location.cell,
        title=finding.title,
        message=finding.message,
        evidence=finding.evidence,
    )


def _draw(
    check_id: str,
    by_project: dict[str, list[SampleItem]],
    count: int,
    per_project: int | None,
    taken: set[str],
) -> list[SampleItem]:
    """Up to ``count`` places not yet ``taken``, spread over projects round by round.

    The first round takes one place from each project (in a shuffled order), the second a
    second place, and so on, so the sample covers as many projects as possible.
    """
    rng = random.Random(f"{SEED}:{check_id}")  # a str seed is stable across Python runs
    pools = {}
    for project, items in by_project.items():
        pool = [i for i in items if i.key not in taken]
        rng.shuffle(pool)
        pools[project] = pool[:per_project] if per_project else pool
    order = sorted(pools)
    rng.shuffle(order)
    drawn: list[SampleItem] = []
    depth = 0
    while len(drawn) < count and any(len(pools[p]) > depth for p in order):
        for project in order:
            if len(drawn) < count and len(pools[project]) > depth:
                drawn.append(pools[project][depth])
        depth += 1
    return drawn


def _check_order(check_id: str) -> tuple[int, str]:
    return (PRIORITY.index(check_id) if check_id in PRIORITY else len(PRIORITY), check_id)


def build_sample(scan: str, reports: dict[str, Report]) -> Sample:
    """The first screen: up to :data:`FIRST_SCREEN` places per check, priority checks first."""
    candidates = _candidates(reports)
    sample = Sample(
        scan=scan,
        available={c: sum(map(len, p.values())) for c, p in sorted(candidates.items())},
    )
    for check_id in sorted(candidates, key=_check_order):
        sample.items += _draw(check_id, candidates[check_id], FIRST_SCREEN, MAX_PER_PROJECT, set())
    return sample


def extend_sample(sample: Sample, reports: dict[str, Report], check_id: str, count: int) -> int:
    """Add up to ``count`` more places of one check (no per-project cap); returns how many."""
    candidates = _candidates(reports)
    if check_id not in candidates:
        raise CorpusError(f"{check_id} has no findings in scan {sample.scan}")
    taken = {item.key for item in sample.items}
    more = _draw(check_id, candidates[check_id], count, None, taken)
    sample.items += more
    return len(more)


def load_reports(folder: Path) -> dict[str, Report]:
    """Every project report in a scan's results folder, by project name."""
    reports = {}
    for file in sorted(folder.glob("*.json")):
        if file.name == "summary.json":
            continue
        try:
            reports[file.stem] = Report.model_validate_json(file.read_text(encoding="utf-8"))
        except (OSError, ValidationError) as exc:
            raise CorpusError(f"cannot read the report {file}: {exc}") from exc
    if not reports:
        raise CorpusError(f"no project reports in {folder}; run `shipshape corpus scan` first")
    return reports


def sample_path(manifest_path: Path) -> Path:
    """Where the labelling queue is kept, next to the manifest."""
    return manifest_path.parent / "sample.json"


def labels_path(manifest_path: Path) -> Path:
    """Where the labels are kept, next to the manifest."""
    return manifest_path.parent / "labels.yaml"


def load_sample(path: Path) -> Sample | None:
    """The saved queue, or ``None`` if there is none yet."""
    if not path.exists():
        return None
    try:
        return Sample.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError) as exc:
        raise CorpusError(f"cannot read the sample {path}: {exc}") from exc


def save_sample(sample: Sample, path: Path) -> None:
    """Write the queue as JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sample.model_dump_json(indent=1), encoding="utf-8")


def load_labels(path: Path) -> dict[str, Label]:
    """Labels by key; an empty dict if there are none yet."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        labels = [Label.model_validate(entry) for entry in data.get("labels", [])]
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise CorpusError(f"cannot read the labels {path}: {exc}") from exc
    return {label.key: label for label in labels}


def save_label(path: Path, label: Label) -> None:
    """Add or replace one label (by key) and write the file sorted, so diffs stay small.

    A person's label keeps the AI verdict and reason already stored for that place.
    """
    labels = load_labels(path)
    if not label.labelled_on:
        label = label.model_copy(update={"labelled_on": date.today().isoformat()})
    earlier = labels.get(label.key)
    if earlier is not None and label.labeller is Labeller.PERSON and label.ai_verdict is None:
        label = label.model_copy(
            update={"ai_verdict": earlier.ai_verdict, "ai_reason": earlier.ai_reason}
        )
    labels[label.key] = label
    _write_labels(path, labels)


def _write_labels(path: Path, labels: dict[str, Label]) -> None:
    entries = [labels[k].model_dump(mode="json") for k in sorted(labels)]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as file:
        yaml.safe_dump({"labels": entries}, file, sort_keys=False, allow_unicode=True)


@dataclass(frozen=True)
class CodeContext:
    """The lines around a flagged place, numbered as Shipshape numbers them."""

    path: str
    lines: list[tuple[int, str]]
    highlight: int | None  # line number to mark, in the same numbering
    cell: int | None = None


def code_context(project_root: Path, item: SampleItem, radius: int = CONTEXT_RADIUS) -> CodeContext:
    """About ``2 * radius + 1`` lines around ``item``, read from the fetched code.

    Notebook places are shown within their own cell and numbered within it. Project-wide
    findings (path ``"."``) and missing files give no lines.
    """
    root = project_root.resolve()
    empty = CodeContext(item.path, [], item.start_line, item.cell)
    if item.path == ".":
        return empty
    file = (root / item.path).resolve()
    if not file.is_relative_to(root) or not file.is_file():
        return empty
    if file.suffix in {".py", ".ipynb"}:
        loaded = read_source(file)
        if loaded is None:
            return empty
        text, starts = loaded
    else:
        try:
            text, starts = file.read_text(encoding="utf-8", errors="replace"), ()
        except OSError:
            return empty
    lines = text.splitlines()
    first, last = 0, len(lines)  # the slice of ``lines`` this place belongs to
    if item.cell is not None and starts:
        if item.cell > len(starts):
            return empty
        first = starts[item.cell - 1] - 1
        last = starts[item.cell] - 1 if item.cell < len(starts) else len(lines)
    centre = (item.start_line or 1) - 1
    low = max(centre - radius, 0)
    high = min(centre + radius + 1, last - first)
    numbered = [(n + 1, lines[first + n]) for n in range(low, high)]
    return CodeContext(item.path, numbered, item.start_line, item.cell)


@dataclass(frozen=True)
class PrecisionRow:
    """How one check did in labelling."""

    check_id: str
    available: int  # places in the scan
    sampled: int
    real: int
    false_alarm: int
    intended: int
    unsure: int
    precision: float | None  # real / (real + false alarm)
    low: float | None  # Wilson 95% interval
    high: float | None
    verdict: str

    @property
    def labelled(self) -> int:
        """Labels of any kind."""
        return self.real + self.false_alarm + self.intended + self.unsure


def wilson(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """The Wilson score interval for a proportion; honest with small counts."""
    if total == 0:
        return (0.0, 1.0)
    p = successes / total
    centre = (p + z * z / (2 * total)) / (1 + z * z / total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    spread /= 1 + z * z / total
    return (max(centre - spread, 0.0), min(centre + spread, 1.0))


def _verdict(decided: int, needed: int, low: float, high: float, intended_share: float) -> str:
    if decided < needed:
        return "more labels"
    if high < DROP_HIGH:
        verdict = "drop"
    elif high < TARGET:
        verdict = "fix"
    elif low >= KEEP_LOW:
        verdict = "keep"
    else:
        verdict = "look at"  # the interval straddles the target: label 30 to 50
    if intended_share >= INTENDED_SHARE:
        verdict += ", ask"
    return verdict


def precision_rows(sample: Sample, labels: dict[str, Label]) -> list[PrecisionRow]:
    """One row per check in the sample, in labelling order.

    A check needs :data:`FIRST_SCREEN` decided labels (real or false alarm), or every sampled
    place if fewer were drawn, before it gets a verdict. "ask" means many places were
    intended: the finding should read as a question, not an accusation.
    """
    sampled: dict[str, int] = defaultdict(int)
    for item in sample.items:
        sampled[item.check_id] += 1
    counts: dict[str, dict[Verdict, int]] = defaultdict(lambda: dict.fromkeys(Verdict, 0))
    for label in labels.values():
        counts[label.check_id][label.verdict] += 1
    rows = []
    for check_id in sorted(set(sampled) | set(counts), key=_check_order):
        c = counts[check_id]
        real, false_alarm = c[Verdict.REAL], c[Verdict.FALSE_ALARM]
        decided = real + false_alarm
        total = sum(c.values())
        available = sample.available.get(check_id, 0)
        low, high = wilson(real, decided)
        rows.append(
            PrecisionRow(
                check_id=check_id,
                available=available,
                sampled=sampled[check_id],
                real=real,
                false_alarm=false_alarm,
                intended=c[Verdict.INTENDED],
                unsure=c[Verdict.UNSURE],
                precision=real / decided if decided else None,
                low=low if decided else None,
                high=high if decided else None,
                verdict=_verdict(
                    decided,
                    min(FIRST_SCREEN, sampled[check_id] or available) or FIRST_SCREEN,
                    low,
                    high,
                    c[Verdict.INTENDED] / total if total else 0.0,
                ),
            )
        )
    return rows


def next_unlabelled(sample: Sample, labels: dict[str, Label]) -> SampleItem | None:
    """The first place in the queue without a label."""
    return next((item for item in sample.items if item.key not in labels), None)


class AIVerdict(BaseModel):
    """One AI labeller's answer for the place at ``index`` in the sample."""

    index: int = Field(ge=0)
    location_id: str  # repeated, so an answer for the wrong place is caught
    verdict: Verdict
    reason: str = ""


def import_ai_labels(
    path: Path, sample: Sample, answers: list[AIVerdict], engine_version: str
) -> tuple[int, int]:
    """Store AI verdicts as labels; returns (stored, skipped).

    A place a person has already labelled keeps that label (the AI verdict is added beside
    it). Answers whose index or location id don't match the sample are skipped.
    """
    labels = load_labels(path)
    stored = skipped = 0
    today = date.today().isoformat()
    for answer in answers:
        if answer.index >= len(sample.items):
            skipped += 1
            continue
        item = sample.items[answer.index]
        if item.location_id != answer.location_id:
            skipped += 1
            continue
        reason = answer.reason.strip()
        earlier = labels.get(item.key)
        if earlier is not None and earlier.labeller is Labeller.PERSON:
            labels[item.key] = earlier.model_copy(
                update={"ai_verdict": answer.verdict, "ai_reason": reason}
            )
        else:
            labels[item.key] = Label(
                project=item.project,
                check_id=item.check_id,
                location_id=item.location_id,
                verdict=answer.verdict,
                engine_version=engine_version,
                labelled_on=today,
                labeller=Labeller.AI,
                ai_verdict=answer.verdict,
                ai_reason=reason,
            )
        stored += 1
    _write_labels(path, labels)
    return stored, skipped


# What a person checks after AI labelling: random AI "real problem" verdicts, and random
# other verdicts (false alarm, intended, can't tell), which decide what changes in a check.
SPOT_CHECK = 20
SPOT_OTHER = 30


def review_queue(sample: Sample, labels: dict[str, Label]) -> list[int]:
    """Sample indexes a person should look at after AI labelling, in sample order.

    A fixed random :data:`SPOT_CHECK` of the AI's "real problem" verdicts and
    :data:`SPOT_OTHER` of its other verdicts, to measure how often a person agrees with the
    AI on both kinds. The draw is the same every time.
    """
    rng = random.Random(f"{SEED}:review")
    real: list[int] = []
    other: list[int] = []
    for index, item in enumerate(sample.items):
        label = labels.get(item.key)
        if label is None or label.ai_verdict is None:
            continue
        (real if label.ai_verdict is Verdict.REAL else other).append(index)
    spot = rng.sample(real, min(SPOT_CHECK, len(real)))
    doubts = rng.sample(other, min(SPOT_OTHER, len(other)))
    return sorted(doubts + spot)


@dataclass(frozen=True)
class Agreement:
    """How often a person agreed with the AI on the places both labelled."""

    compared: int
    agreed: int

    @property
    def share(self) -> float | None:
        """Agreed out of compared."""
        return self.agreed / self.compared if self.compared else None


def agreement(labels: dict[str, Label]) -> Agreement:
    """Person versus AI, over places that have both a person's label and an AI verdict."""
    both = [
        label
        for label in labels.values()
        if label.labeller is Labeller.PERSON and label.ai_verdict is not None
    ]
    return Agreement(len(both), sum(label.verdict is label.ai_verdict for label in both))
