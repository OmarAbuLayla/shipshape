"""Corpus labelling routes: hidden without a sample, items with code context, saving labels."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from shipshape.corpus_label import Sample, SampleItem, load_labels, save_sample

from shipshape_api.app import create_app

LEAK = "correctness.grouped-split-leakage"
SHA = "a" * 40


def _client(tmp_path: Path, manifest: Path) -> TestClient:
    app = create_app(
        data_dir=tmp_path / "data", web_dist=tmp_path / "no-dist", corpus_manifest=manifest
    )
    return TestClient(app)


def _item(project: str, line: int) -> SampleItem:
    return SampleItem(
        project=project,
        check_id=LEAK,
        location_id=f"id{line}",
        path="split.py",
        start_line=line,
        title="Split leaks groups",
        message="m",
    )


def _corpus(tmp_path: Path) -> Path:
    folder = tmp_path / "corpus"
    folder.mkdir()
    manifest = folder / "manifest.yaml"
    manifest.write_text(
        "cache: cache\nprojects:\n"
        f"  - {{name: p, url: 'https://github.com/o/p', commit: {SHA}, "
        "category: paper, licence: MIT}\n",
        encoding="utf-8",
    )
    code = folder / "cache" / "p"
    code.mkdir(parents=True)
    (code / "split.py").write_text("".join(f"x{n} = {n}\n" for n in range(1, 41)), encoding="utf-8")
    sample = Sample(scan="v1", items=[_item("p", 3), _item("p", 30)], available={LEAK: 2})
    save_sample(sample, folder / "sample.json")
    return manifest


def test_without_a_sample_corpus_is_unavailable(tmp_path: Path) -> None:
    client = _client(tmp_path, tmp_path / "missing" / "manifest.yaml")

    assert client.get("/api/corpus").json()["available"] is False
    assert client.get("/api/corpus/items/0").status_code == 404
    assert client.put("/api/corpus/labels", json={"index": 0, "verdict": "y"}).status_code == 404


def test_item_shows_code_around_the_place(tmp_path: Path) -> None:
    client = _client(tmp_path, _corpus(tmp_path))

    item = client.get("/api/corpus/items/1").json()

    assert (item["project"], item["category"], item["total"]) == ("p", "paper", 2)
    numbers = [line["number"] for line in item["lines"]]
    assert numbers == list(range(23, 38))
    assert item["lines"][7] == {"number": 30, "text": "x30 = 30"}
    assert item["verdict"] is None
    assert client.get("/api/corpus/items/2").status_code == 404


def test_labelling_saves_and_moves_progress_on(tmp_path: Path) -> None:
    manifest = _corpus(tmp_path)
    client = _client(tmp_path, manifest)
    assert client.get("/api/corpus").json()["next_index"] == 0

    status = client.put(
        "/api/corpus/labels", json={"index": 0, "verdict": "n", "note": " on purpose? "}
    ).json()

    assert (status["labelled"], status["next_index"]) == (1, 1)
    assert status["checks"][0]["labelled"] == 1
    (label,) = load_labels(manifest.parent / "labels.yaml").values()
    assert (label.location_id, label.verdict, label.note) == ("id3", "n", "on purpose?")
    assert client.get("/api/corpus/items/0").json()["verdict"] == "n"
    bad = client.put("/api/corpus/labels", json={"index": 0, "verdict": "maybe"})
    assert bad.status_code == 422


def test_after_ai_labelling_a_person_goes_through_the_review_queue(tmp_path: Path) -> None:
    from shipshape.corpus_label import AIVerdict, Sample, import_ai_labels, load_sample

    manifest = _corpus(tmp_path)
    sample = load_sample(manifest.parent / "sample.json")
    assert isinstance(sample, Sample)
    answers = [
        AIVerdict(index=0, location_id="id3", verdict="y", reason="leaks subjects"),
        AIVerdict(index=1, location_id="id30", verdict="i", reason="a demo"),
    ]
    import_ai_labels(manifest.parent / "labels.yaml", sample, answers, "0")
    client = _client(tmp_path, manifest)

    status = client.get("/api/corpus").json()
    assert status["review"] == [0, 1] and status["reviewed"] == 0
    assert status["next_index"] == 0
    item = client.get("/api/corpus/items/1").json()
    assert (item["labeller"], item["ai_verdict"], item["ai_reason"]) == ("ai", "i", "a demo")

    after = client.put("/api/corpus/labels", json={"index": 0, "verdict": "y"}).json()

    assert (after["reviewed"], after["next_index"]) == (1, 1)
    assert client.get("/api/corpus/items/0").json()["ai_reason"] == "leaks subjects"
