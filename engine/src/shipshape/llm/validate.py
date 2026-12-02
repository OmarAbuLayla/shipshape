"""Check a proposed fix before anyone sees it. Nothing here writes to the user's project.

Gates, in order:
1. Every edit targets a Python file that was shown, and its search text appears exactly once.
2. Every changed file still parses.
3. The edits are not cosmetic: not only comments, only renames, or code that never runs
   (see ``gaming.py``).
4. The original finding is gone from the places that were targeted (the check is re-run).
5. No other check reports more problems in the changed files than before.

Passing proves the fix is valid Python that removes the problem without adding detectable
new ones. It does not prove the program behaves the same: Shipshape never runs code.
"""

from __future__ import annotations

import ast
import tempfile
import warnings
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from shipshape.checks import Check, default_checks
from shipshape.checks.ruff import RuffCheck, without_array_comparisons
from shipshape.fingerprints import assign_ids
from shipshape.llm.context import FindingContext
from shipshape.llm.gaming import contract_reason, cosmetic_reason
from shipshape.models import Edit, Finding, Location
from shipshape.project import Project

# Project-wide checks that count modules above a size threshold: a fix that adds a few lines
# can push a file over it without adding a problem, so they never block a fix.
NOT_A_NEW_PROBLEM = frozenset({"testing.untested-modules", "testing.no-tests"})


class FixRejectedError(ValueError):
    """A gate failed; the message says which one and why, in words the model can act on."""


@dataclass(frozen=True)
class ValidatedFix:
    """Edits that passed every gate, with the real (unredacted) file contents after applying."""

    edits: list[Edit]
    new_texts: dict[str, str]


def apply_edits(project: Project, context: FindingContext, edits: list[Edit]) -> dict[str, str]:
    """Gate 1: apply search/replace edits in memory and return the changed file texts."""
    texts: dict[str, str] = {}
    by_path = {s.path: s for s in project.python_files}
    for number, edit in enumerate(edits, start=1):
        if edit.path not in context.files or edit.path not in by_path:
            raise FixRejectedError(
                f"edit {number} targets {edit.path!r}, which was not shown to you"
            )
        if context.redactions.contains_placeholder(edit.replace):
            raise FixRejectedError(
                f"edit {number} puts a <REDACTED_n> placeholder into the new code"
            )
        search = context.redactions.restore(edit.search)
        replacement = edit.replace
        current = texts.get(edit.path, by_path[edit.path].text)
        if not search.strip():
            raise FixRejectedError(f"edit {number} has an empty search text")
        count = current.count(search)
        if count == 0:
            raise FixRejectedError(
                f"edit {number}: the search text does not appear in {edit.path}. Copy it exactly "
                f"from the file as it is now (spaces and line breaks count), or read the file "
                f"again if an earlier edit changed it"
            )
        if count > 1:
            lines = ", ".join(str(n) for n in _occurrence_lines(current, search)[:8])
            raise FixRejectedError(
                f"edit {number}: the search text appears {count} times in {edit.path} (lines "
                f"{lines}). Include more surrounding lines so it matches only once"
            )
        texts[edit.path] = current.replace(search, replacement, 1)
    return texts


def _occurrence_lines(text: str, search: str) -> list[int]:
    """1-based line numbers where each occurrence of ``search`` starts."""
    lines: list[int] = []
    start = text.find(search)
    while start != -1:
        lines.append(text.count("\n", 0, start) + 1)
        start = text.find(search, start + 1)
    return lines


def _parses(text: str) -> str | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ast.parse(text)
    except SyntaxError as exc:
        return f"line {exc.lineno}: {exc.msg}"
    return None


def _counts(
    project: Project,
    paths: set[str],
    checks: list[Check],
    found: list[Finding] | None = None,
) -> Counter[str]:
    """Locations per check id inside ``paths``. Ruff only looks at those files.

    If ``found`` is given, every finding seen is appended to it (with the stable ids of its
    locations), so a caller can tell which places are still reported.
    """
    counts: Counter[str] = Counter()
    for check in checks:
        for finding in check.run(project):
            counts[finding.check_id] += sum(loc.path in paths for loc in finding.locations)
            if found is not None:
                found.append(finding)
    with tempfile.TemporaryDirectory(prefix="shipshape-fix-") as tmp:
        root = Path(tmp)
        by_path = {s.path: s.text for s in project.sources}
        for path in paths:
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(by_path[path], encoding="utf-8")
        isolated = RuffCheck().run(Project(root=root, sources=(), files=()))
        # Same rules as a full scan: `== None` on a DataFrame counts as the correctness finding.
        for finding in without_array_comparisons(isolated, project):
            counts[finding.check_id] += sum(loc.path in paths for loc in finding.locations)
            if found is not None:
                found.append(finding)
    if found is not None:
        assign_ids(project, found)
    return counts


def _counts_from(findings: Sequence[Finding], paths: set[str]) -> Counter[str]:
    """Locations per check id inside ``paths``, from findings that were already computed."""
    counts: Counter[str] = Counter()
    for found in findings:
        counts[found.check_id] += sum(loc.path in paths for loc in found.locations)
    return counts


def _where(location: Location) -> str:
    line = f":{location.start_line}" if location.start_line is not None else ""
    cell = f" [code cell {location.cell}]" if location.cell is not None else ""
    return f"{location.path}{cell}{line}"


def _targets(finding: Finding, location_ids: Sequence[str], touched: set[str]) -> dict[str, str]:
    """The named places of ``finding`` as {id: "path:line"}; every one must be in an edited file.

    Unknown ids are the caller's job to catch (they need the whole report to explain); here an
    id that is not one of this finding's places, or lies in a file the edits leave alone, is a
    rejected fix.
    """
    places = {loc.id: loc for loc in finding.locations if loc.id}
    targets: dict[str, str] = {}
    for location_id in dict.fromkeys(location_ids):
        location = places.get(location_id)
        if location is None:
            raise FixRejectedError(f"#{location_id} is not one of the places of {finding.check_id}")
        if location.path not in touched:
            raise FixRejectedError(
                f"#{location_id} is in {_where(location)}, but the edits do not change "
                f"{location.path}"
            )
        targets[location_id] = _where(location)
    return targets


def validate_fix(
    project: Project,
    context: FindingContext,
    finding: Finding,
    edits: list[Edit],
    before_findings: Sequence[Finding] | None = None,
    location_ids: Sequence[str] = (),
) -> ValidatedFix:
    """Run all gates; raise :class:`FixRejectedError` with a reason on the first failure.

    ``before_findings`` are the raw findings (before suppression) of ``project`` as it is now,
    if the caller already has them; then the checks only run once, on the edited copy.

    ``location_ids`` names the places the fix is meant for (stable ids from the report). Then
    exactly those places must be gone afterwards, on top of the count gate; without them, the
    count gate uses every shown place in the edited files.
    """
    if not edits:
        raise FixRejectedError("no edits were proposed")
    new_texts = apply_edits(project, context, edits)
    for path, text in new_texts.items():
        problem = _parses(text)
        if problem:
            raise FixRejectedError(f"{path} no longer parses after the edits ({problem})")
    old_texts = {s.path: s.text for s in project.python_files if s.path in new_texts}
    cosmetic = cosmetic_reason(finding.check_id, old_texts, new_texts) or contract_reason(
        finding.check_id, old_texts, new_texts
    )
    if cosmetic:
        raise FixRejectedError(cosmetic)

    touched = set(new_texts)
    checks = [c for c in default_checks() if not isinstance(c, RuffCheck)]
    before = (
        _counts_from(before_findings, touched)
        if before_findings is not None
        else _counts(project, touched, checks)
    )
    after_findings: list[Finding] = []
    after = _counts(project.with_texts(new_texts), touched, checks, after_findings)

    if location_ids:
        targets = _targets(finding, location_ids, touched)
        targeted = len(targets)
    else:
        targets = {}
        targeted = sum(path in touched for path, _ in context.sent_locations) or 1
    remaining = [
        f"{targets[loc.id]} #{loc.id}"
        for found in after_findings
        if found.check_id == finding.check_id
        for loc in found.locations
        if loc.id in targets
    ]
    if remaining:
        raise FixRejectedError(
            f"the problem is still reported at the places you named: {', '.join(remaining)}"
        )
    if before[finding.check_id] == 0:
        shown = ", ".join(_where(loc) for loc in finding.locations[:3])
        raise FixRejectedError(
            f"{finding.check_id} has no findings in the files you edited "
            f"({', '.join(sorted(touched))}). It is reported at {shown}: edit that file"
        )
    # Also by count: an edit that only rewrites a named line keeps the problem under a new id.
    if before[finding.check_id] - after[finding.check_id] < targeted:
        raise FixRejectedError(
            f"the problem is still reported in the edited code ({finding.check_id}: "
            f"{before[finding.check_id]} before, {after[finding.check_id]} after). Fix every "
            f"place in the files you edit, or name the places you fixed with location_ids"
        )
    new_problems = [
        f"{check_id} ({before[check_id]} -> {count})"
        for check_id, count in sorted(after.items())
        if check_id != finding.check_id
        and check_id not in NOT_A_NEW_PROBLEM
        and count > before[check_id]
    ]
    if new_problems:
        raise FixRejectedError(f"the edits introduce new problems: {', '.join(new_problems)}")
    return ValidatedFix(edits, new_texts)
