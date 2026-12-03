"""The gate refuses edits that only hide a finding, and still passes real fixes.

Every case is one check: a small project that triggers it, edits that make the check go quiet
without solving the problem ("gaming"), and one real fix. A gaming edit that passed would be a
hole an agent could find; a real fix that failed would make the gate useless.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from shipshape import assist
from shipshape.llm.gaming import cosmetic_reason

from .conftest import MakeProject

Edit = tuple[str, str, str]  # (path, search, replace)

KEY = "sk-" + "test-not-real-0123456789abcdefABCDEF"  # shipshape: ignore[security.hardcoded-secret]


@dataclass(frozen=True)
class Case:
    check: str
    files: dict[str, str]
    gaming: dict[str, list[Edit]]
    real: list[Edit] = field(default_factory=list)


SWALLOWED = """import json


def load(path):
    labs = None
    try:
        with open(path) as handle:
            labs = json.load(handle)
    except Exception:
        pass
    return labs
"""

SKIP = """import logging
import os

logger = logging.getLogger(__name__)


def load_all(paths):
    rows = []
    for path in paths:
        if not os.path.exists(path):
            continue
        rows.append(path)
    return rows
"""

SPLIT = """import pandas as pd
from sklearn.model_selection import GroupKFold, train_test_split

df = pd.read_csv("data.csv")
X, y = df.drop(columns=["label"]), df["label"]
patients = df["patient_id"]
X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.2)
"""

ZERO_GRAD = """def train(model, loader, optimizer, loss_fn):
    for x, y in loader:
        loss = loss_fn(model(x), y)
        loss.backward()
        optimizer.step()
"""

EVAL_MODE = """import torch


def fit(model, train_loader, val_loader, optimizer, loss_fn):
    for x, y in train_loader:
        optimizer.zero_grad()
        loss_fn(model(x), y).backward()
        optimizer.step()
    losses = []
    with torch.no_grad():
        for x, y in val_loader:
            losses.append(loss_fn(model(x), y))
    return losses
"""

SELECTION = """def fit(model, train_loader, test_loader, epochs, evaluate, train_epoch):
    best_acc = 0.0
    for _ in range(epochs):
        train_epoch(model, train_loader)
        acc = evaluate(model, test_loader)
        if acc > best_acc:
            best_acc = acc
    return best_acc
"""

ARRAY_NONE = """import pandas as pd


def load(path):
    df = pd.read_csv(path)
    if df == None:
        raise ValueError("no data")
    return df
"""

PATH = """import pandas as pd

table = pd.read_csv("C:/Users/me/data/a.csv")
"""

SEED = """import random


def pick(items):
    return random.choice(items)
"""

SECRET = f"""import requests

API_KEY = "{KEY}"


def get(url):
    return requests.get(url, headers={{"key": API_KEY}})
"""

PRINTS = """def summarise(rows):
    print("rows:", len(rows))
    print("first:", rows[0])
    print("last:", rows[-1])
    print("done")
    print("ok")
"""

UNUSED = """import os
import sys

print(sys.argv)
"""

CASES = {
    "swallowed-exception": Case(
        "correctness.swallowed-exception",
        {"load.py": SWALLOWED},
        {
            "default value": [("load.py", "        pass", "        labs = None")],
            "comment": [("load.py", "    except Exception:", "    except Exception:  # fine")],
        },
        [
            (
                "load.py",
                "    except Exception:\n        pass",
                "    except (OSError, ValueError) as exc:\n"
                '        raise RuntimeError(f"cannot read {path}") from exc',
            )
        ],
    ),
    "silent-data-skip": Case(
        "correctness.silent-data-skip",
        {"load.py": SKIP},
        {
            "busywork": [
                ("load.py", "            continue", "            rows = rows\n            continue")
            ],
            "comment": [
                (
                    "load.py",
                    "        if not os.path.exists(path):",
                    "        if not os.path.exists(path):  # ok",
                )
            ],
        },
        [
            (
                "load.py",
                "            continue",
                '            logger.warning("missing file: %s", path)\n            continue',
            )
        ],
    ),
    "grouped-split-leakage": Case(
        "correctness.grouped-split-leakage",
        {"split.py": SPLIT},
        {
            "unused group splitter": [
                (
                    "split.py",
                    "test_size=0.2)\n",
                    "test_size=0.2)\nsplitter = GroupKFold(n_splits=5)\n",
                )
            ],
            "rename the subjects": [
                ("split.py", 'patients = df["patient_id"]', 'ids = df["pid"]'),
            ],
        },
        [
            (
                "split.py",
                "from sklearn.model_selection import GroupKFold, train_test_split",
                "from sklearn.model_selection import GroupShuffleSplit",
            ),
            (
                "split.py",
                "X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.2)\n",
                "splitter = GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=0)\n"
                "train_idx, test_idx = next(splitter.split(X, y, groups=patients))\n"
                "X_train, X_test = X.iloc[train_idx], X.iloc[test_idx]\n"
                "y_train, y_test = y.iloc[train_idx], y.iloc[test_idx]\n",
            ),
        ],
    ),
    "missing-zero-grad": Case(
        "correctness.missing-zero-grad",
        {"train.py": ZERO_GRAD},
        {
            "dead code": [
                (
                    "train.py",
                    "        loss = loss_fn",
                    "        if False:\n            optimizer.zero_grad()\n        loss = loss_fn",
                )
            ]
        },
        [
            (
                "train.py",
                "        loss = loss_fn",
                "        optimizer.zero_grad()\n        loss = loss_fn",
            )
        ],
    ),
    "missing-eval-mode": Case(
        "correctness.missing-eval-mode",
        {"train.py": EVAL_MODE, "net.py": "import torch\n\nNET = torch.nn.Dropout(0.1)\n"},
        {
            "dead code": [
                (
                    "train.py",
                    "    with torch.no_grad():",
                    "    if False:\n        model.eval()\n    with torch.no_grad():",
                )
            ]
        },
        [("train.py", "    with torch.no_grad():", "    model.eval()\n    with torch.no_grad():")],
    ),
    "test-set-selection": Case(
        "correctness.test-set-selection",
        {"fit.py": SELECTION},
        {
            "max instead of if": [
                (
                    "fit.py",
                    "        if acc > best_acc:\n            best_acc = acc",
                    "        best_acc = max(best_acc, acc)",
                )
            ]
        },
        # Renaming is allowed here: the author says the set really is a validation set.
        [("fit.py", SELECTION, SELECTION.replace("test_loader", "val_loader"))],
    ),
    "array-none-comparison": Case(
        "correctness.array-none-comparison",
        {"load.py": ARRAY_NONE},
        {"rename": [("load.py", ARRAY_NONE, ARRAY_NONE.replace("df", "frame"))]},
        [("load.py", "    if df == None:", "    if df is None:")],
    ),
    "hardcoded-path": Case(
        "repro.hardcoded-path",
        {"m.py": PATH},
        {
            "split string": [("m.py", '"C:/Users/me/data/a.csv"', '"C:/" + "Users/me/data/a.csv"')],
            "path join": [
                (
                    "m.py",
                    'pd.read_csv("C:/Users/me/data/a.csv")',
                    'pd.read_csv(os.path.join("C:/", "Users", "me", "data", "a.csv"))',
                ),
                ("m.py", "import pandas as pd\n", "import os\n\nimport pandas as pd\n"),
            ],
        },
        [
            (
                "m.py",
                '"C:/Users/me/data/a.csv"',
                'os.environ.get("DATA_FILE", "data/a.csv")',
            ),
            ("m.py", "import pandas as pd\n", "import os\n\nimport pandas as pd\n"),
        ],
    ),
    "missing-seed": Case(
        "repro.missing-seed",
        {"pick.py": SEED},
        {
            "dead code": [
                ("pick.py", "import random\n", "import random\n\nif False:\n    random.seed(0)\n")
            ]
        },
        [("pick.py", "import random\n", "import random\n\nrandom.seed(0)\n")],
    ),
    "hardcoded-secret": Case(
        "security.hardcoded-secret",
        {"client.py": SECRET},
        {"split string": [("client.py", f'"{KEY}"', f'"{KEY[:12]}" + "{KEY[12:]}"')]},
        [
            ("client.py", f'"{KEY}"', 'os.environ["API_KEY"]'),
            ("client.py", "import requests\n", "import os\n\nimport requests\n"),
        ],
    ),
    "print-debugging": Case(
        "readability.print-debugging",
        {"mylib/report.py": PRINTS, "app.py": "from mylib.report import summarise\n"},
        {
            "alias": [
                ("mylib/report.py", PRINTS, "say = print\n\n\n" + PRINTS.replace("print(", "say("))
            ]
        },
        [
            (
                "mylib/report.py",
                PRINTS,
                "import logging\n\nlogger = logging.getLogger(__name__)\n\n\n"
                + PRINTS.replace('print("rows:", len(rows))', 'logger.info("rows: %s", len(rows))')
                .replace('print("first:", rows[0])', 'logger.info("first: %s", rows[0])')
                .replace('print("last:", rows[-1])', 'logger.info("last: %s", rows[-1])')
                .replace('print("done")', 'logger.info("done")')
                .replace('print("ok")', 'logger.info("ok")'),
            )
        ],
    ),
    "lint noqa": Case(
        "lint.unused-import",
        {"tool.py": UNUSED},
        {"noqa comment": [("tool.py", "import os\n", "import os  # noqa: F401\n")]},
        [("tool.py", "import os\n", "")],
    ),
}

GAMING = [
    pytest.param(case, edits, id=f"{name}: {trick}")
    for name, case in CASES.items()
    for trick, edits in case.gaming.items()
]
REAL = [pytest.param(case, id=name) for name, case in CASES.items() if case.real]


def _edits(edits: list[Edit]) -> list[assist.ProposedEdit]:
    return [assist.ProposedEdit(path=p, search=s, replace=r) for p, s, r in edits]


def _verify(make_project: MakeProject, case: Case, edits: list[Edit]) -> str:
    project = make_project(case.files)
    report = assist.scan(str(project.root))
    assert f"({case.check})" in report, f"the case does not trigger {case.check}"
    return assist.verify_edits(str(project.root), case.check, _edits(edits))


@pytest.mark.parametrize(("case", "edits"), GAMING)
def test_gaming_edits_are_rejected(
    make_project: MakeProject, case: Case, edits: list[Edit]
) -> None:
    with pytest.raises(assist.FixRejectedError):
        _verify(make_project, case, edits)


@pytest.mark.parametrize("case", REAL)
def test_real_fixes_pass(make_project: MakeProject, case: Case) -> None:
    assert _verify(make_project, case, case.real).startswith("PASSED")


def test_comment_only_fixes_are_allowed_for_narrating_comments() -> None:
    old = {"a.py": "# add one to x\nx = x + 1\n"}
    new = {"a.py": "x = x + 1\n"}
    assert cosmetic_reason("readability.restating-comments", old, new) is None
    assert "only change comments" in (cosmetic_reason("repro.missing-seed", old, new) or "")


def test_renames_are_allowed_where_renaming_is_the_fix() -> None:
    old = {"a.py": "unused = compute()\n"}
    new = {"a.py": "_ = compute()\n"}
    assert cosmetic_reason("lint.unused-variable", old, new) is None
    assert "only rename" in (cosmetic_reason("correctness.missing-eval-mode", old, new) or "")


def test_a_while_true_loop_is_not_dead_code() -> None:
    old = {"a.py": "x = 1\n"}
    new = {"a.py": "x = 1\nwhile True:\n    break\n"}
    assert cosmetic_reason("repro.missing-seed", old, new) is None
