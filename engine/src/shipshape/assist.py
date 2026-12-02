"""Shipshape as a set of tools for a coding assistant (used by the MCP server).

In this mode the assistant is the LLM: it explains findings and writes fixes itself. Shipshape
provides what an LLM cannot do reliably on its own: deterministic findings and a grade, the
lessons, and the same fix gates the built-in explanations go through. Nothing here writes to
the scanned project; the assistant applies a fix only after :func:`verify_edits` passed it.
"""

from __future__ import annotations

import tempfile
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path

from pydantic import BaseModel, Field

from shipshape.analyzer import analyze_project
from shipshape.checks import default_checks
from shipshape.checks.base import plural
from shipshape.checks.ruff import RULES
from shipshape.export import (
    GOOD_HEADING,
    LIMITS_HEADING,
    LIMITS_NOTE,
    describe_exclusions,
    describe_limits,
    describe_strengths,
    format_location,
)
from shipshape.lessons import all_lessons, find_lesson
from shipshape.llm.context import FindingContext, Redactions
from shipshape.llm.validate import FixRejectedError, ValidatedFix, validate_fix
from shipshape.models import Dimension, Edit, Finding, Location, Report, Severity
from shipshape.project import Project
from shipshape.scoring import GRADES, NOT_GRADED, PENALTY, not_graded_reason, version_text
from shipshape.viewer import render_map_html

DEFAULT_MAX_FINDINGS = 50
MAX_LOCATIONS_SHOWN = 12


class AssistError(ValueError):
    """A request the tools cannot serve; the message tells the assistant what to do instead."""


class ProposedEdit(BaseModel):
    """One edit from the assistant: replace a unique search text, or whole lines by number.

    Line numbers let an edit replace a line without quoting it, so a secret never has to be
    repeated. They refer to the file as it is on disk now, counted from 1.
    """

    path: str = Field(description="Path of a .py file, relative to the project folder.")
    replace: str = Field(description="The new text.")
    search: str = Field(default="", description="Exact text to replace; unique in the file.")
    line: int | None = Field(default=None, ge=1, description="First line to replace instead.")
    end_line: int | None = Field(default=None, ge=1, description="Last line (default: line).")


def load_project(path: str) -> Project:
    """Load the project folder at ``path`` or explain why it cannot be scanned."""
    root = Path(path).expanduser()
    if not root.is_dir():
        raise AssistError(f"{path} is not a folder. Pass the project's root folder.")
    return Project.load(root)


def located(location: Location) -> str:
    """``path:line #id``: where a place is, plus its stable id for verify_fix."""
    text = format_location(location)
    return f"{text} #{location.id}" if location.id else text


def _finding_lines(number: int, finding: Finding) -> list[str]:
    lesson = find_lesson(finding.check_id)
    shown = finding.locations[:MAX_LOCATIONS_SHOWN]
    where = ", ".join(located(loc) for loc in shown)
    if len(finding.locations) > len(shown):
        where += f" and {len(finding.locations) - len(shown)} more"
    lines = [
        f"{number}. [{finding.severity.value}] {finding.title} ({finding.check_id})",
        f"   Where: {where}",
        f"   {finding.message}",
    ]
    if finding.evidence:
        lines.append(f"   Evidence: {finding.evidence}")
    lines.append(f"   Concept: {finding.concept}" + (f" (lesson: {lesson.slug})" if lesson else ""))
    return lines


def _score_lines(report: Report) -> list[str]:
    """Each dimension's score with the findings that lowered it, and how the grade is made."""
    lines = ["Scores (0-100), each starting at 100:"]
    for dimension in Dimension:
        counts = Counter(f.severity for f in report.findings if f.dimension is dimension)
        parts = [
            f"{counts[severity]} {severity.value} -{counts[severity] * PENALTY[severity]}"
            for severity in Severity
            if counts[severity]
        ]
        lost = sum(counts[severity] * PENALTY[severity] for severity in Severity)
        floor = ", capped at 0" if lost > 100 else ""
        reason = f" ({', '.join(parts)}{floor})" if parts else " (no findings)"
        lines.append(f"- {dimension.value} {report.scores.get(dimension, 100)}{reason}")
    penalties = ", ".join(f"{s.value} -{points}" for s, points in PENALTY.items())
    grades = ", ".join(f"{letter} from {limit}" for limit, letter in GRADES)
    lines.append(
        f"How the grade works: every finding costs its dimension a fixed amount ({penalties}), "
        f"however many places it covers; the grade comes from the average of the six scores "
        f"({grades}, E below). A dimension with no findings scores 100 even if it is thin "
        "(one small test is enough for testing), so read scores together with the findings."
    )
    return lines


def _inside(path: str, wanted: str) -> bool:
    wanted = wanted.replace("\\", "/").strip("/")
    return wanted in ("", ".") or path == wanted or path.startswith(wanted + "/")


def filter_findings(
    findings: Sequence[Finding], check_ids: Sequence[str] = (), paths: Sequence[str] = ()
) -> list[Finding]:
    """Findings of ``check_ids`` (all if empty), keeping only places under ``paths`` (all if
    empty). A finding with no place left is dropped."""
    shown: list[Finding] = []
    for finding in findings:
        if check_ids and finding.check_id not in check_ids:
            continue
        if paths:
            kept = [loc for loc in finding.locations if any(_inside(loc.path, p) for p in paths)]
            if not kept:
                continue
            finding = finding.model_copy(update={"locations": kept})
        shown.append(finding)
    return shown


def _check_known(check_ids: Sequence[str]) -> None:
    known = {check.id for check in default_checks()} | {rule.check_id for rule in RULES.values()}
    unknown = [c for c in check_ids if c not in known]
    if unknown:
        raise AssistError(
            f"Unknown check id(s): {', '.join(unknown)}. Use the ids shown in brackets after "
            f"each finding's title in a full scan, such as repro.missing-seed."
        )


def _headline(report: Report) -> str:
    if report.grade:
        return (
            f"grade {report.grade} (rough guide; "
            f"{version_text(report.engine_version, report.scoring_version)})."
        )
    return f"{NOT_GRADED}: {not_graded_reason(len(report.skipped))}."


def _compact_lines(findings: Sequence[Finding]) -> list[str]:
    """One line per place: ``path:line #id check-id [severity]``."""
    return [
        f"{located(loc)} {finding.check_id} [{finding.severity.value}]"
        for finding in findings
        for loc in finding.locations
    ]


def report_text(
    report: Report,
    max_findings: int = DEFAULT_MAX_FINDINGS,
    check_ids: Sequence[str] = (),
    paths: Sequence[str] = (),
    compact: bool = False,
) -> str:
    """A plain-text report for an assistant to read and explain.

    ``check_ids`` and ``paths`` only change which findings are shown; the grade and scores
    are always for the whole project. ``compact`` lists one line per place instead.
    """
    s = report.stats
    findings = filter_findings(report.findings, check_ids, paths)
    lines = [
        f"Shipshape report for {report.project_name}: {_headline(report)}",
        f"{s.python_files} Python files, {s.notebooks} notebooks, {s.lines_of_code} lines of "
        f"code, {len(report.findings)} findings.",
    ]
    if check_ids or paths:
        only = [f"checks {', '.join(check_ids)}"] if check_ids else []
        only += [f"paths {', '.join(paths)}"] if paths else []
        lines.append(
            f"FILTERED: showing {plural(len(findings), 'finding')} for {' and '.join(only)}. "
            f"The grade and scores are for the whole project."
        )
    if compact:
        places = _compact_lines(findings)
        lines += ["", *places] if places else ["", "No findings match."]
        lines.append("Nothing in the project was executed.")
        return "\n".join(lines)
    lines += _score_lines(report)
    excluded = describe_exclusions(report.exclusions)
    if excluded:
        lines.append("Left out on the project's own request: " + " ".join(excluded))
    limits = describe_limits(report)
    if limits:
        lines.append(f"{LIMITS_HEADING.upper()} ({LIMITS_NOTE}): " + " ".join(limits))
    good = describe_strengths(report, limit=None)
    if good:
        lines.append(f"{GOOD_HEADING} (tell the user): " + " ".join(good))
    lines.append("")
    for number, finding in enumerate(findings[:max_findings], start=1):
        lines += _finding_lines(number, finding)
    hidden = len(findings) - max_findings
    if hidden > 0:
        lines.append(f"... {hidden} more findings not shown (raise max_findings to see them).")
    if not report.findings:
        lines.append("No findings. This project is in good shape.")
    elif not findings:
        lines.append("No findings match the filter.")
    lines += [f"Note: {error}" for error in report.check_errors]
    lines += [
        "",
        "Notebook locations read 'path [code cell N]:line': N counts code cells only, from 1 "
        "(Markdown cells are skipped), and the line is within that cell. verify_fix only "
        "handles .py files.",
        "The '#id' after a place is its stable id: it stays the same when other code moves. "
        "Pass ids to verify_fix as location_ids to fix exactly those places.",
        "Nothing in the project was executed.",
    ]
    return "\n".join(lines)


def scan(
    path: str,
    max_findings: int = DEFAULT_MAX_FINDINGS,
    check_ids: Sequence[str] = (),
    paths: Sequence[str] = (),
    compact: bool = False,
) -> str:
    """Scan the project at ``path`` and return the report as text (see :func:`report_text`)."""
    _check_known(check_ids)
    report = analyze_project(load_project(path))
    return report_text(report, max_findings, check_ids, paths, compact)


def _context(
    project: Project, findings: Iterable[Finding], redactions: Redactions | None = None
) -> FindingContext:
    """Fix gates for an assistant that can see every file: any ``.py`` file may be edited.

    ``redactions`` maps the placeholders the assistant saw back to the real secrets.
    """
    python = {s.path for s in project.python_files}
    located = tuple(
        (loc.path, loc.start_line)
        for finding in findings
        for loc in finding.locations
        if loc.path in python and loc.start_line is not None and loc.cell is None
    )
    return FindingContext("", tuple(sorted(python)), located, redactions or Redactions())


def _as_edit(project: Project, number: int, proposed: ProposedEdit) -> Edit:
    """Turn a proposed edit into a search/replace edit, reading line-based ones from disk."""
    path = proposed.path.replace("\\", "/")
    if proposed.line is None:
        if proposed.end_line is not None:
            raise AssistError(f"Edit {number} has end_line but no line.")
        return Edit(path=path, search=proposed.search, replace=proposed.replace)
    if proposed.search:
        raise AssistError(f"Edit {number}: give either search or line numbers, not both.")
    source = next((s for s in project.python_files if s.path == path), None)
    if source is None:
        raise AssistError(f"Edit {number}: {path} is not a Python file of this project.")
    lines = source.text.splitlines(keepends=True)
    end = proposed.end_line or proposed.line
    if end < proposed.line or end > len(lines):
        raise AssistError(f"Edit {number}: lines {proposed.line}-{end} are outside {path}.")
    search = "".join(lines[proposed.line - 1 : end])
    replace = proposed.replace
    if search.endswith("\n") and replace and not replace.endswith("\n"):
        replace += "\n"  # whole lines were replaced; keep the line break the assistant left out
    return Edit(path=path, search=search, replace=replace)


def _elsewhere(findings: list[Finding], touched: set[str]) -> str:
    """Where the problem is still reported outside the edited files, for the PASSED message."""
    places = [
        located(loc) for finding in findings for loc in finding.locations if loc.path not in touched
    ]
    if not places:
        return ""
    shown = ", ".join(places[:8]) + (f" and {len(places) - 8} more" if len(places) > 8 else "")
    return f" It is still reported elsewhere, untouched by these edits: {shown}."


def check_edits(
    project: Project,
    report: Report,
    check_id: str,
    edits: list[ProposedEdit],
    redactions: Redactions | None = None,
    raw_findings: list[Finding] | None = None,
    location_ids: Sequence[str] = (),
) -> tuple[ValidatedFix, str]:
    """Run the fix gates on ``edits`` for ``check_id`` in ``report``; nothing is written.

    ``location_ids`` optionally names the places the fix is for (ids as shown after ``#`` in
    the report); then exactly those must be gone. Returns the validated fix and a note on
    places still reported in untouched files. Raises :class:`AssistError` for unusable
    requests and :class:`FixRejectedError` when a gate fails.
    """
    matching = [f for f in report.findings if f.check_id == check_id]
    if not matching:
        raise AssistError(
            f"The current scan has no {check_id} finding. It may be fixed already; scan again."
        )
    # One finding with every place of this check, so ids from any file can be named.
    finding = matching[0].model_copy(
        update={"locations": [loc for found in matching for loc in found.locations]}
    )
    ids = [i.strip().lstrip("#") for i in location_ids if i.strip()]
    known = {loc.id for loc in finding.locations}
    unknown = [i for i in ids if i not in known]
    if unknown:
        listing = ", ".join(located(loc) for loc in finding.locations[:MAX_LOCATIONS_SHOWN])
        raise AssistError(
            f"{', '.join('#' + i for i in unknown)} is not a current place of {check_id}. "
            f"Its places now: {listing}."
        )
    resolved = [_as_edit(project, n, edit) for n, edit in enumerate(edits, start=1)]
    context = _context(project, matching, redactions)
    validated = validate_fix(project, context, finding, resolved, raw_findings, ids)
    return validated, _elsewhere(matching, set(validated.new_texts))


def verify_edits(
    path: str, check_id: str, edits: list[ProposedEdit], location_ids: Sequence[str] = ()
) -> str:
    """Run the fix gates on ``edits`` for the problem ``check_id`` reports, in memory only.

    Passing means: every search text appears exactly once, every edited file still parses,
    the problem is gone from every place it was reported in the edited files (or from the
    places named in ``location_ids``), and no other check reports more problems there than
    before. Raises :class:`FixRejectedError` otherwise.
    """
    project = load_project(path)
    validated, elsewhere = check_edits(
        project, analyze_project(project), check_id, edits, location_ids=location_ids
    )
    touched = set(validated.new_texts)
    return (
        f"PASSED. The edits remove {check_id} from {', '.join(sorted(touched))} without new "
        f"problems.{elsewhere} Apply exactly these edits now, then run the "
        "project's tests if it has any: Shipshape never runs code, so it cannot prove the "
        "behaviour is unchanged."
    )


def lesson(name: str = "") -> str:
    """The lesson for a slug, concept or check id; the list of lessons if none matches."""
    found = find_lesson(name) if name.strip() else None
    if found is not None:
        checks = ", ".join(found.checks) or "none"
        return f"# {found.concept}\n\n{found.summary}\n\nTaught by: {checks}\n\n{found.body}"
    listing = "\n".join(f"- {item.slug}: {item.summary}" for item in all_lessons())
    prefix = f"No lesson matches {name!r}. " if name.strip() else ""
    return f"{prefix}Available lessons (pass a slug, concept or check id):\n{listing}"


def write_map(path: str, output: str = "") -> Path:
    """Write the standalone architecture map page and return where it was written.

    By default the page goes to the system's temporary folder, never into the project.
    """
    project = load_project(path)
    report = analyze_project(project)
    target = (
        Path(output).expanduser()
        if output
        else Path(tempfile.gettempdir()) / "shipshape" / f"{project.name}-map.html"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_map_html(report), encoding="utf-8")
    return target.resolve()


__all__ = [
    "AssistError",
    "FixRejectedError",
    "ProposedEdit",
    "lesson",
    "report_text",
    "scan",
    "verify_edits",
    "write_map",
]
