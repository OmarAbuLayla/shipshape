"""A private corpus of real projects, pinned to commits, for measuring the checks.

The manifest lists each project's git URL, the commit to use, its category and licence. Only
the manifest and the results are kept; the code is fetched into a cache folder outside the
repository and can be deleted at any time. Fetched code is untrusted: nothing in it is run,
git hooks and LFS filters are off, and submodules and symlinks are not followed.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

# What the checks read. Data files (CSV, EDF, arrays, pickles, images) are never checked out,
# so data that a repository ships, possibly about people, never lands on this machine.
CODE_FILES = (
    ".py",
    ".ipynb",
    ".txt",
    ".md",
    ".rst",
    ".yml",
    ".yaml",
    ".toml",
    ".cfg",
    ".ini",
    "Pipfile",
    ".gitignore",
)
COMMIT = re.compile(r"^[0-9a-f]{40}$")
GITHUB_URL = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+?(\.git)?$")
# Settings for every git call on fetched code: no hooks, no LFS downloads, no symlinks, no
# local-file remotes, never ask for a password (a private or deleted repo just fails).
SAFE_GIT = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.symlinks=false",
    "-c",
    "filter.lfs.smudge=",
    "-c",
    "filter.lfs.process=",
    "-c",
    "filter.lfs.required=false",
    "-c",
    "protocol.file.allow=never",
    "-c",
    "advice.detachedHead=false",
)


class CorpusError(ValueError):
    """The manifest is unusable; the message says what to change."""


class Category(StrEnum):
    """What kind of project this is, for per-category summaries."""

    PAPER = "paper"  # code published with a paper
    KAGGLE = "kaggle"  # competition or Kaggle-style notebooks
    STUDENT = "student"  # course, seminar or thesis projects
    AI = "ai"  # written with an AI assistant (CLAUDE.md, .cursorrules, co-author lines)
    CLEAN = "clean"  # well-kept controls: findings here are suspect


class CorpusProject(BaseModel):
    """One project in the corpus."""

    name: str = Field(pattern=r"^[\w.-]+$")
    url: str
    commit: str
    category: Category
    licence: str  # SPDX id from GitHub, or "none" (scanned locally, never quoted)
    paths: list[str] = Field(default_factory=list)  # sparse checkout: only these folders
    notes: str = ""

    @field_validator("url")
    @classmethod
    def _github_https(cls, url: str) -> str:
        if not GITHUB_URL.match(url):
            raise ValueError("must be an https://github.com/<owner>/<repo> URL")
        return url

    @field_validator("commit")
    @classmethod
    def _full_sha(cls, commit: str) -> str:
        if not COMMIT.match(commit):
            raise ValueError("must be a full 40-character commit hash")
        return commit


class Manifest(BaseModel):
    """The corpus: where clones live and which projects to fetch."""

    cache: Path
    projects: list[CorpusProject]


def load_manifest(path: Path) -> Manifest:
    """Read and check a corpus manifest; a relative ``cache`` is relative to the manifest."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise CorpusError(f"cannot read the manifest {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise CorpusError(f"{path} is not valid YAML: {exc}") from exc
    try:
        manifest = Manifest.model_validate(data)
    except ValidationError as exc:
        raise CorpusError(f"{path} has problems:\n{exc}") from exc
    names = [p.name for p in manifest.projects]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise CorpusError(f"{path}: project names must be unique: {', '.join(duplicates)}")
    if not manifest.cache.is_absolute():
        manifest.cache = (path.parent / manifest.cache).resolve()
    return manifest


class FetchStatus(StrEnum):
    """What fetching one project did."""

    FETCHED = "fetched"
    UP_TO_DATE = "up to date"
    FAILED = "failed"


@dataclass(frozen=True)
class FetchResult:
    """The outcome for one project, with a reason when it failed."""

    name: str
    status: FetchStatus
    detail: str = ""


def _git(args: list[str], cwd: Path, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
    return subprocess.run(
        ["git", *SAFE_GIT, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def head_commit(folder: Path) -> str | None:
    """The commit checked out in ``folder``, or ``None`` if it is not a git checkout."""
    if not (folder / ".git").exists():
        return None
    result = _git(["rev-parse", "HEAD"], folder, timeout=30)
    return result.stdout.strip() if result.returncode == 0 else None


def _origin(folder: Path) -> str | None:
    result = _git(["remote", "get-url", "origin"], folder, timeout=30)
    return result.stdout.strip() if result.returncode == 0 else None


def fetch_project(project: CorpusProject, cache: Path, remote: str | None = None) -> FetchResult:
    """Check out ``project`` at its pinned commit in ``cache/<name>``.

    Only the pinned commit is fetched (depth 1, file contents on demand), and only code and
    config files are checked out (:data:`CODE_FILES`), so data files in the repository are
    never downloaded; ``paths`` narrows that to some folders. A folder that is already at the
    right commit is left alone;
    a folder that is our own clone of the same URL is fetched again; any other folder is never
    touched. ``remote`` overrides the URL (tests use a local repository).
    """
    target = cache / project.name
    url = remote or project.url
    if head_commit(target) == project.commit:
        return FetchResult(project.name, FetchStatus.UP_TO_DATE)
    if target.exists():
        if _origin(target) != url:
            return FetchResult(
                project.name,
                FetchStatus.FAILED,
                f"{target} exists and is not a clone of {url}; move it away first",
            )
        shutil.rmtree(target, onerror=_make_writable)
    target.mkdir(parents=True)
    extra = ["-c", "protocol.file.allow=always"] if remote else []
    steps = [
        ["init", "--quiet"],
        ["remote", "add", "origin", url],
        [
            *extra,
            "fetch",
            "--quiet",
            "--depth",
            "1",
            "--filter=blob:none",
            "origin",
            project.commit,
        ],
    ]
    steps.append(["sparse-checkout", "set", "--no-cone", *sparse_patterns(project.paths)])
    steps.append([*extra, "checkout", "--quiet", "--detach", "FETCH_HEAD"])
    for step in steps:
        result = _git(step, target)
        if result.returncode != 0:
            problem = (result.stderr or result.stdout).strip().splitlines()
            return FetchResult(
                project.name,
                FetchStatus.FAILED,
                f"git {step[0] if step[0] != '-c' else step[2]}: {problem[-1] if problem else '?'}",
            )
    return FetchResult(project.name, FetchStatus.FETCHED)


def sparse_patterns(paths: list[str]) -> list[str]:
    """Code and config files everywhere, or (with ``paths``) at the top level and in ``paths``.

    Top-level files such as ``requirements.txt`` and the README always come, since checks use
    them.
    """
    if not paths:
        return [f"*{name}" for name in CODE_FILES]
    top = [f"/*{name}" for name in CODE_FILES]
    return top + [f"/{p.strip('/')}/**/*{name}" for p in paths for name in CODE_FILES]


def _make_writable(function: Callable[[str], object], path: str, _exc: object) -> None:
    """Git marks its object files read-only, which ``rmtree`` can't delete on Windows."""
    Path(path).chmod(0o700)
    function(path)


def fetch_all(manifest: Manifest, only: list[str] | None = None) -> list[FetchResult]:
    """Fetch every project (or the ones named in ``only``), one after another."""
    wanted = set(only or [])
    unknown = wanted - {p.name for p in manifest.projects}
    if unknown:
        raise CorpusError(f"not in the manifest: {', '.join(sorted(unknown))}")
    manifest.cache.mkdir(parents=True, exist_ok=True)
    return [
        fetch_project(project, manifest.cache)
        for project in manifest.projects
        if not wanted or project.name in wanted
    ]
