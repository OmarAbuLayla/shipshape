"""``shipshape corpus``: fetch and scan a private corpus of real projects."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from shipshape.corpus import CorpusError, FetchStatus, fetch_all, load_manifest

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
