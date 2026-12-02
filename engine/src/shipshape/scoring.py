"""Turn findings into a rough 0-100 score per dimension and an overall letter grade.

The numbers are a guide for spotting where the biggest problems are, not a measurement.
"""

from __future__ import annotations

from collections.abc import Iterable

from shipshape.models import Dimension, Finding, Severity

PENALTY: dict[Severity, int] = {Severity.CRITICAL: 40, Severity.MAJOR: 15, Severity.MINOR: 5}
GRADES: tuple[tuple[int, str], ...] = ((90, "A"), (75, "B"), (60, "C"), (40, "D"))


def dimension_scores(findings: Iterable[Finding]) -> dict[Dimension, int]:
    """Start every dimension at 100 and subtract a fixed penalty per finding."""
    scores = dict.fromkeys(Dimension, 100)
    for finding in findings:
        scores[finding.dimension] = max(0, scores[finding.dimension] - PENALTY[finding.severity])
    return scores


# Goes up whenever penalties or grade limits change, so a grade change between versions
# can be told apart from a change in the code.
SCORING_VERSION = 1
NOT_GRADED = "not graded"


def not_graded_reason(skipped: int) -> str:
    """Why a report has no grade: every file was skipped, or there was no code at all."""
    if skipped:
        return (
            "every Python file and notebook was skipped, so no code could be analysed "
            "(see the files that could not be read)"
        )
    return "no Python code was found, so there is nothing to grade"


def version_text(engine_version: str, scoring_version: int) -> str:
    """``engine 0.9.0, scoring 1``: which rules made a grade (scoring left out if unknown)."""
    return f"engine {engine_version}" + (f", scoring {scoring_version}" if scoring_version else "")


def grade_text(grade: str) -> str:
    """The grade for display, or ``not graded`` for a report with nothing analysed."""
    return grade or NOT_GRADED


def overall_grade(scores: dict[Dimension, int]) -> str:
    """Letter grade from the average dimension score."""
    average = sum(scores.values()) / len(scores) if scores else 100
    return next((letter for limit, letter in GRADES if average >= limit), "E")
