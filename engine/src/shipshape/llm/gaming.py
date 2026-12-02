"""Edits that make a check go quiet without fixing anything.

A check sees patterns, so a fix can satisfy the pattern instead of solving the problem. Three
kinds of edit do that for many checks at once, so the gate refuses them whatever the finding:

- **Comment only.** The code is exactly the same afterwards. Some checks accept a comment on
  the line as "the author did this on purpose"; a fix must not use that to hide a finding.
- **Rename only.** Only names changed: variables, functions, attributes, imports, keyword
  arguments. The check stops recognising the code, but the code does the same thing.
- **Code that never runs.** New ``if False:`` / ``while 0:`` blocks: a call that a check looks
  for (``zero_grad()``, ``random.seed()``) is present but never executed.

A few checks are fixed exactly by such an edit (removing a narrating comment, renaming an
unused variable to ``_``, renaming a set that really is a validation set); they are listed
below and allowed through. Checks that need a stricter contract than these three rules carry
it in their own detection (see each check's "Fix contract" in its docstring).
"""

from __future__ import annotations

import ast
import warnings

from shipshape.checks.correctness import group_mentions, sample_split_sites, uses_group_split

# Fixes for these checks may change nothing but comments.
COMMENT_FIXES = frozenset({"readability.restating-comments"})

# Fixes for these checks may change nothing but names.
RENAME_FIXES = frozenset(
    {
        "correctness.test-set-selection",  # renaming a set that really is a validation set
        "repro.broken-local-import",  # `from x.py import` -> `from x import`
        "lint.undefined-name",  # a typo in a name
        "lint.redefined-name",
        "lint.unused-variable",  # rename to `_`
        "lint.unused-import",
    }
)


def _tree(text: str) -> ast.Module | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(text)
    except SyntaxError:
        return None


class _Anonymise(ast.NodeTransformer):
    """Replace every name the author chose with ``_``, keeping the structure and the values."""

    def generic_visit(self, node: ast.AST) -> ast.AST:
        for field in ("id", "attr", "arg", "name", "asname", "module"):
            value = getattr(node, field, None)
            if isinstance(value, str):
                setattr(node, field, "_")
        if isinstance(node, ast.Global | ast.Nonlocal):
            node.names = ["_" for _ in node.names]
        return super().generic_visit(node)


def _shape(tree: ast.Module) -> str:
    return ast.dump(_Anonymise().visit(tree))


def _dead_blocks(tree: ast.Module) -> int:
    """``if`` / ``while`` / conditional expressions whose test is a constant false value."""
    return sum(
        isinstance(node, ast.If | ast.While | ast.IfExp)
        and isinstance(node.test, ast.Constant)
        and not node.test.value
        for node in ast.walk(tree)
    )


def cosmetic_reason(check_id: str, old: dict[str, str], new: dict[str, str]) -> str | None:
    """Why the change from ``old`` to ``new`` texts only hides the problem, or ``None``.

    Both dicts map the edited files' paths to their full text; the new texts already parse.
    """
    pairs = [(path, _tree(old[path]), _tree(text)) for path, text in new.items()]
    trees = [(path, a, b) for path, a, b in pairs if a is not None and b is not None]
    if not trees:
        return None
    for path, before, after in trees:
        if _dead_blocks(after) > _dead_blocks(before):
            return (
                f"the edits add code that never runs (an `if False:` or similar block) in {path}; "
                "a check must see the problem solved in code that runs"
            )
    same_code = all(ast.dump(a) == ast.dump(b) for _, a, b in trees)
    if same_code and check_id not in COMMENT_FIXES:
        return (
            "the edits only change comments or formatting, so the code does exactly what it did "
            "before; change the code itself"
        )
    same_shape = all(_shape(a) == _shape(b) for _, a, b in trees)
    if same_shape and not same_code and check_id not in RENAME_FIXES:
        return (
            "the edits only rename things, so the code does exactly what it did before; "
            "renaming hides the pattern from the check but does not fix the problem"
        )
    return None


def contract_reason(check_id: str, old: dict[str, str], new: dict[str, str]) -> str | None:
    """Why the change breaks a check's own fix contract, for contracts the check can't see.

    Grouped-split leakage: a file that split sample by sample while tracking subjects must,
    if it still splits sample by sample, pass the groups. Renaming the subject column makes
    the check stop seeing the subjects, but the split still mixes them.
    """
    if check_id != "correctness.grouped-split-leakage":
        return None
    for path, text in new.items():
        before, after = _tree(old.get(path, "")), _tree(text)
        if before is None or after is None:
            continue
        leaked = (
            sample_split_sites(before) and group_mentions(before) and not uses_group_split(before)
        )
        if leaked and sample_split_sites(after) and not uses_group_split(after):
            return (
                f"{path} still splits sample by sample without the groups; pass the subject "
                "ids to the split itself (groups=...). Creating a group splitter that never gets "
                "the groups, or renaming the subject ids, leaves the leak in place"
            )
    return None
