"""Bug mining, step three: judge whether each mined commit really fixes the bug it names.

Commit messages overstate and mislabel ("fix data leakage" on a commit that rewrites a page), so
a case only counts once judged. Judges read the commit's diff, not Shipshape's outcome, so the
judgement cannot lean on it. AI judges go first and a person checks a sample; a person's
verdict always wins and the AI's stays beside it for comparison, as with corpus labels.
"""

from __future__ import annotations

import random
import re
from collections import Counter
from datetime import date
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError

from shipshape.corpus import CorpusError, _git
from shipshape.corpus_label import Labeller
from shipshape.mining import TOPICS, MiningError, mining_dir
from shipshape.mining_scan import MinedCase, Outcome, fetch_fix, has_commits

DIFF_LINES = 220  # changed lines shown to a judge per case
SPOT_CHECK = 10
SEED = 82
# Notebook JSON that says nothing about the code: run counters, outputs, embedded images.
NOTEBOOK_NOISE = re.compile(
    r'"execution_count"|"outputs"|"output_type"|"image/png"|"text/plain"|"metadata"'
    r'|"name": "stdout"|^[+-]\s*"[A-Za-z0-9+/=]{60,}",?$|^[+-]\s*[\]}],?$'
)


class Real(StrEnum):
    """Does the commit really fix the kind of bug its topic names?"""

    YES = "y"
    NO = "n"
    UNSURE = "?"


class Static(StrEnum):
    """Could a static check (no running the code) reasonably have found the bug?"""

    YES = "yes"
    MAYBE = "maybe"
    NO = "no"


class Judgement(BaseModel):
    """The verdict on one mined case."""

    key: str
    real: Real
    static: Static = Static.MAYBE
    bug: str = ""  # one line: what the bug was, in the judge's words
    reason: str = Field(default="", max_length=600)
    judge: Labeller = Labeller.AI
    judged_on: str = ""
    ai_real: Real | None = None
    ai_reason: str = ""


class AIJudgement(BaseModel):
    """One answer from an AI judge, as written to an answers file."""

    key: str
    real: Real
    static: Static = Static.MAYBE
    bug: str = ""
    reason: str = ""


def judgements_path(manifest_path: Path) -> Path:
    """Where judgements are kept, next to the cases."""
    return mining_dir(manifest_path) / "judgements.yaml"


def load_judgements(path: Path) -> dict[str, Judgement]:
    """Judgements by case key; empty if there are none yet."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        found = [Judgement.model_validate(entry) for entry in data.get("judgements", [])]
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise CorpusError(f"cannot read the judgements {path}: {exc}") from exc
    return {j.key: j for j in found}


def save_judgements(path: Path, judgements: dict[str, Judgement]) -> None:
    """Write judgements sorted by key, so diffs stay small."""
    entries = [judgements[k].model_dump(mode="json") for k in sorted(judgements)]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as file:
        yaml.safe_dump({"judgements": entries}, file, sort_keys=False, allow_unicode=True)


def store(
    path: Path, answers: list[AIJudgement], cases: list[MinedCase], judge: Labeller
) -> tuple[int, int]:
    """Store answers for known cases; returns (stored, skipped).

    An AI answer never replaces a person's judgement. A person's answer keeps the AI verdict
    and reason already stored, so the two can be compared.
    """
    known = {c.key for c in cases}
    current = load_judgements(path)
    stored = skipped = 0
    today = date.today().isoformat()
    for answer in answers:
        earlier = current.get(answer.key)
        if answer.key not in known or (
            judge is Labeller.AI and earlier is not None and earlier.judge is Labeller.PERSON
        ):
            skipped += 1
            continue
        judgement = Judgement(**answer.model_dump(), judge=judge, judged_on=today)
        if judge is Labeller.AI:
            judgement.ai_real, judgement.ai_reason = answer.real, answer.reason
        elif earlier is not None:
            judgement.ai_real, judgement.ai_reason = earlier.ai_real, earlier.ai_reason
        current[answer.key] = judgement
        stored += 1
    save_judgements(path, current)
    return stored, skipped


def case_diff(folder: Path, case: MinedCase, limit: int = DIFF_LINES) -> str:
    """The commit's changes to its code files, without notebook noise, cut at ``limit`` lines.

    The commit is fetched first if ``folder`` does not hold it (cases with no rule are never
    scanned, and a later fix from the same repository replaces the folder).
    """
    if not has_commits(folder, case.parent, case.commit):
        try:
            fetch_fix(case.project, case.url, case.commit, folder.parent)
        except MiningError as exc:
            return f"(diff unavailable: {exc})"
    result = _git(
        ["diff", "--unified=3", case.parent, case.commit, "--", *case.files], folder, timeout=300
    )
    if result.returncode != 0:
        return f"(diff unavailable: {result.stderr.strip()[:200]})"
    kept: list[str] = []
    changed = 0
    for line in result.stdout.splitlines():
        if line.startswith(("index ", "new file", "deleted file")):
            continue
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            if NOTEBOOK_NOISE.search(line):
                continue
            changed += 1
            if changed > limit:
                kept.append(f"... ({limit} changed lines shown; the rest left out)")
                break
        kept.append(line)
    return "\n".join(kept)


def judge_sheet(cases: list[MinedCase], cache: Path, messages: dict[str, str]) -> str:
    """A Markdown sheet a judge reads: each case's message and diff, not Shipshape's outcome."""
    parts = []
    for case in cases:
        message = messages.get(case.key, case.subject)[:1200]
        quoted = "\n".join(f"> {line}" for line in message.splitlines())
        parts.append(
            f"## {case.key}\n\nTopics named by the message: {', '.join(case.topics)}\n\n"
            f"{quoted}\n\n"
            f"```diff\n{case_diff(cache / case.project, case)}\n```\n"
        )
    return "\n".join(parts)


def spot_check(
    judgements: dict[str, Judgement], count: int = SPOT_CHECK, seed: int = SEED
) -> list[str]:
    """Keys for a person to check: half from AI "yes" verdicts, half from the rest (seeded)."""
    by_ai = sorted(k for k, j in judgements.items() if j.judge is Labeller.AI)
    yes = [k for k in by_ai if judgements[k].real is Real.YES]
    other = [k for k in by_ai if judgements[k].real is not Real.YES]
    rng = random.Random(f"{seed}:mining")
    half = count // 2
    chosen = rng.sample(yes, min(half, len(yes)))
    chosen += rng.sample(other, min(count - len(chosen), len(other)))
    return sorted(chosen)


class JudgedRow(BaseModel):
    """Per topic, how the fixes judged real came out."""

    topic: str
    judged: int = 0
    real: int = 0
    outcomes: dict[Outcome, int] = Field(default_factory=lambda: dict.fromkeys(Outcome, 0))


def judged_rows(cases: list[MinedCase], judgements: dict[str, Judgement]) -> list[JudgedRow]:
    """Outcomes of the fixes judged real, per primary topic."""
    order = [topic.name for topic in TOPICS]
    rows = {name: JudgedRow(topic=name) for name in order}
    for case in cases:
        judgement = judgements.get(case.key)
        if judgement is None:
            continue
        row = rows[min(case.topics, key=order.index)]
        row.judged += 1
        if judgement.real is Real.YES:
            row.real += 1
            row.outcomes[case.outcome] += 1
    return [row for row in rows.values() if row.judged]


def agreement(judgements: dict[str, Judgement]) -> tuple[int, int]:
    """(agreeing, compared) over cases a person judged after an AI did."""
    pairs = [
        (j.real, j.ai_real)
        for j in judgements.values()
        if j.judge is Labeller.PERSON and j.ai_real is not None
    ]
    return sum(a == b for a, b in pairs), len(pairs)


def static_misses(
    cases: list[MinedCase], judgements: dict[str, Judgement]
) -> Counter[tuple[str, Static]]:
    """Real bugs Shipshape missed or has no rule for, by topic and static detectability."""
    misses: Counter[tuple[str, Static]] = Counter()
    order = [topic.name for topic in TOPICS]
    for case in cases:
        judgement = judgements.get(case.key)
        if judgement is None or judgement.real is not Real.YES:
            continue
        if case.outcome in (Outcome.MISSED, Outcome.NO_RULE):
            misses[(min(case.topics, key=order.index), judgement.static)] += 1
    return misses
