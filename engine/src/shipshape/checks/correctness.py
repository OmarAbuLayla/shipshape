"""Checks for code that runs but can give wrong or misleading results."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import ClassVar

from shipshape.astutil import calls, get_keyword, is_constant, last_name, split_words
from shipshape.checks.base import Check, plural
from shipshape.models import Dimension, Finding, Location, Severity
from shipshape.project import Project, SourceFile

# Words that usually name the unit samples must not be split across, most meaningful first:
# when a file mentions both `subject` and `recording`, the subject is the unit to report.
GROUP_WORDS: tuple[str, ...] = (
    "subject",
    "patient",
    "participant",
    "speaker",
    "donor",
    "person",
    "individual",
    "paper",
    "session",
    "recording",
)
SPLIT_FUNCTIONS = frozenset({"train_test_split", "random_split"})
SAMPLE_SPLITTERS = frozenset(
    {
        "KFold",
        "StratifiedKFold",
        "ShuffleSplit",
        "StratifiedShuffleSplit",
        "RepeatedKFold",
        "RepeatedStratifiedKFold",
    }
)
_IDENTIFIER_LIKE = re.compile(r"[A-Za-z_][A-Za-z0-9_ ]{0,39}")


def _singular(word: str) -> str:
    return word[:-1] if word.endswith("s") and len(word) > 4 else word


def _names_in(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        return [node.attr]
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return [node.name]
    if isinstance(node, ast.keyword) and node.arg:
        return [node.arg]
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _IDENTIFIER_LIKE.fullmatch(node.value)
    ):
        return [node.value]
    return []


# Strings that are display text, not data keys: plot labels, titles, messages.
TEXT_KEYWORDS = frozenset({"label", "title", "xlabel", "ylabel", "desc", "help", "name"})
TEXT_CALLS = frozenset(
    {
        "print",
        "title",
        "suptitle",
        "xlabel",
        "ylabel",
        "set_title",
        "set_xlabel",
        "set_ylabel",
        "text",
        "annotate",
        "legend",
        "write",
        "info",
        "warning",
    }
)


def _display_strings(tree: ast.AST) -> set[int]:
    """ids of string constants used as display text (labels, titles, printed messages)."""
    found: set[int] = set()
    for call in calls(tree):
        values: list[ast.AST] = [kw.value for kw in call.keywords if kw.arg in TEXT_KEYWORDS]
        if last_name(call) in TEXT_CALLS:
            values += call.args
        for value in values:
            found.update(id(n) for n in ast.walk(value) if isinstance(n, ast.Constant))
    return found


def _single_group(tree: ast.AST) -> bool:
    """True if a group variable is pinned to one value, e.g. ``subject = [1]`` or
    ``patient_id = 7``: then all samples come from the same subject and none can leak."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        words = {_singular(w) for w in split_words(target.id)}
        if not words & set(GROUP_WORDS):
            continue
        value = node.value
        if isinstance(value, ast.List | ast.Tuple) and len(value.elts) == 1:
            value = value.elts[0]
        if isinstance(value, ast.Constant) and isinstance(value.value, int | str):
            return True
    return False


def group_mentions(tree: ast.AST) -> dict[str, int]:
    """Map each group word used in identifiers or short strings to its first line.

    Display text (plot labels, titles, printed messages) does not count.
    """
    seen: dict[str, int] = {}
    display = _display_strings(tree)
    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if not isinstance(line, int) or id(node) in display:
            continue
        for name in _names_in(node):
            for word in (_singular(w) for w in split_words(name)):
                if word in GROUP_WORDS and line < seen.get(word, line + 1):
                    seen[word] = line
    return seen


def uses_group_split(tree: ast.AST) -> bool:
    """True if groups are actually passed to a split, not only a group splitter created.

    Counts ``groups=`` with a real value, and ``.split(X, y, groups)`` with the groups as the
    third argument. Creating ``GroupKFold()`` without passing groups splits nothing by group.
    """
    for call in calls(tree):
        groups = get_keyword(call, "groups")
        if groups is not None and not is_constant(groups.value, None):
            return True
        if last_name(call) == "split" and len(call.args) >= 3:
            return True
    return False


def _is_modulo_filter(node: ast.expr) -> bool:
    """True for ``i % 5 == 4``-style conditions, a common hand-rolled split."""
    if not (isinstance(node, ast.Compare) and isinstance(node.left, ast.BinOp)):
        return False
    divisor = node.left.right
    return (
        isinstance(node.left.op, ast.Mod)
        and isinstance(divisor, ast.Constant)
        and isinstance(divisor.value, int)
        and 2 <= divisor.value <= 20
    )


RANGE_CALLS = frozenset({"range", "xrange", "arange"})
SHUFFLE_FUNCTIONS = frozenset({"shuffle"})  # np.random.shuffle(idx), random.shuffle(idx)


def _is_permutation(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and last_name(node) == "permutation"


def _is_sampled_range(node: ast.expr) -> bool:
    """``random.sample(range(n), k)``: positions drawn in random order."""
    return (
        isinstance(node, ast.Call)
        and last_name(node) == "sample"
        and bool(node.args)
        and isinstance(node.args[0], ast.Call)
        and last_name(node.args[0]) in RANGE_CALLS
    )


def _shuffled_index_names(tree: ast.AST) -> set[str]:
    """Names holding shuffled positions: ``idx = np.random.permutation(n)``,
    ``idx = random.sample(range(n), n)``, or a list or range later passed to ``shuffle``."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and (
            _is_permutation(node.value) or _is_sampled_range(node.value)
        ):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif (
            isinstance(node, ast.Call)
            and last_name(node) in SHUFFLE_FUNCTIONS
            and node.args
            and isinstance(node.args[0], ast.Name)
        ):
            names.add(node.args[0].id)
    return names


def _shuffle_slice_sites(tree: ast.AST) -> list[int]:
    """Hand-made splits: shuffled positions cut into parts, as in ``idx[:4000]``."""
    shuffled = _shuffled_index_names(tree)
    if not shuffled:
        return []
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id in shuffled
        and isinstance(node.slice, ast.Slice)
    ]


def _sample_drop_sites(tree: ast.AST) -> list[int]:
    """``train = df.sample(frac=0.8)`` together with ``df.drop(train.index)``."""
    drops_an_index = any(
        last_name(call) == "drop"
        and any(isinstance(a, ast.Attribute) and a.attr == "index" for a in call.args)
        for call in calls(tree)
    )
    if not drops_an_index:
        return []
    sites = []
    for call in calls(tree):
        frac = next((kw.value for kw in call.keywords if kw.arg == "frac"), None)
        if (
            last_name(call) == "sample"
            and isinstance(frac, ast.Constant)
            and isinstance(frac.value, float)
            and 0 < frac.value < 1
        ):
            sites.append(call.lineno)
    return sites


def sample_split_sites(tree: ast.AST) -> list[int]:
    """Line numbers where data is split sample by sample.

    Recognised: ``train_test_split`` and sample-wise splitters (``KFold`` ...), ``i % k``
    filters, shuffled positions sliced into parts, and ``sample(frac=...)`` with ``drop``.
    """
    lines = [
        call.lineno for call in calls(tree) if last_name(call) in SPLIT_FUNCTIONS | SAMPLE_SPLITTERS
    ]
    for node in ast.walk(tree):
        if isinstance(node, ast.comprehension):
            lines.extend(cond.lineno for cond in node.ifs if _is_modulo_filter(cond))
    lines += _shuffle_slice_sites(tree) + _sample_drop_sites(tree)
    return sorted(set(lines))


class GroupedSplitLeakage(Check):
    """Sample-wise splits in code that also tracks subjects, patients, papers and similar.

    Fix contract: the split must pass the groups (``groups=`` or ``.split(X, y, groups)``);
    creating a group splitter that is never given the groups, or renaming the subject
    variable, does not count.
    """

    id: ClassVar[str] = "correctness.grouped-split-leakage"
    title: ClassVar[str] = "Test data may share subjects with training data"
    severity: ClassVar[Severity] = Severity.CRITICAL
    dimension: ClassVar[Dimension] = Dimension.CORRECTNESS
    concept: ClassVar[str] = "Data leakage in evaluation"

    def run(self, project: Project) -> list[Finding]:
        """Flag files that split per sample while a grouping variable is in scope.

        All such files make one finding, like every other check, so a project with the same
        split in two scripts is not counted twice.
        """
        hits = [hit for source in project.parsed if (hit := self._check(source)) is not None]
        if not hits:
            return []
        word = hits[0].word
        if len(hits) == 1:
            where = f"this file also tracks `{word}` (first on line {hits[0].line})"
        else:
            named = ", ".join(f"`{h.word}` in {h.path}" for h in hits[:3])
            more = f" and {len(hits) - 3} more" if len(hits) > 3 else ""
            where = f"{plural(len(hits), 'file')} also track a grouping variable ({named}{more})"
        message = (
            f"Data is split sample by sample, but {where}. If samples from the same {word} end "
            f"up on both the training and the test side, the test score partly measures how "
            f"well the model remembers that {word}, so it will look better than it really is. "
            f"Use a group-aware split (for example GroupShuffleSplit with groups set to the "
            f"{word} ids), unless mixing is intended for this experiment."
        )
        locations = [loc for hit in hits for loc in hit.locations]
        evidence = "; ".join(
            f"{h.path}: group variable `{h.word}`, {plural(len(h.locations), 'split site')}"
            for h in hits
        )
        return [self.finding(message, locations, evidence=evidence)]

    def _check(self, source: SourceFile) -> _SplitHit | None:
        assert source.tree is not None
        sites = sample_split_sites(source.tree)
        if not sites or uses_group_split(source.tree) or _single_group(source.tree):
            return None
        mentions = group_mentions(source.tree)
        if not mentions:
            return None
        word = min(mentions, key=GROUP_WORDS.index)
        return _SplitHit(
            path=source.path,
            word=word,
            line=mentions[word],
            locations=[source.location(site) for site in sites],
        )


@dataclass(frozen=True)
class _SplitHit:
    """One file that splits per sample while it tracks a grouping variable."""

    path: str
    word: str
    line: int
    locations: list[Location]


# Calls that tell someone what happened, stop the program, or keep count of it.
REPORTING_CALLS = frozenset(
    {
        "print",
        "print_exc",
        "warn",
        "debug",
        "info",
        "warning",
        "error",
        "exception",
        "critical",
        "log",
        "append",
        "add",
        "extend",
        "exit",
        "abort",
    }
)


def reports(body: list[ast.stmt], caught: str | None = None) -> bool:
    """True if ``body`` raises, reports, counts, stops, or uses the caught exception ``caught``.

    Assigning a default value (``x = None``) or returning one is none of these: the error is
    still gone without a trace.
    """
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.Raise | ast.AugAssign):
            return True
        if isinstance(node, ast.Call) and last_name(node) in REPORTING_CALLS:
            return True
        if caught and isinstance(node, ast.Name) and node.id == caught:
            return True
    return False


class SwallowedException(Check):
    """``except:``, or ``except Exception:`` that hides every error.

    Fix contract: a broad handler must raise, report (log, warn, print), count, stop, or use
    the caught exception; better, it catches the specific exception expected. Replacing
    ``pass`` with a default value (``x = None``) still hides the error, so it does not count.
    A bare ``except:`` is always reported: it also catches Ctrl+C.
    """

    id: ClassVar[str] = "correctness.swallowed-exception"
    title: ClassVar[str] = "Errors are silently swallowed"
    severity: ClassVar[Severity] = Severity.MAJOR
    dimension: ClassVar[Dimension] = Dimension.CORRECTNESS
    concept: ClassVar[str] = "Handling errors on purpose"

    def run(self, project: Project) -> list[Finding]:
        """Collect bare excepts and broad excepts that neither report nor re-raise.

        A handler whose ``except`` line carries a comment is treated as deliberate: the
        author has explained why ignoring the error is safe, which is what we teach.
        """
        locations: list[Location] = []
        for source in project.parsed:
            assert source.tree is not None
            lines = source.text.splitlines()
            for node in ast.walk(source.tree):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                if "#" in lines[node.lineno - 1].split("except", 1)[-1]:
                    continue
                broad = node.type is None or (
                    isinstance(node.type, ast.Name)
                    and node.type.id in {"Exception", "BaseException"}
                )
                if broad and (node.type is None or not reports(node.body, node.name)):
                    locations.append(source.location(node.lineno))
        if not locations:
            return []
        message = (
            f"In {plural(len(locations), 'place')}, every exception is caught and then ignored "
            f"(or replaced by a default value), or a bare `except:` catches even Ctrl+C. Errors "
            f"disappear silently, so a "
            f"broken run can look like a successful one. Catch the specific exception you "
            f"expect, and log or re-raise everything else."
        )
        return [self.finding(message, locations)]
