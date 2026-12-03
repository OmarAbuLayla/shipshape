"""Labelling corpus findings from the web app (only when a local corpus sample exists).

The corpus lives in the repository's git-ignored ``local/corpus`` folder; without a manifest
and a sample there, :func:`corpus_status` says so and the other routes answer 404, so the
public app shows nothing of this.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from shipshape import __version__ as engine_version
from shipshape.corpus import CorpusError, load_manifest
from shipshape.corpus_label import (
    Label,
    Labeller,
    Sample,
    Verdict,
    code_context,
    labels_path,
    load_labels,
    load_sample,
    precision_rows,
    review_queue,
    sample_path,
    save_label,
)


def default_manifest(repo_root: Path) -> Path:
    """``SHIPSHAPE_CORPUS_MANIFEST`` or ``local/corpus/manifest.yaml`` in the repository."""
    override = os.environ.get("SHIPSHAPE_CORPUS_MANIFEST")
    return Path(override) if override else repo_root / "local" / "corpus" / "manifest.yaml"


class CheckProgress(BaseModel):
    """Labelling progress and the current verdict for one check."""

    check_id: str
    sampled: int
    labelled: int
    precision: float | None
    verdict: str


class CorpusStatus(BaseModel):
    """Whether labelling is available, and how far it has got."""

    available: bool
    scan: str = ""
    total: int = 0
    labelled: int = 0
    next_index: int | None = None  # where to go next; None when nothing is left
    checks: list[CheckProgress] = Field(default_factory=list)
    # After AI labelling: the places a person should check, and how many they have.
    review: list[int] = Field(default_factory=list)
    reviewed: int = 0


class ContextLine(BaseModel):
    """One numbered line of code."""

    number: int
    text: str


class LabelIn(BaseModel):
    """A verdict on the place at ``index``."""

    index: int = Field(ge=0)
    verdict: Verdict
    note: str = Field(default="", max_length=500)


class CorpusItem(BaseModel):
    """One place to label, with the code around it and any label it already has."""

    index: int
    total: int
    project: str
    category: str
    check_id: str
    title: str
    message: str
    evidence: str
    path: str
    cell: int | None
    start_line: int | None
    lines: list[ContextLine]
    verdict: Verdict | None = None
    note: str = ""
    labeller: Labeller | None = None
    ai_verdict: Verdict | None = None
    ai_reason: str = ""


def corpus_router(manifest_path: Path) -> APIRouter:
    """Routes under ``/api/corpus`` for the sample next to ``manifest_path``."""
    router = APIRouter(prefix="/api/corpus")

    def sample_or_404() -> Sample:
        try:
            sample = load_sample(sample_path(manifest_path)) if manifest_path.exists() else None
        except CorpusError as exc:
            raise HTTPException(500, str(exc)) from exc
        if sample is None:
            raise HTTPException(404, "No corpus sample on this machine.")
        return sample

    def labels() -> dict[str, Label]:
        try:
            return load_labels(labels_path(manifest_path))
        except CorpusError as exc:
            raise HTTPException(500, str(exc)) from exc

    def status(sample: Sample) -> CorpusStatus:
        current = labels()
        keys = [item.key for item in sample.items]
        rows = precision_rows(sample, {k: v for k, v in current.items() if k in set(keys)})
        review = review_queue(sample, current)

        def by_person(index: int) -> bool:
            label = current.get(keys[index])
            return label is not None and label.labeller is Labeller.PERSON

        # With AI labels, a person goes through the review queue; otherwise through all.
        todo = (
            [i for i in review if not by_person(i)]
            if review
            else [i for i, k in enumerate(keys) if k not in current]
        )
        return CorpusStatus(
            available=True,
            scan=sample.scan,
            total=len(keys),
            labelled=sum(k in current for k in keys),
            next_index=todo[0] if todo else None,
            review=review,
            reviewed=sum(by_person(i) for i in review),
            checks=[
                CheckProgress(
                    check_id=r.check_id,
                    sampled=r.sampled,
                    labelled=r.labelled,
                    precision=r.precision,
                    verdict=r.verdict,
                )
                for r in rows
            ],
        )

    @router.get("")
    def corpus_status() -> CorpusStatus:
        """Labelling progress, or ``available: false`` when there is no local sample."""
        try:
            return status(sample_or_404())
        except HTTPException as exc:
            if exc.status_code == 404:
                return CorpusStatus(available=False)
            raise

    @router.get("/items/{index}")
    def corpus_item(index: int) -> CorpusItem:
        """The place at ``index`` in the queue, with about 15 lines of code around it."""
        sample = sample_or_404()
        if not 0 <= index < len(sample.items):
            raise HTTPException(404, "No such place in the sample.")
        item = sample.items[index]
        try:
            manifest = load_manifest(manifest_path)
        except CorpusError as exc:
            raise HTTPException(500, str(exc)) from exc
        project = next((p for p in manifest.projects if p.name == item.project), None)
        context = code_context(manifest.cache / item.project, item)
        label = labels().get(item.key)
        return CorpusItem(
            index=index,
            total=len(sample.items),
            project=item.project,
            category=project.category.value if project else "",
            check_id=item.check_id,
            title=item.title,
            message=item.message,
            evidence=item.evidence,
            path=item.path,
            cell=item.cell,
            start_line=item.start_line,
            lines=[ContextLine(number=n, text=t) for n, t in context.lines],
            verdict=label.verdict if label else None,
            note=label.note if label else "",
            labeller=label.labeller if label else None,
            ai_verdict=label.ai_verdict if label else None,
            ai_reason=label.ai_reason if label else "",
        )

    @router.put("/labels")
    def put_label(body: LabelIn) -> CorpusStatus:
        """Save (or replace) the verdict on one place; returns the new progress."""
        sample = sample_or_404()
        if body.index >= len(sample.items):
            raise HTTPException(404, "No such place in the sample.")
        item = sample.items[body.index]
        save_label(
            labels_path(manifest_path),
            Label(
                project=item.project,
                check_id=item.check_id,
                location_id=item.location_id,
                verdict=body.verdict,
                note=body.note.strip(),
                engine_version=engine_version,
            ),
        )
        return status(sample)

    return router
