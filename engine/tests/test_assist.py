"""Shipshape as tools for a coding assistant: scan text, fix gates, lessons, map, MCP server."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from shipshape import assist
from shipshape.mcp_server import server

from .conftest import MakeProject

LINT = "def collect(item, bucket=[]):\n    bucket.append(item)\n    return bucket\n"
FIXED = (
    "def collect(item, bucket=None):\n"
    "    if bucket is None:\n"
    "        bucket = []\n"
    "    bucket.append(item)\n"
    "    return bucket\n"
)


def _call(tool: str, arguments: dict[str, object]) -> str:
    result = asyncio.run(server.call_tool(tool, arguments))
    return "".join(getattr(block, "text", "") for block in getattr(result, "content", []))


def test_scan_lists_findings_with_check_ids_and_lessons(make_project: MakeProject) -> None:
    project = make_project({"lib.py": LINT})
    text = assist.scan(str(project.root))
    assert "grade" in text
    assert "(lint.mutable-default)" in text
    assert "lib.py:1" in text
    assert "lesson: mutable-defaults" in text


def test_scan_caps_the_number_of_findings(make_project: MakeProject) -> None:
    project = make_project({"lib.py": LINT + "import os\n", "b.py": "import sys\n"})
    text = assist.scan(str(project.root), max_findings=1)
    assert "more findings not shown" in text


def test_scan_rejects_a_missing_folder(tmp_path: Path) -> None:
    with pytest.raises(assist.AssistError, match="not a folder"):
        assist.scan(str(tmp_path / "nope"))


def test_verify_passes_a_real_fix_and_changes_nothing(make_project: MakeProject) -> None:
    project = make_project({"pkg/lib.py": LINT})
    edits = [assist.ProposedEdit(path="pkg\\lib.py", search=LINT, replace=FIXED)]
    message = assist.verify_edits(str(project.root), "lint.mutable-default", edits)
    assert message.startswith("PASSED")
    assert (project.root / "pkg" / "lib.py").read_text(encoding="utf-8") == LINT


def test_verify_rejects_a_fix_that_leaves_the_problem(make_project: MakeProject) -> None:
    project = make_project({"lib.py": LINT})
    edits = [
        assist.ProposedEdit(path="lib.py", search="return bucket", replace="return list(bucket)")
    ]
    with pytest.raises(assist.FixRejectedError, match="still reported"):
        assist.verify_edits(str(project.root), "lint.mutable-default", edits)


def test_verify_rejects_broken_code_and_unknown_search(make_project: MakeProject) -> None:
    project = make_project({"lib.py": LINT})
    broken = [assist.ProposedEdit(path="lib.py", search=LINT, replace="def collect(:\n")]
    with pytest.raises(assist.FixRejectedError, match="no longer parses"):
        assist.verify_edits(str(project.root), "lint.mutable-default", broken)
    missing = [assist.ProposedEdit(path="lib.py", search="not there", replace="x")]
    with pytest.raises(assist.FixRejectedError, match="does not appear"):
        assist.verify_edits(str(project.root), "lint.mutable-default", missing)


def test_scan_filters_only_change_what_is_shown(make_project: MakeProject) -> None:
    files = {"lib.py": LINT, "tools/paths.py": 'DATA = "/home/alice/data.csv"\n'}
    root = str(make_project(files).root)
    full = assist.scan(root)
    grade = full.splitlines()[0]
    assert "engine " in grade and "scoring 1" in grade

    by_check = assist.scan(root, check_ids=["repro.hardcoded-path"])
    assert by_check.splitlines()[0] == grade
    assert "FILTERED: showing 1 finding" in by_check
    assert "(repro.hardcoded-path)" in by_check and "(lint.mutable-default)" not in by_check

    compact = assist.scan(root, paths=["tools"], compact=True)
    places = [line for line in compact.splitlines() if line.startswith("tools/")]
    assert len(places) == 1 and places[0].endswith("repro.hardcoded-path [major]")
    assert "#" in places[0]
    with pytest.raises(assist.AssistError, match="Unknown check id"):
        assist.scan(root, check_ids=["repro.no-such-check"])


def test_reports_say_what_could_not_be_checked(make_project: MakeProject) -> None:
    from shipshape.analyzer import analyze_project
    from shipshape.export import describe_limits, to_markdown

    notebook = '{"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}'
    files = {"lib.py": LINT, "broken.py": "def (:\n", "explore.ipynb": notebook}
    project = make_project(files)
    limits = describe_limits(analyze_project(project))
    assert limits[0].startswith("Not analysed: `broken.py`: does not parse")
    assert "1 notebook was checked as code only" in limits[1]
    assert len(limits) == 2
    assert "**What Shipshape couldn't check**" in to_markdown(analyze_project(project))
    assert "WHAT SHIPSHAPE COULDN'T CHECK" in assist.scan(str(project.root))


def test_rejections_say_what_to_do_next(make_project: MakeProject) -> None:
    project = make_project(
        {"lib.py": LINT + "\n\n" + LINT.replace("collect", "gather"), "b.py": "X = 1\n"}
    )
    twice = [assist.ProposedEdit(path="lib.py", search="return bucket", replace="return 1")]
    with pytest.raises(assist.FixRejectedError, match=r"2 times in lib.py \(lines 3, 8\)"):
        assist.verify_edits(str(project.root), "lint.mutable-default", twice)
    elsewhere = [assist.ProposedEdit(path="b.py", search="X = 1", replace="X = 2")]
    with pytest.raises(assist.FixRejectedError, match=r"It is reported at lib.py:1"):
        assist.verify_edits(str(project.root), "lint.mutable-default", elsewhere)


def test_verify_asks_for_a_new_scan_when_the_finding_is_gone(make_project: MakeProject) -> None:
    project = make_project({"lib.py": FIXED})
    with pytest.raises(assist.AssistError, match="scan again"):
        assist.verify_edits(str(project.root), "lint.mutable-default", [])


def test_lesson_by_check_id_and_listing() -> None:
    assert assist.lesson("lint.mutable-default").startswith("# Mutable default arguments")
    listing = assist.lesson("")
    assert "data-leakage" in listing
    assert assist.lesson("no-such-thing").startswith("No lesson matches")


def test_map_goes_to_the_given_file_not_the_project(
    make_project: MakeProject, tmp_path_factory: pytest.TempPathFactory
) -> None:
    project = make_project({"lib.py": LINT})
    output = tmp_path_factory.mktemp("out") / "map.html"
    written = assist.write_map(str(project.root), str(output))
    assert written == output.resolve()
    assert "<html" in output.read_text(encoding="utf-8").lower()
    assert not list(project.root.glob("*.html"))


def test_server_offers_the_four_tools() -> None:
    names = {tool.name for tool in asyncio.run(server.list_tools())}
    assert names == {"scan", "verify_fix", "lesson", "map"}


def test_server_reports_rejections_as_text_and_bad_paths_as_errors(
    make_project: MakeProject,
) -> None:
    project = make_project({"lib.py": LINT})
    edit = {"path": "lib.py", "search": "return bucket", "replace": "return list(bucket)"}
    text = _call(
        "verify_fix",
        {"path": str(project.root), "check_id": "lint.mutable-default", "edits": [edit]},
    )
    assert text.startswith("REJECTED")
    with pytest.raises(ToolError, match="not a folder"):
        _call("scan", {"path": str(project.root / "missing")})


def test_line_edits_replace_whole_lines_without_quoting_them(make_project: MakeProject) -> None:
    project = make_project({"lib.py": LINT})
    edits = [
        assist.ProposedEdit(
            path="lib.py",
            line=1,
            replace="def collect(item, bucket=None):\n    bucket = bucket or []",
        )
    ]
    message = assist.verify_edits(str(project.root), "lint.mutable-default", edits)
    assert message.startswith("PASSED")


def test_line_edits_outside_the_file_are_refused(make_project: MakeProject) -> None:
    project = make_project({"lib.py": LINT})
    edits = [assist.ProposedEdit(path="lib.py", line=2, end_line=9, replace="x")]
    with pytest.raises(assist.AssistError, match="outside"):
        assist.verify_edits(str(project.root), "lint.mutable-default", edits)
    both = [assist.ProposedEdit(path="lib.py", line=1, search="def", replace="x")]
    with pytest.raises(assist.AssistError, match="not both"):
        assist.verify_edits(str(project.root), "lint.mutable-default", both)


def test_passed_names_places_left_in_other_files(make_project: MakeProject) -> None:
    project = make_project({"a.py": LINT, "copy/b.py": LINT})
    edits = [assist.ProposedEdit(path="a.py", search=LINT, replace=FIXED)]
    message = assist.verify_edits(str(project.root), "lint.mutable-default", edits)
    assert "still reported elsewhere" in message
    assert "copy/b.py:1" in message


def test_scan_explains_scores_and_notebook_cells(make_project: MakeProject) -> None:
    project = make_project({"lib.py": LINT})
    text = assist.scan(str(project.root))
    assert "1 major -15" in text
    assert "How the grade works" in text
    assert "counts code cells only" in text


def test_growing_past_a_size_threshold_does_not_block_a_fix(make_project: MakeProject) -> None:
    padding = "".join(f"VALUE_{i} = {i}\n" for i in range(7))
    paths = 'DATA = "/home/alice/data/raw.csv"\nOUT = "/home/alice/out"\n'
    project = make_project(
        {
            "settings.py": paths,
            "lib.py": padding + "def f():\n    return 1\n" * 1,
            "tests/test_lib.py": "import lib\n\n\ndef test_f():\n    assert lib.f() == 1\n",
        }
    )
    fixed = (
        "import os\n\n"
        'DATA = os.environ.get("DATA", "data/raw.csv")\n'
        'OUT = os.environ.get("OUT", "out")\n' + padding
    )
    edits = [assist.ProposedEdit(path="settings.py", search=paths, replace=fixed)]
    message = assist.verify_edits(str(project.root), "repro.hardcoded-path", edits)
    assert message.startswith("PASSED")
