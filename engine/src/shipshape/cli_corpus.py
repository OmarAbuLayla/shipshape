"""``shipshape corpus``: fetch and scan a private corpus of real projects."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from shipshape import __version__
from shipshape.checks import RULES, default_checks
from shipshape.checks.ruff import RuffCheck
from shipshape.corpus import Category, CorpusError, FetchStatus, fetch_all, load_manifest
from shipshape.corpus_scan import (
    CorpusSummary,
    attention,
    check_rows,
    diff_summaries,
    grades_by_category,
    load_summary,
    results_dir,
    scan_corpus,
)

DEFAULT_MANIFEST = Path("local/corpus/manifest.yaml")

corpus_app = typer.Typer(
    no_args_is_help=True,
    help="Measure the checks on a private corpus of real projects pinned to commits.",
)

ManifestOption = Annotated[
    Path, typer.Option("--manifest", "-m", help="The corpus manifest (YAML).")
]

STATUS_STYLE = {
    FetchStatus.FETCHED: "green",
    FetchStatus.UP_TO_DATE: "grey58",
    FetchStatus.FAILED: "red",
}


@corpus_app.command("fetch")
def fetch(
    manifest: ManifestOption = DEFAULT_MANIFEST,
    only: Annotated[
        list[str] | None, typer.Option("--only", help="Fetch only this project (repeatable).")
    ] = None,
) -> None:
    """Check out every project at its pinned commit in the manifest's cache folder.

    Nothing in the fetched code is run. Projects already at the right commit are skipped.
    """
    console = Console()
    try:
        loaded = load_manifest(manifest)
        console.print(f"Fetching into {loaded.cache}")
        results = fetch_all(loaded, only)
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    for result in results:
        style = STATUS_STYLE[result.status]
        detail = f"  {result.detail}" if result.detail else ""
        console.print(
            f"[{style}]{result.status.value:>10}[/]  {result.name}{detail}", highlight=False
        )
    failed = sum(r.status is FetchStatus.FAILED for r in results)
    console.print(f"{len(results) - failed} of {len(results)} projects ready.")
    if failed:
        raise typer.Exit(code=1)


def _all_checks() -> list[str]:
    """Every check id a finding can have: the custom checks and each curated ruff rule
    (not the ruff runner itself, which reports under the rules' ids)."""
    custom = {c.id for c in default_checks() if not isinstance(c, RuffCheck)}
    return sorted(custom | {r.check_id for r in RULES.values()})


def _abbrev(category: Category) -> str:
    return category.value[:5]


def render_summary(summary: CorpusSummary, console: Console) -> None:
    """Per-check reach, grades per category, and the checks worth a look first."""
    total = len(summary.projects)
    rows = check_rows(summary, _all_checks())
    table = Table(title=f"Corpus scan {summary.label}: {total} projects (no AI)")
    table.add_column("Check")
    table.add_column("Projects", justify="right")
    table.add_column("Places", justify="right")
    for category in Category:
        table.add_column(_abbrev(category), justify="right")
    for row in rows:
        table.add_row(
            row.check_id,
            f"{row.projects}/{total}",
            str(row.places),
            *(str(row.by_category[c] or "") for c in Category),
        )
    console.print(table)

    grades = Table(title="Grades by category")
    grades.add_column("Category")
    letters = ["A", "B", "C", "D", "E", "-"]
    for letter in letters:
        grades.add_column(letter, justify="right")
    for category, counts in grades_by_category(summary).items():
        grades.add_row(category.value, *(str(counts[letter] or "") for letter in letters))
    console.print(grades)

    look = attention(summary, rows)
    for title, ids in (
        ("Fire in at least 80% of projects (noisy?)", look.noisy),
        ("Never fire (broken or too narrow?)", look.silent),
        ("Fire in a clean control (suspect)", look.in_clean),
    ):
        if ids:
            console.print(f"[bold]{title}:[/] {', '.join(ids)}", highlight=False)
    if summary.missing:
        console.print(
            f"[yellow]Not scanned (not fetched or at another commit):[/] "
            f"{', '.join(summary.missing)}"
        )
    errors = [f"{p.name}: {e}" for p in summary.projects for e in p.errors]
    for error in errors:
        console.print(f"[red]Check failed[/] {error}", highlight=False)
    slowest = sorted(summary.projects, key=lambda p: -p.seconds)[:3]
    console.print(
        "Slowest: " + ", ".join(f"{p.name} {p.seconds:.0f}s" for p in slowest), highlight=False
    )


@corpus_app.command("scan")
def scan(
    manifest: ManifestOption = DEFAULT_MANIFEST,
    label: Annotated[
        str, typer.Option("--label", help="Name of this run's results folder.")
    ] = __version__,
    only: Annotated[
        list[str] | None, typer.Option("--only", help="Scan only this project (repeatable).")
    ] = None,
) -> None:
    """Scan every fetched project without AI and summarise per check and category.

    Reports and summary.json go to results/<label>/ next to the manifest.
    """
    console = Console()
    try:
        loaded = load_manifest(manifest)
        out = results_dir(manifest, label)
        summary = scan_corpus(loaded, out, label, only)
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    render_summary(summary, console)
    console.print(f"Reports in {out}")


@corpus_app.command("diff")
def diff(
    before: Annotated[str, typer.Argument(help="Label (or folder) of the earlier scan.")],
    after: Annotated[str, typer.Argument(help="Label (or folder) of the later scan.")],
    manifest: ManifestOption = DEFAULT_MANIFEST,
) -> None:
    """Show which checks and grades changed between two corpus scans."""
    console = Console()

    def resolve(label: str) -> Path:
        path = Path(label)
        return path if path.exists() else results_dir(manifest, label)

    try:
        changes = diff_summaries(load_summary(resolve(before)), load_summary(resolve(after)))
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if changes.checks:
        table = Table(title=f"Checks: {before} -> {after}")
        for column in ("Check", "Projects", "Places"):
            table.add_column(column, justify="left" if column == "Check" else "right")
        for change in changes.checks:
            table.add_row(
                change.check_id,
                f"{change.projects_before} -> {change.projects_after}",
                f"{change.places_before} -> {change.places_after}",
            )
        console.print(table)
    for name, old, new in changes.grades:
        console.print(f"Grade {name}: {old} -> {new}", highlight=False)
    if changes.only_before or changes.only_after:
        console.print(
            f"Only in {before}: {', '.join(changes.only_before) or 'none'}; "
            f"only in {after}: {', '.join(changes.only_after) or 'none'}"
        )
    if not (changes.checks or changes.grades):
        console.print("No check or grade changed.")
