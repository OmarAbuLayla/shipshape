"""``shipshape corpus``: fetch and scan a private corpus of real projects."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from pydantic import TypeAdapter, ValidationError
from rich.console import Console
from rich.table import Table

from shipshape import __version__
from shipshape.checks import RULES, default_checks
from shipshape.checks.ruff import RuffCheck
from shipshape.corpus import Category, CorpusError, FetchStatus, fetch_all, load_manifest
from shipshape.corpus_label import (
    AIVerdict,
    Labeller,
    PrecisionRow,
    agreement,
    build_sample,
    extend_sample,
    import_ai_labels,
    labels_path,
    load_labels,
    load_reports,
    load_sample,
    precision_rows,
    review_queue,
    sample_path,
    save_sample,
)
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
from shipshape.mining import (
    DEPTH,
    GITHUB_QUERIES,
    TOPICS,
    candidates_path,
    load_run,
    mine_corpus,
    patient,
    run_gh,
    save_run,
    search_github,
)
from shipshape.mining_judge import (
    SPOT_CHECK,
    AIJudgement,
    Static,
    judge_sheet,
    judged_rows,
    judgements_path,
    load_judgements,
    spot_check,
    static_misses,
    store,
)
from shipshape.mining_judge import agreement as judge_agreement
from shipshape.mining_scan import (
    MINED_CACHE,
    PER_TOPIC,
    Outcome,
    cases_path,
    load_cases,
    save_cases,
    scan_case,
    select,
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


def _latest_scan(manifest: Path) -> str:
    """The label of the most recent scan next to the manifest."""
    folders = [p for p in results_dir(manifest, "x").parent.glob("*") if p.is_dir()]
    if not folders:
        raise CorpusError("no corpus scan yet; run `shipshape corpus scan` first")
    return max(
        folders,
        key=lambda p: (p / "summary.json").stat().st_mtime if (p / "summary.json").exists() else 0,
    ).name


@corpus_app.command("sample")
def sample(
    manifest: ManifestOption = DEFAULT_MANIFEST,
    scan_label: Annotated[
        str | None,
        typer.Option("--scan", help="Scan to sample from (default: the latest)."),
    ] = None,
    more: Annotated[
        str | None,
        typer.Option("--more", help="Add places of this check to an existing sample."),
    ] = None,
    count: Annotated[int, typer.Option("--count", help="How many places --more adds.")] = 30,
) -> None:
    """Draw the places to label: up to 10 per check, at most 2 per project.

    The queue is saved as sample.json next to the manifest and is never redrawn; use --more
    to add places for checks whose first result is borderline.
    """
    console = Console()
    path = sample_path(manifest)
    try:
        existing = load_sample(path)
        if more:
            if existing is None:
                raise CorpusError("no sample yet; run `shipshape corpus sample` first")
            added = extend_sample(
                existing, load_reports(results_dir(manifest, existing.scan)), more, count
            )
            save_sample(existing, path)
            console.print(f"Added {added} places of {more}; {len(existing.items)} in the queue.")
            return
        if existing is not None:
            console.print(
                f"A sample of {len(existing.items)} places from scan {existing.scan} exists "
                f"at {path}. Use --more to add places, or delete the file to start over."
            )
            return
        label = scan_label or _latest_scan(manifest)
        drawn = build_sample(label, load_reports(results_dir(manifest, label)))
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    save_sample(drawn, path)
    console.print(
        f"Sampled {len(drawn.items)} places of {len(drawn.available)} checks from scan "
        f"{drawn.scan} into {path}"
    )


def _percent(value: float | None) -> str:
    return "" if value is None else f"{value:.0%}"


def _interval(row: PrecisionRow) -> str:
    if row.low is None or row.high is None:
        return ""
    return f"{row.low:.0%}-{row.high:.0%}"


@corpus_app.command("report")
def report(manifest: ManifestOption = DEFAULT_MANIFEST) -> None:
    """Precision per check from the labels so far, with a 95% interval and a verdict.

    Verdicts: keep (precision clearly 70%+), look at (borderline: label 30 to 50 more),
    fix (below 80%), drop (below 50% even at best), more labels (fewer than 10 decided).
    ", ask" means many places were intended by the author.
    """
    console = Console()
    try:
        drawn = load_sample(sample_path(manifest))
        if drawn is None:
            raise CorpusError("no sample yet; run `shipshape corpus sample` first")
        labels = load_labels(labels_path(manifest))
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    rows = precision_rows(drawn, labels)
    table = Table(title=f"Precision from {len(labels)} labels (scan {drawn.scan})")
    for column in ("Check", "Places", "Labelled", "Real", "False", "Intended", "Unsure"):
        table.add_column(column, justify="left" if column == "Check" else "right")
    table.add_column("Precision", justify="right")
    table.add_column("95% interval", justify="right")
    table.add_column("Verdict")
    for row in rows:
        table.add_row(
            row.check_id,
            str(row.available),
            f"{row.labelled}/{row.sampled}",
            str(row.real),
            str(row.false_alarm),
            str(row.intended),
            str(row.unsure),
            _percent(row.precision),
            _interval(row),
            row.verdict,
        )
    console.print(table)
    by_ai = sum(label.labeller is Labeller.AI for label in labels.values())
    if by_ai:
        console.print(
            f"{by_ai} of {len(labels)} labels are the AI's alone; "
            f"{len(review_queue(drawn, labels))} places are queued for a person to check."
        )
    agreed = agreement(labels)
    if agreed.share is not None:
        console.print(
            f"Spot check: a person agreed with the AI on {agreed.agreed} of {agreed.compared} "
            f"places ({agreed.share:.0%})."
        )


@corpus_app.command("import")
def import_labels(
    answers: Annotated[Path, typer.Argument(help="JSON list of AI answers.")],
    manifest: ManifestOption = DEFAULT_MANIFEST,
) -> None:
    """Store an AI labeller's verdicts (index, location_id, verdict, reason) as labels.

    A person's label is never replaced; the AI verdict is kept beside it for comparison.
    """
    console = Console()
    try:
        drawn = load_sample(sample_path(manifest))
        if drawn is None:
            raise CorpusError("no sample yet; run `shipshape corpus sample` first")
        try:
            parsed = TypeAdapter(list[AIVerdict]).validate_json(answers.read_bytes())
        except (OSError, ValidationError) as exc:
            raise CorpusError(f"cannot read the answers {answers}: {exc}") from exc
        stored, skipped = import_ai_labels(labels_path(manifest), drawn, parsed, __version__)
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    console.print(f"Stored {stored} AI labels; skipped {skipped} that did not match the sample.")


@corpus_app.command("mine")
def mine(
    manifest: ManifestOption = DEFAULT_MANIFEST,
    depth: Annotated[
        int, typer.Option("--depth", help="Commits of history to look through per project.")
    ] = DEPTH,
    only: Annotated[
        list[str] | None, typer.Option("--only", help="Mine only this project (repeatable).")
    ] = None,
    include_clean: Annotated[
        bool, typer.Option("--include-clean", help="Mine the clean controls too.")
    ] = False,
    github: Annotated[
        bool,
        typer.Option("--github", help="Also search GitHub's public commits (needs `gh`)."),
    ] = False,
    per_query: Annotated[
        int, typer.Option("--per-query", help="Search results read per GitHub query.")
    ] = 100,
) -> None:
    """Find commits whose message says they fix a bug Shipshape cares about.

    Fetches each project's history (commits and trees, no file contents), searches the commit
    messages and writes the candidates to ``mining/candidates.json`` next to the manifest.
    Nothing in the projects is run.
    """
    console = Console()
    try:
        loaded = load_manifest(manifest)
        console.print(f"Mining up to {depth} commits per project; this fetches history once.")
        run = mine_corpus(loaded, depth, only, include_clean)
        if github:
            console.print(f"Searching GitHub with {len(GITHUB_QUERIES)} queries (a few minutes).")
            exclude = {p.url.removesuffix(".git") for p in loaded.projects}
            found, failed = search_github(
                gh=patient(run_gh),
                per_query=per_query,
                exclude=exclude,
                progress=lambda query, so_far: console.print(
                    f"[grey58]  {query!r} ({so_far} candidates so far)[/]", highlight=False
                ),
            )
            run.candidates.extend(found)
            run.skipped.update({f"GitHub search {q!r}": why for q, why in failed.items()})
            run.github_queries = list(GITHUB_QUERIES)
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    out = candidates_path(manifest)
    save_run(run, out)

    table = Table(title="Candidate bug fixes by topic")
    table.add_column("Topic")
    table.add_column("Commits", justify="right")
    table.add_column("From GitHub", justify="right")
    table.add_column("Projects", justify="right")
    table.add_column("Meant to be caught by")
    for topic in TOPICS:
        hits = [c for c in run.candidates if topic.name in c.topics]
        table.add_row(
            topic.name,
            str(len(hits)),
            str(sum(c.source == "github" for c in hits)),
            str(len({c.project for c in hits})),
            ", ".join(topic.checks) or "[grey58]no rule yet[/]",
        )
    console.print(table)
    commits = sum(run.searched.values())
    console.print(
        f"{len(run.candidates)} candidates ({commits} corpus commits in {len(run.searched)}"
        f" projects, plus {len(run.github_queries)} GitHub searches); written to {out}."
    )
    for name, reason in run.skipped.items():
        console.print(f"[grey58]skipped {name}: {reason}[/]", highlight=False)


OUTCOME_STYLE = {
    Outcome.CAUGHT: "green",
    Outcome.MISSED: "red",
    Outcome.STILL_FLAGGED: "yellow",
    Outcome.NO_RULE: "grey58",
    Outcome.FAILED: "grey58",
}


@corpus_app.command("mine-scan")
def mine_scan(
    manifest: ManifestOption = DEFAULT_MANIFEST,
    per_topic: Annotated[
        int, typer.Option("--per-topic", help="GitHub fixes drawn per topic (seeded).")
    ] = PER_TOPIC,
    again: Annotated[
        bool, typer.Option("--again", help="Scan cases again even if already scanned.")
    ] = False,
) -> None:
    """Scan the code just before and just after each selected fix, and compare.

    Every corpus candidate is taken, plus a seeded, balanced draw of GitHub ones. Each fix is
    fetched (code and config files only, nothing run) into the corpus cache. Results go to
    ``mining/cases.json``; cases already scanned with this engine version are kept.
    """
    console = Console()
    try:
        loaded = load_manifest(manifest)
        run = load_run(candidates_path(manifest))
        out = cases_path(manifest)
        done = {} if again else {c.key: c for c in load_cases(out)}
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    chosen = select(run, per_topic)
    cache = loaded.cache / MINED_CACHE
    cases = dict(done)
    for number, candidate in enumerate(chosen, start=1):
        old = done.get(candidate.key)
        if old and old.engine_version == __version__ and old.outcome is not Outcome.FAILED:
            continue
        case = scan_case(candidate, cache)
        cases[case.key] = case
        save_cases(list(cases.values()), out)  # after each case, so a stop loses little
        style = OUTCOME_STYLE[case.outcome]
        console.print(
            f"{number:>3}/{len(chosen)} [{style}]{case.outcome.value:>13}[/]  {case.key}"
            f"  {case.subject[:60]}",
            highlight=False,
        )
    console.print(f"{len(cases)} cases in {out}. Run `shipshape corpus mine-report` for the table.")


@corpus_app.command("mine-report")
def mine_report(manifest: ManifestOption = DEFAULT_MANIFEST) -> None:
    """How many mined fixes each topic's checks caught, counting only fixes judged real."""
    console = Console()
    try:
        cases = load_cases(cases_path(manifest))
        judgements = load_judgements(judgements_path(manifest))
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if not cases:
        console.print("No cases yet; run `shipshape corpus mine-scan` first.")
        return
    shown = [o for o in Outcome if o is not Outcome.FAILED]
    table = Table(title="Mined fixes judged real: before and after scans")
    table.add_column("Topic")
    table.add_column("Real / judged", justify="right")
    for column in shown:
        table.add_column(column.value, justify="right", style=OUTCOME_STYLE[column])
    totals = dict.fromkeys(Outcome, 0)
    real = judged = 0
    for row in judged_rows(cases, judgements):
        table.add_row(row.topic, f"{row.real}/{row.judged}", *(str(row.outcomes[o]) for o in shown))
        real, judged = real + row.real, judged + row.judged
        for outcome, count in row.outcomes.items():
            totals[outcome] += count
    table.add_row("all", f"{real}/{judged}", *(str(totals[o]) for o in shown), style="bold")
    console.print(table)
    with_rule = totals[Outcome.CAUGHT] + totals[Outcome.MISSED] + totals[Outcome.STILL_FLAGGED]
    console.print(
        f"Shipshape caught {totals[Outcome.CAUGHT]} of {with_rule} real bug fixes that have a"
        f" rule; {totals[Outcome.NO_RULE]} more real fixes have no rule yet."
        f" {len(cases) - judged} of {len(cases)} cases are not judged."
    )
    agree, compared = judge_agreement(judgements)
    if compared:
        console.print(f"A person checked {compared} AI judgements and agreed with {agree}.")
    misses = static_misses(cases, judgements)
    if misses:
        levels = list(Static)
        ideas = Table(title="Real bugs missed, by whether a static check could find them")
        ideas.add_column("Topic")
        for level in levels:
            ideas.add_column(level.value, justify="right")
        for topic in sorted({t for t, _ in misses}):
            ideas.add_row(topic, *(str(misses[(topic, lvl)]) for lvl in levels))
        console.print(ideas)


@corpus_app.command("mine-export")
def mine_export(
    out: Annotated[Path, typer.Argument(help="Folder for the judging sheets.")],
    manifest: ManifestOption = DEFAULT_MANIFEST,
    size: Annotated[int, typer.Option("--size", help="Cases per sheet.")] = 20,
    spot: Annotated[
        bool, typer.Option("--spot", help="Only the seeded spot-check sample for a person.")
    ] = False,
) -> None:
    """Write Markdown sheets with each case's commit message and diff, for judging.

    Sheets show what the commit changed, never what Shipshape found, so judges are not
    swayed by it. They contain other people's code: keep them out of git.
    """
    console = Console()
    try:
        loaded = load_manifest(manifest)
        cases = load_cases(cases_path(manifest))
        messages = {c.key: c.message for c in load_run(candidates_path(manifest)).candidates}
        if spot:
            keys = set(spot_check(load_judgements(judgements_path(manifest)), SPOT_CHECK))
            cases = [c for c in cases if c.key in keys]
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    out.mkdir(parents=True, exist_ok=True)
    cache = loaded.cache / MINED_CACHE
    for number, start in enumerate(range(0, len(cases), size), start=1):
        sheet = judge_sheet(cases[start : start + size], cache, messages)
        (out / f"sheet-{number}.md").write_text(sheet, encoding="utf-8")
    console.print(f"{len(cases)} cases in {out}.")


@corpus_app.command("mine-import")
def mine_import(
    answers: Annotated[Path, typer.Argument(help="JSON list of judgements.")],
    manifest: ManifestOption = DEFAULT_MANIFEST,
    person: Annotated[
        bool, typer.Option("--person", help="These are a person's judgements, not an AI's.")
    ] = False,
) -> None:
    """Store judgements (key, real y/n/?, static yes/maybe/no, bug, reason).

    An AI judgement never replaces a person's; a person's keeps the AI's beside it.
    """
    console = Console()
    try:
        cases = load_cases(cases_path(manifest))
        try:
            parsed = TypeAdapter(list[AIJudgement]).validate_json(answers.read_bytes())
        except (OSError, ValidationError) as exc:
            raise CorpusError(f"cannot read the judgements {answers}: {exc}") from exc
        judge = Labeller.PERSON if person else Labeller.AI
        stored, skipped = store(judgements_path(manifest), parsed, cases, judge)
    except CorpusError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    console.print(f"Stored {stored} judgements; skipped {skipped}.")
