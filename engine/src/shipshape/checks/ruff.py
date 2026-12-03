"""A curated subset of ruff's rules, translated into Shipshape findings.

Only rules that point to real bugs or clear readability problems are enabled. Ruff's full
rule set would bury the important findings, which defeats the teaching purpose.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from shipshape.checks.base import Check, plural
from shipshape.checks.data_handling import array_none_comparisons
from shipshape.models import Dimension, Finding, Location, Severity
from shipshape.project import Project


@dataclass(frozen=True)
class Rule:
    """How one ruff rule is presented."""

    check_id: str
    title: str
    dimension: Dimension
    severity: Severity
    concept: str
    explanation: str


RULES: dict[str, Rule] = {
    "F821": Rule(
        "lint.undefined-name",
        "Names that don't exist",
        Dimension.CORRECTNESS,
        Severity.CRITICAL,
        "How Python resolves names",
        "These lines crash with NameError as soon as they run, usually after a rename.",
    ),
    "B006": Rule(
        "lint.mutable-default",
        "Mutable default arguments",
        Dimension.CORRECTNESS,
        Severity.MAJOR,
        "Mutable default arguments",
        "A list or dict default is created once and shared between calls, so data leaks "
        "from one call into the next. Default to None and create it inside the function.",
    ),
    "B023": Rule(
        "lint.loop-closure",
        "Functions capture a loop variable",
        Dimension.CORRECTNESS,
        Severity.MINOR,
        "Closures and late binding",
        "If these functions run later (callbacks, a list of functions), they all see the loop "
        "variable's last value, not the value from their own iteration. Bind it as a default "
        "argument (`lambda q=query: ...`). If they run immediately inside the loop, as with a "
        "retry helper, it is safe, but binding it still makes that obvious to readers.",
    ),
    "F811": Rule(
        "lint.redefined-name",
        "Definitions overwritten before use",
        Dimension.CORRECTNESS,
        Severity.MAJOR,
        "One name, one meaning",
        "A name is defined again before the first definition was used, so one of them is dead "
        "code and it is unclear which one runs.",
    ),
    "F401": Rule(
        "lint.unused-import",
        "Unused imports",
        Dimension.READABILITY,
        Severity.MINOR,
        "Keeping code lean",
        "Unused imports slow down loading and suggest dependencies the code doesn't have.",
    ),
    "F841": Rule(
        "lint.unused-variable",
        "Unused variables",
        Dimension.READABILITY,
        Severity.MINOR,
        "Keeping code lean",
        "A value is computed and never used: either dead code, or a bug where it should "
        "have been used.",
    ),
    "F403": Rule(
        "lint.star-import",
        "Star imports",
        Dimension.READABILITY,
        Severity.MINOR,
        "Explicit imports",
        "`from x import *` hides where names come from and can silently overwrite your own.",
    ),
    "E711": Rule(
        "lint.none-comparison",
        "Comparisons with == None",
        Dimension.READABILITY,
        Severity.MINOR,
        "Idiomatic Python",
        "Use `is None` / `is not None`; `==` can be overridden and behaves oddly with arrays.",
    ),
    "E712": Rule(
        "lint.bool-comparison",
        "Comparisons with == True / False",
        Dimension.READABILITY,
        Severity.MINOR,
        "Idiomatic Python",
        "Write `if flag:` or `if not flag:` instead of comparing to True or False.",
    ),
    "PLW0603": Rule(
        "lint.global-statement",
        "Functions change global variables",
        Dimension.STRUCTURE,
        Severity.MINOR,
        "Avoiding global state",
        "Global state makes behaviour depend on call order and makes functions hard to test. "
        "Pass values in and return results instead.",
    ),
    "PLR0913": Rule(
        "lint.too-many-arguments",
        "Functions with too many parameters",
        Dimension.STRUCTURE,
        Severity.MINOR,
        "Small interfaces",
        "More than five parameters is hard to call correctly. Group related ones into a "
        "dataclass or config object.",
    ),
}


class RuffCheck(Check):
    """Runs ruff once and turns each triggered rule into one finding."""

    id: ClassVar[str] = "lint"
    title: ClassVar[str] = "Lint"
    severity: ClassVar[Severity] = Severity.MINOR
    dimension: ClassVar[Dimension] = Dimension.READABILITY
    concept: ClassVar[str] = "Linting"

    def run(self, project: Project) -> list[Finding]:
        """Run ruff with the curated rules; notebooks are skipped (handled by other checks).

        Files changed in memory (``project.overrides``, e.g. after applying fixes) are checked
        from their new text instead of the copy on disk.
        """
        items = [
            item
            for item in _ruff([str(project.root)])
            if _relative(item, project.root) not in project.overrides
        ]
        texts = {s.path: s.text for s in project.sources}
        for rel in sorted(project.overrides):
            if rel.endswith(".py") and rel in texts:
                filename = str(project.root / rel)
                items += _ruff(["--stdin-filename", filename, "-"], texts[rel])
        findings = self.translate(items, project.root)
        return refine(findings, project)

    @staticmethod
    def translate(items: list[dict[str, object]], root: Path) -> list[Finding]:
        """Group ruff's JSON diagnostics by rule into findings."""
        grouped: dict[str, list[Location]] = defaultdict(list)
        for item in items:
            code = str(item.get("code"))
            location = item.get("location")
            if code not in RULES or not isinstance(location, dict):
                continue
            try:
                path = Path(str(item["filename"])).resolve().relative_to(root.resolve())
            except (KeyError, ValueError):
                continue
            row = location.get("row")
            grouped[code].append(
                Location(path=path.as_posix(), start_line=row if isinstance(row, int) else None)
            )
        findings = []
        for code, locations in grouped.items():
            rule = RULES[code]
            files = len({loc.path for loc in locations})
            message = (
                f"{plural(len(locations), 'place')} in {plural(files, 'file')}. {rule.explanation}"
            )
            findings.append(
                Finding(
                    check_id=rule.check_id,
                    title=rule.title,
                    severity=rule.severity,
                    dimension=rule.dimension,
                    concept=rule.concept,
                    message=message,
                    locations=locations,
                    evidence=f"ruff {code}",
                )
            )
        return findings


def refine(findings: list[Finding], project: Project) -> list[Finding]:
    """Ruff's findings with places Shipshape knows better about left out."""
    return without_unchanged_defaults(without_array_comparisons(findings, project), project)


def without_array_comparisons(findings: list[Finding], project: Project) -> list[Finding]:
    """Leave out ``== None`` places that ``correctness.array-none-comparison`` reports."""
    taken = {
        (source.path, line)
        for source in project.parsed
        if source.tree is not None and not source.is_notebook
        for line in array_none_comparisons(source.tree)
    }
    return _drop_places(findings, "E711", taken)


MUTATING_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "pop",
        "remove",
        "clear",
        "update",
        "setdefault",
        "popitem",
        "add",
        "discard",
        "sort",
        "reverse",
    }
)


def without_unchanged_defaults(findings: list[Finding], project: Project) -> list[Finding]:
    """Leave out mutable defaults the function only reads.

    A shared ``[]`` or ``{}`` default only causes trouble if the function changes it, returns
    it or stores it (on ``self``, in a container): then one call sees another's data. A
    default that is only read, iterated or passed on behaves like a constant.
    """
    taken = {
        (source.path, line)
        for source in project.parsed
        if source.tree is not None and not source.is_notebook
        for line in _read_only_defaults(source.tree)
    }
    return _drop_places(findings, "B006", taken)


def _read_only_defaults(tree: ast.AST) -> list[int]:
    """Lines of list, dict or set defaults that their function never changes or hands out."""
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        arguments = node.args
        positional = [*arguments.posonlyargs, *arguments.args]
        pairs = list(
            zip(
                positional[len(positional) - len(arguments.defaults) :],
                arguments.defaults,
                strict=True,
            )
        )
        pairs += [
            (a, d) for a, d in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True) if d
        ]
        for argument, default in pairs:
            if _is_mutable_literal(default) and not _changes_or_escapes(node, argument.arg):
                lines.append(default.lineno)
    return lines


def _is_mutable_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.List | ast.Dict | ast.Set):
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"list", "dict", "set"}
    )


def _is_name(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _hands_out(value: ast.AST, name: str) -> bool:
    """``value`` is the object itself (``x``), or holds it directly (``(x, y)``, ``[x]``)."""
    if isinstance(value, ast.Tuple | ast.List | ast.Set):
        return any(_hands_out(element, name) for element in value.elts)
    if isinstance(value, ast.Dict):
        return any(v is not None and _hands_out(v, name) for v in value.values)
    return _is_name(value, name)


def _changes_or_escapes(function: ast.AST, name: str) -> bool:
    """True if ``name`` is changed in place or by ``+=``, or the object itself is returned,
    yielded or stored on an attribute or in a container."""
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if _is_name(node.func.value, name) and node.func.attr in MUTATING_METHODS:
                return True
        elif isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign | ast.Delete):
            targets = node.targets if isinstance(node, ast.Assign | ast.Delete) else [node.target]
            for target in targets:
                if isinstance(target, ast.Subscript | ast.Attribute) and _is_name(
                    target.value, name
                ):
                    return True
                if isinstance(node, ast.AugAssign) and _is_name(target, name):
                    return True
            value = getattr(node, "value", None)
            stored = any(isinstance(t, ast.Attribute | ast.Subscript) for t in targets)
            if stored and value is not None and _hands_out(value, name):
                return True
        elif (
            isinstance(node, ast.Return | ast.Yield | ast.YieldFrom)
            and node.value is not None
            and _hands_out(node.value, name)
        ):
            return True
    return False


def _drop_places(findings: list[Finding], code: str, taken: set[tuple[str, int]]) -> list[Finding]:
    """``findings`` without the places of rule ``code`` listed in ``taken``."""
    if not taken:
        return findings
    kept = []
    for finding in findings:
        if finding.check_id == RULES[code].check_id:
            locations = [
                loc for loc in finding.locations if (loc.path, loc.start_line) not in taken
            ]
            if not locations:
                continue
            if len(locations) != len(finding.locations):
                files = len({loc.path for loc in locations})
                message = (
                    f"{plural(len(locations), 'place')} in {plural(files, 'file')}. "
                    f"{RULES[code].explanation}"
                )
                finding = finding.model_copy(update={"locations": locations, "message": message})
        kept.append(finding)
    return kept


def _ruff(arguments: list[str], stdin: str | None = None) -> list[dict[str, object]]:
    """Run ruff with the curated rules and return its JSON diagnostics."""
    command = [
        sys.executable,
        "-m",
        "ruff",
        "check",
        "--isolated",
        "--no-cache",
        "--exit-zero",
        "--output-format",
        "json",
        "--select",
        ",".join(RULES),
        "--extend-exclude",
        "*.ipynb,build,env",
        *arguments,
    ]
    result = subprocess.run(
        command,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ruff failed: {result.stderr.strip()[:300]}")
    items: list[dict[str, object]] = json.loads(result.stdout or "[]")
    return items


def _relative(item: dict[str, object], root: Path) -> str | None:
    """Project-relative POSIX path of a diagnostic, or ``None`` if it lies outside."""
    try:
        return Path(str(item["filename"])).resolve().relative_to(root.resolve()).as_posix()
    except (KeyError, ValueError):
        return None
