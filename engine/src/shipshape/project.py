"""Load a project from disk once, so every check can share the parsed result."""

from __future__ import annotations

import ast
import fnmatch
import re
import warnings
from bisect import bisect_right
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

from shipshape.ignore import IgnoreRules, load_rules
from shipshape.models import Location
from shipshape.notebooks import NotebookError, notebook_to_source
from shipshape.scanner import discover_files

MAX_SOURCE_BYTES = 1_000_000  # larger code is almost always generated or data
# Notebook files are mostly saved outputs (images as base64), so the file itself may be much
# bigger than its code; this cap only keeps a giant file from being read into memory.
MAX_NOTEBOOK_BYTES = 50_000_000
TEST_DIR_NAMES = frozenset({"tests", "test"})
# A file named like a test is only treated as one if it contains tests: experiment scripts
# such as perturbation_test.py share the naming pattern.
TEST_CONTENT = re.compile(
    r"^\s*(?:async\s+)?def test|^\s*class Test|^\s*(?:import|from)\s+(?:pytest|unittest)\b",
    re.MULTILINE,
)


def count_code_lines(text: str) -> int:
    """Count lines that are neither blank nor pure comments."""
    return sum(
        1 for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
    )


def _load_source(path: Path) -> tuple[str, tuple[int, ...]] | str:
    """The analysed text and cell starts of a ``.py`` file or notebook, or why it was skipped.

    The 1 MB limit applies to the code: a notebook's saved outputs (plots, tables) don't
    count, since only its code cells are analysed. A notebook file still has a much larger
    cap, so a giant file is never read into memory.
    """
    limit = MAX_NOTEBOOK_BYTES if path.suffix == ".ipynb" else MAX_SOURCE_BYTES
    try:
        if path.stat().st_size > limit:
            return f"larger than {limit // 1_000_000} MB, probably generated or data"
        raw = path.read_text(encoding="utf-8-sig", errors="replace")  # drop a leading BOM
    except OSError:
        return "could not be read (unreadable file)"
    if path.suffix == ".py":
        return raw, ()
    try:
        text, starts = notebook_to_source(raw)
    except NotebookError:
        return "could not be read (broken notebook)"
    if len(text.encode("utf-8")) > MAX_SOURCE_BYTES:
        return "its code cells are larger than 1 MB, probably generated"
    return text, starts


def read_source(path: Path) -> tuple[str, tuple[int, ...]] | None:
    """The text Shipshape analyses for a ``.py`` file or notebook, and each cell's first line.

    ``None`` for other files, files that are too large or unreadable, and broken notebooks.
    Notebooks become their code cells joined in order (magics blanked).
    """
    if path.suffix not in {".py", ".ipynb"}:
        return None
    loaded = _load_source(path)
    return None if isinstance(loaded, str) else loaded


def skipped_sources(project: Project) -> list[tuple[str, str]]:
    """(path, reason) for every ``.py`` file or notebook the checks never saw."""
    loaded = {s.path: s for s in project.sources}
    skipped = []
    for rel in project.files:
        if not rel.endswith((".py", ".ipynb")):
            continue
        source = loaded.get(rel)
        if source is None:
            outcome = _load_source(project.root / rel)
            reason = outcome if isinstance(outcome, str) else "could not be read"
            skipped.append((rel, reason))
        elif source.tree is None:
            skipped.append((rel, f"does not parse as Python ({_parse_error(source.text)})"))
    return skipped


def _parse_error(text: str) -> str:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ast.parse(text)
    except SyntaxError as exc:
        return f"line {exc.lineno}: {exc.msg}"
    except ValueError as exc:
        return str(exc)
    return "unknown error"


def _parse(text: str) -> ast.Module | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


@dataclass(frozen=True)
class SourceFile:
    """A Python file or notebook, with its parsed syntax tree (``None`` if it does not parse)."""

    path: str
    text: str
    tree: ast.Module | None
    code_lines: int
    cell_starts: tuple[int, ...] = ()

    @property
    def is_notebook(self) -> bool:
        """True for ``.ipynb`` files."""
        return self.path.endswith(".ipynb")

    @property
    def name(self) -> str:
        """File name without directories."""
        return PurePosixPath(self.path).name

    @property
    def stem(self) -> str:
        """File name without directories or extension."""
        return PurePosixPath(self.path).stem

    @property
    def dir_parts(self) -> tuple[str, ...]:
        """Directory names between the project root and this file."""
        return PurePosixPath(self.path).parts[:-1]

    @property
    def is_test(self) -> bool:
        """True for test modules: anything in a ``tests`` folder or ``conftest.py``, and files
        named like tests (``test_*.py``, ``*_test.py``) that actually contain tests."""
        if self.name == "conftest.py" or any(part in TEST_DIR_NAMES for part in self.dir_parts):
            return True
        named_like_test = self.name.startswith("test_") or self.name.endswith("_test.py")
        return named_like_test and bool(TEST_CONTENT.search(self.text))

    def location(self, start_line: int | None = None, end_line: int | None = None) -> Location:
        """Build a ``Location``, translating notebook lines into (cell, line-in-cell)."""
        if not self.cell_starts or start_line is None:
            return Location(path=self.path, start_line=start_line, end_line=end_line)
        index = max(bisect_right(self.cell_starts, start_line) - 1, 0)
        base = self.cell_starts[index]
        next_start = self.cell_starts[index + 1] if index + 1 < len(self.cell_starts) else None
        in_cell_end = None
        if end_line is not None and (next_start is None or end_line < next_start):
            in_cell_end = end_line - base + 1
        return Location(
            path=self.path, cell=index + 1, start_line=start_line - base + 1, end_line=in_cell_end
        )


@dataclass(frozen=True)
class Project:
    """Everything the checks need to know about a project."""

    root: Path
    sources: tuple[SourceFile, ...]
    files: tuple[str, ...]
    ignore: IgnoreRules = field(default_factory=IgnoreRules)
    excluded: tuple[str, ...] = ()  # files left out by .shipshapeignore patterns
    overrides: frozenset[str] = frozenset()  # files changed in memory, not on disk

    @property
    def name(self) -> str:
        """Folder name of the project."""
        return self.root.name

    @property
    def parsed(self) -> list[SourceFile]:
        """Sources whose syntax tree is available."""
        return [s for s in self.sources if s.tree is not None]

    @property
    def python_files(self) -> list[SourceFile]:
        """Parsed ``.py`` files (no notebooks)."""
        return [s for s in self.parsed if not s.is_notebook]

    def files_matching(self, *patterns: str, max_depth: int | None = None) -> list[str]:
        """Return project files whose name matches any glob pattern, optionally depth-limited."""
        matches = []
        for rel in self.files:
            path = PurePosixPath(rel)
            if max_depth is not None and len(path.parts) > max_depth:
                continue
            if any(fnmatch.fnmatch(path.name, pattern) for pattern in patterns):
                matches.append(rel)
        return matches

    def local_module_names(self) -> set[str]:
        """Names a project's own imports can resolve to: module stems and their folder names."""
        names: set[str] = set()
        for rel in self.files:
            path = PurePosixPath(rel)
            if path.suffix in {".py", ".ipynb"}:
                names.add(path.stem)
                names.update(path.parts[:-1])
        return names

    def with_texts(self, texts: dict[str, str]) -> Project:
        """A copy of the project in which the given files have new contents (in memory only)."""
        sources = tuple(
            SourceFile(
                s.path, texts[s.path], _parse(texts[s.path]), count_code_lines(texts[s.path])
            )
            if s.path in texts
            else s
            for s in self.sources
        )
        return replace(self, sources=sources, overrides=self.overrides | set(texts))

    @classmethod
    def load(cls, root: Path) -> Project:
        """Read and parse every Python file and notebook under ``root``.

        Files matched by a ``.shipshapeignore`` pattern are left out entirely (and listed in
        ``excluded``), as if they were not part of the project.
        """
        root = root.resolve()
        found = [(path, path.relative_to(root).as_posix()) for path in discover_files(root)]
        rules = load_rules(root, [rel for _, rel in found])
        sources: list[SourceFile] = []
        files: list[str] = []
        excluded: list[str] = []
        for path, rel in found:
            if rules.ignores(rel):
                excluded.append(rel)
                continue
            files.append(rel)
            loaded = read_source(path)
            if loaded is None:
                continue
            text, starts = loaded
            sources.append(SourceFile(rel, text, _parse(text), count_code_lines(text), starts))
        return cls(
            root=root,
            sources=tuple(sources),
            files=tuple(files),
            ignore=rules,
            excluded=tuple(excluded),
        )
