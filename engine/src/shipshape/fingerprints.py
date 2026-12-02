"""Stable ids for the places a finding points at.

Line numbers move whenever code above them changes, so they cannot say "this is the same
problem as in the last scan". A location's id is built from what is there instead:

    check id | path | the flagged line, normalised | which copy of that line in the file

Normalising collapses whitespace and drops a trailing comment, so re-indenting a line or
commenting on it keeps its id; changing the code on it gives a new one. Two identical lines in
one file are told apart by their order. Notebook lines are looked up in the joined code of all
cells, so moving a cell keeps its lines' ids. Places without a line (the whole project, or a
whole file) are identified by check and path alone.
"""

from __future__ import annotations

import hashlib
import io
import re
import tokenize
from collections import Counter
from collections.abc import Callable, Iterable
from functools import lru_cache

from shipshape.models import Finding, Location
from shipshape.project import Project, SourceFile

ID_LENGTH = 10
_SPACES = re.compile(r"\s+")


@lru_cache(maxsize=4096)
def normalise(line: str) -> str:
    """The line without its trailing comment, with runs of whitespace collapsed."""
    text = line.strip()
    if "#" in text:
        try:
            for token in tokenize.generate_tokens(io.StringIO(text + "\n").readline):
                if token.type == tokenize.COMMENT:
                    text = text[: token.start[1]]
                    break
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass  # an unfinished statement: the tokens before the error were still read
    return _SPACES.sub(" ", text).strip()


def location_id(check_id: str, path: str, line_text: str | None, occurrence: int) -> str:
    """The id for one place. ``line_text`` is ``None`` for places without a line."""
    key = (
        f"{check_id}|{path}"
        if line_text is None
        else (f"{check_id}|{path}|{line_text}|{occurrence}")
    )
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:ID_LENGTH]


class _FileLines:
    """Normalised lines of one file and, for each line, which copy of its text it is."""

    def __init__(self, text: str) -> None:
        self.lines = [normalise(line) for line in text.splitlines()]
        seen: Counter[str] = Counter()
        self.occurrence: list[int] = []
        for line in self.lines:
            self.occurrence.append(seen[line])
            seen[line] += 1


def _absolute_line(source: SourceFile, location: Location) -> int | None:
    if location.start_line is None:
        return None
    if location.cell is not None and source.cell_starts:
        if location.cell - 1 >= len(source.cell_starts):
            return None
        return source.cell_starts[location.cell - 1] + location.start_line - 1
    return location.start_line


def _other_text(project: Project, path: str) -> str | None:
    """A small text file that is not Python (requirements.txt, .gitignore, ...), or ``None``."""
    if path not in project.files:
        return None
    file = project.root / path
    try:
        if file.stat().st_size > 1_000_000:
            return None
        return file.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None


def assign_ids(project: Project, findings: Iterable[Finding]) -> None:
    """Give every location of ``findings`` its stable id, in place.

    Lines are read from the scanned project, so the ids match what the checks saw.
    """
    sources = {s.path: s for s in project.sources}
    cache: dict[str, _FileLines | None] = {}

    def lines_of(path: str) -> _FileLines | None:
        if path not in cache:
            source = sources.get(path)
            text = source.text if source is not None else _other_text(project, path)
            cache[path] = _FileLines(text) if text is not None else None
        return cache[path]

    for finding in findings:
        for location in finding.locations:
            location.id = _id_for(finding.check_id, location, sources, lines_of)


def _id_for(
    check_id: str,
    location: Location,
    sources: dict[str, SourceFile],
    lines_of: Callable[[str], _FileLines | None],
) -> str:
    if location.path == "." or location.start_line is None:
        return location_id(check_id, location.path, None, 0)
    source = sources.get(location.path)
    line = _absolute_line(source, location) if source is not None else location.start_line
    file_lines = lines_of(location.path)
    if line is None or file_lines is None or not 0 < line <= len(file_lines.lines):
        # The line can't be read: fall back to the line number, which is at least unique.
        return location_id(check_id, location.path, f"@line {location.start_line}", 0)
    return location_id(
        check_id, location.path, file_lines.lines[line - 1], file_lines.occurrence[line - 1]
    )
