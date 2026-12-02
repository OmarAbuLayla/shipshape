"""Stable location ids: same problem, same id across scans; fixes can name exact places."""

from __future__ import annotations

import json

import pytest

from shipshape import assist
from shipshape.analyzer import analyze_project
from shipshape.fingerprints import normalise
from shipshape.models import Report

from .conftest import MakeProject

PATHS = (
    "import pandas as pd\n"
    "\n"
    'a = pd.read_csv("C:/Users/me/data/a.csv")\n'
    'b = pd.read_csv("C:/Users/me/data/b.csv")\n'
)
CHECK = "repro.hardcoded-path"


def _ids(project_files: dict[str, str], make_project: MakeProject) -> dict[int, str]:
    """{line: id} of the hard-coded-path places."""
    report = analyze_project(make_project(project_files))
    finding = next(f for f in report.findings if f.check_id == CHECK)
    return {loc.start_line or 0: loc.id for loc in finding.locations}


def test_normalise_drops_comments_and_extra_spaces_but_not_strings() -> None:
    assert normalise("    x  =   1   # set x") == "x = 1"
    assert normalise('url = "http://a#b"  # note') == 'url = "http://a#b"'
    assert normalise("open(  # unfinished") == "open("


def test_every_location_gets_an_id(make_project: MakeProject) -> None:
    report = analyze_project(make_project({"m.py": PATHS}))
    assert report.schema_version == "0.8"
    ids = [loc.id for f in report.findings for loc in f.locations]
    assert ids and all(len(i) == 10 for i in ids)
    assert len(ids) == len(set(ids))


def test_ids_survive_code_added_above_and_comments(make_project: MakeProject) -> None:
    before = _ids({"m.py": PATHS}, make_project)
    moved = PATHS.replace("\n\n", "\n\nSEED = 1\nTHRESHOLD = 0.5\n\n").replace(
        '"C:/Users/me/data/a.csv")', '"C:/Users/me/data/a.csv")  # raw export'
    )
    after = _ids({"m.py": moved}, make_project)
    assert sorted(before.values()) == sorted(after.values())
    assert set(after) == {6, 7}  # the lines moved, the ids did not


def test_id_changes_when_the_flagged_code_changes(make_project: MakeProject) -> None:
    before = _ids({"m.py": PATHS}, make_project)
    changed = _ids({"m.py": PATHS.replace("a.csv", "a2.csv")}, make_project)
    assert changed[3] != before[3]
    assert changed[4] == before[4]


def test_identical_lines_get_different_ids(make_project: MakeProject) -> None:
    same = "import pandas as pd\n" + 'x = pd.read_csv("C:/Users/me/x.csv")\n' * 2
    ids = _ids({"m.py": same}, make_project)
    assert len(set(ids.values())) == 2


def _notebook(cells: list[str]) -> str:
    return json.dumps(
        {
            "cells": [
                {"cell_type": "code", "source": source, "metadata": {}, "outputs": []}
                for source in cells
            ],
            "metadata": {},
            "nbformat": 4,
            "nbformat_minor": 5,
        }
    )


def test_notebook_ids_survive_moving_a_cell(make_project: MakeProject) -> None:
    load = 'import pandas as pd\ndf = pd.read_csv("C:/Users/me/data/a.csv")\n'
    other = "total = 1 + 2\nprint(total)\n"

    def ids(cells: list[str]) -> set[str]:
        report = analyze_project(make_project({"nb.ipynb": _notebook(cells)}))
        finding = next(f for f in report.findings if f.check_id == CHECK)
        return {loc.id for loc in finding.locations}

    assert ids([load, other]) == ids([other, load])


def test_reports_saved_before_ids_still_load() -> None:
    old = {
        "schema_version": "0.7",
        "engine_version": "0.8.1",
        "project_name": "old",
        "findings": [
            {
                "check_id": CHECK,
                "title": "t",
                "severity": "major",
                "dimension": "reproducibility",
                "concept": "c",
                "message": "m",
                "locations": [{"path": "m.py", "start_line": 3}],
            }
        ],
    }
    report = Report.model_validate(old)
    assert report.findings[0].locations[0].id == ""


def test_scan_text_shows_ids(make_project: MakeProject) -> None:
    project = make_project({"m.py": PATHS})
    ids = _ids({"m.py": PATHS}, make_project)
    text = assist.scan(str(project.root))
    assert f"m.py:3 #{ids[3]}" in text


def _fix_line_three() -> list[assist.ProposedEdit]:
    return [
        assist.ProposedEdit(
            path="m.py",
            search='a = pd.read_csv("C:/Users/me/data/a.csv")',
            replace='a = pd.read_csv(DATA_DIR / "a.csv")',
        ),
        assist.ProposedEdit(
            path="m.py",
            search="import pandas as pd\n",
            replace=(
                "import os\nfrom pathlib import Path\n\nimport pandas as pd\n\n"
                'DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))\n'
            ),
        ),
    ]


def test_naming_the_fixed_place_passes(make_project: MakeProject) -> None:
    project = make_project({"m.py": PATHS})
    ids = _ids({"m.py": PATHS}, make_project)
    message = assist.verify_edits(str(project.root), CHECK, _fix_line_three(), [ids[3]])
    assert message.startswith("PASSED")


def test_naming_a_place_the_fix_leaves_is_rejected(make_project: MakeProject) -> None:
    project = make_project({"m.py": PATHS})
    ids = _ids({"m.py": PATHS}, make_project)
    with pytest.raises(assist.FixRejectedError, match=f"places you named: m.py:4 #{ids[4]}"):
        assist.verify_edits(str(project.root), CHECK, _fix_line_three(), [ids[3], ids[4]])


def test_an_unknown_id_lists_the_current_places(make_project: MakeProject) -> None:
    project = make_project({"m.py": PATHS})
    ids = _ids({"m.py": PATHS}, make_project)
    with pytest.raises(assist.AssistError, match=f"#nope is not a current place.*#{ids[3]}"):
        assist.verify_edits(str(project.root), CHECK, _fix_line_three(), ["#nope"])


def test_an_id_in_a_file_the_edits_leave_alone_is_rejected(make_project: MakeProject) -> None:
    files = {"m.py": PATHS, "other.py": 'p = open("C:/Users/me/data/c.csv")\n'}
    project = make_project(files)
    report = analyze_project(project)
    finding = next(f for f in report.findings if f.check_id == CHECK)
    elsewhere = next(loc.id for loc in finding.locations if loc.path == "other.py")
    with pytest.raises(assist.FixRejectedError, match=r"the edits do not change other.py"):
        assist.verify_edits(str(project.root), CHECK, _fix_line_three(), [elsewhere])
