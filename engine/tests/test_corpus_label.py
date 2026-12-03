"""Sampling corpus findings, storing labels, showing code context and the precision table."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from shipshape.corpus import CorpusError
from shipshape.corpus_label import (
    Label,
    Sample,
    SampleItem,
    Verdict,
    build_sample,
    code_context,
    extend_sample,
    load_labels,
    load_reports,
    next_unlabelled,
    precision_rows,
    save_label,
    wilson,
)
from shipshape.models import Dimension, Finding, Location, Report, Severity

LEAK = "correctness.grouped-split-leakage"
UNUSED = "lint.unused-import"


def _finding(check_id: str, *places: tuple[str, int]) -> Finding:
    return Finding(
        check_id=check_id,
        title="t",
        severity=Severity.MINOR,
        dimension=Dimension.CORRECTNESS,
        concept="c",
        message="m",
        locations=[Location(path=p, start_line=n, id=f"{p}-{n}") for p, n in places],
    )


def _reports() -> dict[str, Report]:
    """Project "big" has 20 unused imports; three small projects have 1 each, plus a leak."""
    reports = {
        "big": Report(
            engine_version="0",
            project_name="big",
            findings=[_finding(UNUSED, *((f"m{i}.py", 1) for i in range(20)))],
        )
    }
    for name in ("a", "b", "c"):
        reports[name] = Report(
            engine_version="0",
            project_name=name,
            findings=[_finding(UNUSED, ("x.py", 1)), _finding(LEAK, ("x.py", 5))],
        )
    return reports


def test_sample_caps_each_project_and_puts_priority_checks_first() -> None:
    sample = build_sample("v1", _reports())

    assert sample.items[0].check_id == LEAK
    unused = [i for i in sample.items if i.check_id == UNUSED]
    assert len(unused) == 5  # 2 from "big" + 1 from each small project
    assert sum(i.project == "big" for i in unused) == 2
    assert sample.available == {LEAK: 3, UNUSED: 23}
    assert build_sample("v1", _reports()) == sample  # the same queue every time


def test_extend_adds_new_places_only() -> None:
    sample = build_sample("v1", _reports())
    before = {i.key for i in sample.items}

    added = extend_sample(sample, _reports(), UNUSED, 30)

    assert added == 18  # the 23 places minus the 5 already drawn
    assert len({i.key for i in sample.items}) == len(sample.items)
    assert before < {i.key for i in sample.items}
    with pytest.raises(CorpusError):
        extend_sample(sample, _reports(), "lint.star-import", 5)


def test_labels_are_replaced_by_key_and_kept_sorted(tmp_path: Path) -> None:
    path = tmp_path / "labels.yaml"
    first = Label(project="b", check_id=LEAK, location_id="x", verdict=Verdict.UNSURE)
    save_label(path, first)
    save_label(path, Label(project="a", check_id=LEAK, location_id="x", verdict=Verdict.REAL))
    save_label(path, first.model_copy(update={"verdict": Verdict.FALSE_ALARM, "note": "ok"}))

    labels = load_labels(path)

    assert [label.verdict for label in labels.values()] == [Verdict.REAL, Verdict.FALSE_ALARM]
    assert labels[first.key].note == "ok" and labels[first.key].labelled_on
    sample = Sample(scan="v1", items=[_item("a"), _item("b"), _item("c")])
    assert next_unlabelled(sample, labels) == _item("c")


def _item(
    project: str, path: str = "x", line: int | None = 1, cell: int | None = None
) -> SampleItem:
    return SampleItem(
        project=project,
        check_id=LEAK,
        location_id="x",
        path=path,
        start_line=line,
        cell=cell,
        title="t",
        message="m",
    )


def test_context_numbers_lines_like_the_report(tmp_path: Path) -> None:
    (tmp_path / "s.py").write_text("".join(f"line{n}\n" for n in range(1, 31)), encoding="utf-8")
    cells = [
        {"cell_type": "code", "source": "a = 1\nb = 2\n", "outputs": []},
        {"cell_type": "code", "source": "c = 3\nd = 4\ne = 5\n", "outputs": []},
    ]
    (tmp_path / "n.ipynb").write_text(json.dumps({"cells": cells}), encoding="utf-8")

    script = code_context(tmp_path, _item("p", "s.py", 20), radius=2)
    cell = code_context(tmp_path, _item("p", "n.ipynb", 2, cell=2), radius=5)

    assert script.lines == [(n, f"line{n}") for n in range(18, 23)] and script.highlight == 20
    assert cell.lines == [(1, "c = 3"), (2, "d = 4"), (3, "e = 5")]
    assert code_context(tmp_path, _item("p", "../outside.py", 1)).lines == []
    assert code_context(tmp_path, _item("p", ".", None)).lines == []


def test_wilson_interval_is_honest_with_ten_labels() -> None:
    low, high = wilson(10, 10)
    assert 0.7 < low < 0.75 and high == pytest.approx(1.0)
    low, high = wilson(8, 10)
    assert low < 0.5 < 0.9 < high


def _labels(check_id: str, **verdicts: int) -> dict[str, Label]:
    labels = {}
    for verdict, count in verdicts.items():
        for n in range(count):
            label = Label(
                project="p",
                check_id=check_id,
                location_id=f"{verdict}{n}",
                verdict=Verdict[verdict.upper()],
            )
            labels[label.key] = label
    return labels


@pytest.mark.parametrize(
    ("real", "false_alarm", "intended", "verdict"),
    [
        (10, 0, 0, "keep"),
        (8, 2, 0, "look at"),
        (5, 5, 0, "fix"),
        (1, 9, 0, "drop"),
        (5, 0, 0, "more labels"),
        (10, 0, 5, "keep, ask"),
    ],
)
def test_verdicts(real: int, false_alarm: int, intended: int, verdict: str) -> None:
    sample = Sample(scan="v1", available={LEAK: 100})
    labels = _labels(LEAK, real=real, false_alarm=false_alarm, intended=intended)

    (row,) = precision_rows(sample, labels)

    assert row.verdict == verdict
    assert row.labelled == real + false_alarm + intended


def test_rare_checks_need_only_the_places_they_have() -> None:
    sample = Sample(scan="v1", available={LEAK: 3})

    (row,) = precision_rows(sample, _labels(LEAK, real=3))

    assert row.verdict != "more labels" and row.precision == 1.0


def test_load_reports_skips_the_summary(tmp_path: Path) -> None:
    with pytest.raises(CorpusError):
        load_reports(tmp_path)
    (tmp_path / "summary.json").write_text("{}", encoding="utf-8")
    (tmp_path / "a.json").write_text(_reports()["a"].model_dump_json(), encoding="utf-8")

    assert list(load_reports(tmp_path)) == ["a"]


def test_ai_labels_never_replace_a_person_and_are_kept_for_comparison(tmp_path: Path) -> None:
    from shipshape.corpus_label import AIVerdict, Labeller, agreement, import_ai_labels

    path = tmp_path / "labels.yaml"
    sample = Sample(scan="v1", items=[_item("a"), _item("b"), _item("c")])
    save_label(path, Label(project="a", check_id=LEAK, location_id="x", verdict=Verdict.REAL))
    answers = [
        AIVerdict(index=0, location_id="x", verdict=Verdict.FALSE_ALARM, reason="r0"),
        AIVerdict(index=1, location_id="x", verdict=Verdict.INTENDED, reason=" r1 "),
        AIVerdict(index=2, location_id="wrong", verdict=Verdict.REAL),
        AIVerdict(index=9, location_id="x", verdict=Verdict.REAL),
    ]

    assert import_ai_labels(path, sample, answers, "0") == (2, 2)

    labels = load_labels(path)
    a, b = labels[_item("a").key], labels[_item("b").key]
    assert (a.labeller, a.verdict, a.ai_verdict) == (
        Labeller.PERSON,
        Verdict.REAL,
        Verdict.FALSE_ALARM,
    )
    assert (b.labeller, b.verdict, b.ai_reason) == (Labeller.AI, Verdict.INTENDED, "r1")
    save_label(path, Label(project="b", check_id=LEAK, location_id="x", verdict=Verdict.INTENDED))
    labels = load_labels(path)
    assert labels[_item("b").key].ai_reason == "r1"  # a person's label keeps the AI's
    assert agreement(labels).compared == 2 and agreement(labels).agreed == 1


def test_review_queue_has_every_doubt_and_a_spot_check_of_real_ones() -> None:
    from shipshape.corpus_label import SPOT_CHECK, Labeller, review_queue

    items = [_item(f"p{n}") for n in range(40)]
    labels = {}
    for n, item in enumerate(items):
        verdict = Verdict.FALSE_ALARM if n % 10 == 0 else Verdict.REAL
        labels[item.key] = Label(
            project=item.project,
            check_id=LEAK,
            location_id="x",
            verdict=verdict,
            labeller=Labeller.AI,
            ai_verdict=verdict,
        )

    queue = review_queue(Sample(scan="v1", items=items), labels)

    assert {0, 10, 20, 30} <= set(queue)
    assert len(queue) == 4 + SPOT_CHECK and queue == sorted(queue)  # fewer doubts than the cap
    assert review_queue(Sample(scan="v1", items=items), labels) == queue
