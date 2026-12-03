"""Bug mining: real fixes from the corpus projects' commit history.

A developer who wrote "fix data leakage" or "set the random seed" in a commit message has
told us where a real bug was. This module finds such commits (candidates); a later step scans
the code just before and just after each one to see whether Shipshape would have caught the
bug. Commit messages are noisy ("leak" is often a memory leak, "split" often a string split),
so every candidate is judged before it counts.

Only commits and trees are fetched (no file contents), nothing in the projects is run, and
the same safe git settings as :mod:`shipshape.corpus` apply.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from datetime import date
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from shipshape import __version__
from shipshape.corpus import Category, CorpusError, CorpusProject, Manifest, _git, head_commit

DEPTH = 3000  # commits of history to look through per project
MESSAGE_LIMIT = 2000  # characters of a commit message that are kept
HEADLINE_LIMIT = 400  # characters at the start of a message that topics are matched in
CODE_SUFFIXES = (".py", ".ipynb")
RECORD = "\x1e"
FIELD = "\x1f"


class Topic(BaseModel):
    """A kind of bug, how commit messages name it, and the checks meant to catch it.

    A topic with no checks is a bug Shipshape has no rule for yet: every real fix of it is a
    miss by definition, and an idea for a new rule.
    """

    name: str
    pattern: str  # must match the message (case-insensitive)
    also: str | None = None  # must match as well, when one word alone is too vague
    unless: str | None = None  # the message is about something else when this matches
    checks: tuple[str, ...] = ()

    def matches(self, message: str) -> bool:
        """Whether a commit message is about this kind of bug."""
        found = re.search(self.pattern, message, re.IGNORECASE)
        if not found:
            return False
        if self.also and not re.search(self.also, message, re.IGNORECASE):
            return False
        return not (self.unless and re.search(self.unless, message, re.IGNORECASE))


LEAKAGE_CHECKS = ("correctness.grouped-split-leakage", "correctness.test-set-selection")
TOPICS: tuple[Topic, ...] = (
    Topic(
        name="leakage",
        pattern=r"\bleak(s|ed|ing|age|y)?\b",
        unless=(
            r"memory|\bram\b|\bgpu\b|cuda|file ?handle|descriptor|thread|socket|connection"
            r"|password|secret|credential|token|api[ _-]?key"
        ),
        checks=LEAKAGE_CHECKS,
    ),
    Topic(
        name="split",
        pattern=(
            r"train[ _/-]?(test|val\w*)[ _-]?split|\bsplit(s|ting)? (data )?(by|per|on|across)"
            r" (subject|patient|user|group|participant|session|record|person)"
            r"|\b(subject|patient|user|participant|record|person)[ -]?"
            r"(wise|independent|level|based)"
            r"|group ?k[ -]?fold|leave[ -]one[ -](subject|patient|participant|out)|\bloso\b"
            r"|cross[ -]subject|inter[ -]subject"
        ),
        checks=("correctness.grouped-split-leakage",),
    ),
    Topic(
        name="seed",
        pattern=r"\bseed(s|ed|ing)?\b|random[_ ]state|reproducib|determinis",
        checks=("repro.missing-seed",),
    ),
    Topic(
        name="eval-mode",
        pattern=(
            r"\.eval\(\)|\beval(uation)?[ _-]mode|\btrain(ing)?[ _-]mode"
            r"|\bmodel\.(eval|train)\b"
        ),
        checks=("correctness.missing-eval-mode",),
    ),
    Topic(
        name="zero-grad",
        pattern=r"zero_?grad|zero[ -]grad|gradient accumulat|accumulat\w* grad",
        checks=("correctness.missing-zero-grad",),
    ),
    Topic(
        name="test-set",
        pattern=(
            r"\btest[ _-]?(set|data|split)\b.*\b(select|choos|tun|early[ _-]?stop|best|checkpoint)"
            r"|\b(select|choos|tun|early[ _-]?stop|best|checkpoint)\w*\b.*\btest[ _-]?(set|data)\b"
        ),
        checks=("correctness.test-set-selection",),
    ),
    Topic(
        # Fitting a scaler, imputer or resampler on all the data before splitting: no rule yet.
        name="preprocessing",
        pattern=(
            r"normali[sz]|standardi[sz]|scaler|fit_transform|imput|smote|oversampl|undersampl"
            r"|resampl|feature selection|\bpca\b"
        ),
        also=r"\b(train(ing)?|test(ing)?|whole|entire|all|full|before|after|split|fold|leak\w*)\b",
        checks=(),
    ),
    Topic(name="shuffle", pattern=r"\bshuffl", checks=()),
)


class MiningError(CorpusError):
    """Mining one project failed; the message says why."""


class Candidate(BaseModel):
    """A commit whose message says it fixes a kind of bug Shipshape cares about."""

    project: str
    url: str
    commit: str
    parent: str
    date: str
    subject: str
    message: str
    topics: list[str]
    checks: list[str]  # the checks meant to catch it; empty = no rule for it yet
    files: list[str]  # Python files and notebooks the commit changed
    source: str = "corpus"  # "corpus", or "github" for commits found by GitHub's search
    licence: str = ""  # SPDX id for GitHub finds ("none" if there is none); never quoted

    @property
    def key(self) -> str:
        """A short, stable name: ``project@commit``."""
        return f"{self.project}@{self.commit[:12]}"


class MiningRun(BaseModel):
    """The candidates found in one pass over the corpus, and what was looked through."""

    engine_version: str = __version__
    mined_on: str = Field(default_factory=lambda: date.today().isoformat())
    depth: int = DEPTH
    searched: dict[str, int] = Field(default_factory=dict)  # project -> commits looked at
    skipped: dict[str, str] = Field(default_factory=dict)  # project -> why
    candidates: list[Candidate] = Field(default_factory=list)
    github_queries: list[str] = Field(default_factory=list)  # searches run, if any


class Commit(BaseModel):
    """One commit as ``git log`` reports it."""

    sha: str
    parents: list[str]
    date: str
    message: str
    changed: dict[str, str]  # path -> status letter (A, M, D, ...)


def headline(message: str) -> str:
    """The subject and first paragraph of a commit message, where the point of a commit is.

    Long messages mention leakage or seeds in passing ("leakage-safe evaluation" in a feature
    commit); only the start says what the commit is for.
    """
    paragraphs = [p.strip() for p in message.strip().split("\n\n") if p.strip()]
    return " ".join(paragraphs[:2])[:HEADLINE_LIMIT]


def topics_in(message: str) -> list[Topic]:
    """The topics a commit message is about, judged by its :func:`headline`."""
    start = headline(message)
    return [topic for topic in TOPICS if topic.matches(start)]


def deepen(folder: Path, commit: str, depth: int, remote: str | None = None) -> None:
    """Fetch ``depth`` commits of history up to ``commit``: commits and trees, no file contents.

    The checkout itself is not touched. ``remote`` allows a local test repository.
    """
    extra = ["-c", "protocol.file.allow=always"] if remote else []
    args = [
        *extra,
        "fetch",
        "--quiet",
        "--filter=blob:none",
        "--depth",
        str(depth),
        remote or "origin",
        commit,
    ]
    result = _git(args, folder, timeout=900)
    if result.returncode != 0:
        lines = (result.stderr or result.stdout).strip().splitlines()
        raise MiningError(f"git fetch: {lines[-1] if lines else '?'}")


def history(folder: Path, commit: str, limit: int) -> list[Commit]:
    """Up to ``limit`` commits ending at ``commit``, newest first, with the files each changed.

    Merges show no changed files and the oldest fetched commit has no parent; callers skip
    both. Rename detection is off, since it would download file contents.
    """
    fmt = f"{RECORD}%H{FIELD}%P{FIELD}%ad{FIELD}%B{FIELD}"
    result = _git(
        [
            "log",
            "--no-renames",
            "--name-status",
            "--date=short",
            f"--format={fmt}",
            "-n",
            str(limit),
            commit,
        ],
        folder,
        timeout=900,
    )
    if result.returncode != 0:
        lines = (result.stderr or result.stdout).strip().splitlines()
        raise MiningError(f"git log: {lines[-1] if lines else '?'}")
    commits = []
    for record in result.stdout.split(RECORD)[1:]:
        sha, parents, day, message, names = record.split(FIELD, 4)
        changed = {}
        for line in names.strip().splitlines():
            status, _, path = line.partition("\t")
            if path:
                changed[path] = status[:1]
        commits.append(
            Commit(
                sha=sha,
                parents=parents.split(),
                date=day,
                message=message.strip(),
                changed=changed,
            )
        )
    return commits


def candidates_in(project: CorpusProject, commits: list[Commit]) -> list[Candidate]:
    """The commits that change Python code and whose message names a topic."""
    found = []
    for commit in commits:
        if len(commit.parents) != 1:
            continue  # a merge, or the oldest commit fetched
        files = sorted(
            path
            for path, status in commit.changed.items()
            if status == "M" and path.endswith(CODE_SUFFIXES)
        )
        candidate = _candidate(
            project.name,
            project.url,
            commit.sha,
            commit.parents[0],
            commit.date,
            commit.message,
            files,
        )
        if candidate:
            found.append(candidate)
    return found


def _candidate(
    project: str,
    url: str,
    sha: str,
    parent: str,
    day: str,
    message: str,
    files: list[str],
    source: str = "corpus",
    licence: str = "",
) -> Candidate | None:
    """A candidate, if the commit changes code and its message names a topic."""
    topics = topics_in(message)
    if not files or not topics:
        return None
    return Candidate(
        project=project,
        url=url,
        commit=sha,
        parent=parent,
        date=day,
        subject=message.strip().splitlines()[0][:200],
        message=message.strip()[:MESSAGE_LIMIT],
        topics=[topic.name for topic in topics],
        checks=sorted({check for topic in topics for check in topic.checks}),
        files=files,
        source=source,
        licence=licence,
    )


def mine_project(
    project: CorpusProject, cache: Path, depth: int = DEPTH, remote: str | None = None
) -> tuple[int, list[Candidate]]:
    """Fetch the history of one fetched project and return (commits looked at, candidates)."""
    folder = cache / project.name
    if head_commit(folder) != project.commit:
        raise MiningError("not fetched at its pinned commit; run `shipshape corpus fetch`")
    deepen(folder, project.commit, depth, remote)
    commits = history(folder, project.commit, depth)
    return len(commits), candidates_in(project, commits)


def mine_corpus(
    manifest: Manifest,
    depth: int = DEPTH,
    only: list[str] | None = None,
    include_clean: bool = False,
) -> MiningRun:
    """Mine every project in the manifest (clean controls only when asked).

    Clean controls are mostly libraries and templates, whose fixes are about the library, not
    about an analysis, so they are left out by default.
    """
    wanted = set(only or [])
    unknown = wanted - {p.name for p in manifest.projects}
    if unknown:
        raise CorpusError(f"not in the manifest: {', '.join(sorted(unknown))}")
    run = MiningRun(depth=depth)
    for project in manifest.projects:
        if wanted and project.name not in wanted:
            continue
        if project.category is Category.CLEAN and not include_clean and not wanted:
            run.skipped[project.name] = "clean control"
            continue
        try:
            searched, found = mine_project(project, manifest.cache, depth)
        except MiningError as exc:
            run.skipped[project.name] = str(exc)
            continue
        run.searched[project.name] = searched
        run.candidates.extend(found)
    return run


# GitHub's commit search finds more fixes than the corpus projects' own short histories hold.
GITHUB_QUERIES: tuple[str, ...] = (
    "fix data leakage",
    "fix leakage train test",
    "prevent data leakage",
    "split by subject",
    "split by patient",
    "subject-wise split",
    "patient-wise split",
    "GroupKFold",
    "leave one subject out",
    "fix random seed",
    "set random seed",
    "add random_state",
    "model.eval()",
    "missing model.eval",
    "optimizer.zero_grad",
    "early stopping test set",
    "fit scaler on training data",
    "fit scaler only on train",
    "normalize after split",
)
CODE_LANGUAGES = frozenset({"Python", "Jupyter Notebook"})
MAX_REPO_KB = 500_000  # leave out huge repositories, as the corpus does
PER_REPO = 2  # at most this many fixes from one repository, so none dominates
SEARCH_PAUSE = 2.5  # seconds between searches: GitHub allows 30 a minute
CALL_PAUSE = 0.5  # seconds between other API calls, to stay clear of GitHub's burst limits
RATE_WAIT = 90.0  # seconds to wait once after GitHub says to slow down

Gh = Callable[[list[str]], str]  # runs `gh` with these arguments, returns its output


def run_gh(args: list[str]) -> str:
    """Run the GitHub CLI (signed in already) and return what it printed."""
    result = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if result.returncode != 0:
        lines = (result.stderr or result.stdout).strip().splitlines()
        raise MiningError(f"gh {args[0]}: {lines[-1] if lines else '?'}")
    return result.stdout


class RepoInfo(BaseModel):
    """What decides whether a repository found by search is worth a look."""

    language: str | None
    licence: str
    size_kb: int


def patient(gh: Gh, pause: float = CALL_PAUSE, wait: float = RATE_WAIT) -> Gh:
    """``gh`` with a short pause before each call and one retry after a rate-limit answer."""

    def call(args: list[str]) -> str:
        time.sleep(pause)
        try:
            return gh(args)
        except MiningError as exc:
            if "rate limit" not in str(exc).lower():
                raise
            time.sleep(wait)
            return gh(args)

    return call


def repo_info(full_name: str, gh: Gh) -> RepoInfo:
    """The main language, licence and size of ``owner/repo``."""
    data = json.loads(gh(["api", f"repos/{full_name}"]))
    licence = (data.get("license") or {}).get("spdx_id") or "none"
    return RepoInfo(language=data.get("language"), licence=licence, size_kb=data.get("size", 0))


def changed_code(full_name: str, sha: str, gh: Gh) -> list[str]:
    """Python files and notebooks a commit modified, from the API (nothing is cloned)."""
    data = json.loads(gh(["api", f"repos/{full_name}/commits/{sha}"]))
    return sorted(
        f["filename"]
        for f in data.get("files", [])
        if f.get("status") == "modified" and f["filename"].endswith(CODE_SUFFIXES)
    )


def search_github(
    queries: tuple[str, ...] | list[str] = GITHUB_QUERIES,
    gh: Gh = run_gh,
    per_query: int = 100,
    exclude: set[str] | None = None,
    pause: float = SEARCH_PAUSE,
    progress: Callable[[str, int], None] | None = None,
) -> tuple[list[Candidate], dict[str, str]]:
    """Bug-fix candidates from GitHub's commit search.

    Only public, non-fork Python or notebook repositories under :data:`MAX_REPO_KB` count,
    at most :data:`PER_REPO` commits each, and only single-parent commits whose headline names
    a topic and that modify code. ``exclude`` holds repository URLs to leave out (the corpus).
    Authors' names and emails in the results are not kept. Returns the candidates and the
    searches that failed (query -> why); a failed search does not lose the others.
    ``progress`` is told each query and the number of candidates so far, before it runs.
    """
    seen: set[str] = set()
    per_repo: Counter[str] = Counter()
    infos: dict[str, RepoInfo | None] = {}
    found: list[Candidate] = []
    failed: dict[str, str] = {}
    for number, query in enumerate(queries):
        if progress:
            progress(query, len(found))
        if number and pause:
            time.sleep(pause)
        fields = "sha,parents,repository,commit"
        try:
            hits = json.loads(
                gh(["search", "commits", query, "--limit", str(per_query), "--json", fields])
            )
        except (MiningError, ValueError) as exc:
            failed[query] = str(exc)[:300]
            continue
        for hit in hits:
            sha = hit["sha"]
            repo = hit["repository"]
            full = repo["fullName"]
            url = f"https://github.com/{full}"
            if sha in seen or repo.get("isFork") or repo.get("isPrivate"):
                continue
            seen.add(sha)
            message = hit["commit"]["message"]
            if (
                len(hit["parents"]) != 1
                or url in (exclude or set())
                or per_repo[full] >= PER_REPO
                or not topics_in(message)
            ):
                continue
            if full not in infos:
                try:
                    infos[full] = repo_info(full, gh)
                except (MiningError, ValueError):
                    infos[full] = None
            info = infos[full]
            if info is None or info.language not in CODE_LANGUAGES or info.size_kb > MAX_REPO_KB:
                continue
            try:
                files = changed_code(full, sha, gh)
            except (MiningError, ValueError):
                continue
            candidate = _candidate(
                full.replace("/", "__"),
                url,
                sha,
                hit["parents"][0]["sha"],
                hit["commit"]["author"]["date"][:10],
                message,
                files,
                source="github",
                licence=info.licence,
            )
            if candidate:
                found.append(candidate)
                per_repo[full] += 1
    return found, failed


def mining_dir(manifest_path: Path) -> Path:
    """Where mining keeps its files, next to the manifest."""
    return manifest_path.parent / "mining"


def candidates_path(manifest_path: Path) -> Path:
    """The candidates file of the latest mining run."""
    return mining_dir(manifest_path) / "candidates.json"


def save_run(run: MiningRun, path: Path) -> None:
    """Write a mining run as JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(run.model_dump_json(indent=2), encoding="utf-8")


def load_run(path: Path) -> MiningRun:
    """Read a mining run written by :func:`save_run`."""
    try:
        return MiningRun.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except OSError as exc:
        raise CorpusError(f"cannot read {path}: {exc}") from exc
    except (ValueError, ValidationError) as exc:
        raise CorpusError(f"{path} is not a mining run: {exc}") from exc
