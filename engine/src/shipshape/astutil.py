"""Small helpers on top of :mod:`ast` shared by several checks."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator

_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def split_words(identifier: str) -> list[str]:
    """Split ``snake_case``, ``camelCase`` or free text into lowercase words."""
    words: list[str] = []
    for part in re.split(r"[^A-Za-z0-9]+", identifier):
        words.extend(word.lower() for word in _WORD.findall(part))
    return words


def docstring_ids(tree: ast.AST) -> set[int]:
    """Return ``id()`` of every docstring constant, so callers can skip them."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, _DOCSTRING_OWNERS) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def string_constants(tree: ast.AST) -> Iterator[ast.Constant]:
    """Yield string literals that are not docstrings."""
    skip = docstring_ids(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            yield node


PATH_BUILDERS = frozenset(
    {"join", "Path", "PurePath", "PurePosixPath", "PureWindowsPath", "PosixPath", "WindowsPath"}
)


def constant_text(node: ast.AST) -> str | None:
    """The string an expression always evaluates to, if it is built only from literals.

    Handles ``"a" + "b"``, ``os.path.join("C:/", "x")``, ``Path("C:/") / "x"`` and
    ``"".join(["a", "b"])``, so a value split into pieces is seen as a whole.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Div):
        left, right = constant_text(node.left), constant_text(node.right)
        if left is None or right is None:
            return None
        if isinstance(node.op, ast.Add):
            return left + right
        return left.rstrip("/\\") + "/" + right.lstrip("/\\")
    if isinstance(node, ast.Call) and not node.keywords:
        name = node.func.attr if isinstance(node.func, ast.Attribute) else dotted_name(node.func)
        separator = (
            constant_text(node.func.value)
            if isinstance(node.func, ast.Attribute) and name == "join"
            else None
        )
        if separator is not None and len(node.args) == 1:  # "".join([...])
            items = node.args[0]
            if isinstance(items, ast.List | ast.Tuple):
                parts = [constant_text(item) for item in items.elts]
                if parts and all(p is not None for p in parts):
                    return separator.join(p for p in parts if p is not None)
            return None
        if name in PATH_BUILDERS and node.args:
            parts = [constant_text(arg) for arg in node.args]
            if all(p is not None for p in parts):
                pieces = [p for p in parts if p is not None]
                return "/".join([pieces[0].rstrip("/\\"), *(p.strip("/\\") for p in pieces[1:])])
    return None


def built_strings(tree: ast.AST) -> Iterator[tuple[str, int]]:
    """(value, line) of strings put together from several literals, outermost only.

    Plain literals are left to :func:`string_constants`; this finds the values that only
    exist once the pieces are joined.
    """
    inside: set[int] = set()
    for node in ast.walk(tree):
        if id(node) in inside or not isinstance(node, ast.BinOp | ast.Call):
            continue
        value = constant_text(node)
        if value is not None:
            inside.update(id(child) for child in ast.walk(node))
            yield value, node.lineno


def dotted_name(node: ast.expr) -> str:
    """Return ``a.b.c`` for names and attribute chains; calls resolve to their callee."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return dotted_name(node.func)
    return ""


def calls(tree: ast.AST) -> Iterator[ast.Call]:
    """Yield every call expression."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            yield node


def call_name(call: ast.Call) -> str:
    """Dotted name of the called function, e.g. ``np.random.seed``."""
    return dotted_name(call.func)


def last_name(call: ast.Call) -> str:
    """Last component of the called name, e.g. ``seed`` for ``np.random.seed``."""
    return call_name(call).rsplit(".", 1)[-1]


def get_keyword(call: ast.Call, name: str) -> ast.keyword | None:
    """Return the keyword argument ``name`` if present."""
    return next((kw for kw in call.keywords if kw.arg == name), None)


def is_constant(node: ast.expr | None, value: object) -> bool:
    """True if ``node`` is the literal ``value`` (compared by identity for None/True/False)."""
    return isinstance(node, ast.Constant) and node.value is value


def has_main_guard(tree: ast.Module) -> bool:
    """True if the module has an ``if __name__ == "__main__":`` block."""
    for node in tree.body:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            left = node.test.left
            if isinstance(left, ast.Name) and left.id == "__name__":
                return True
    return False


def imported_names(tree: ast.AST) -> set[str]:
    """Dotted names of everything imported, including ``pkg.module.name`` for from-imports."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module:
                names.add(module)
            names.update(f"{module}.{alias.name}".lstrip(".") for alias in node.names)
    return names


def top_level_imports(tree: ast.AST) -> set[str]:
    """First component of every absolute import, e.g. ``numpy`` for ``numpy.linalg``."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def functions(tree: ast.AST) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Yield every function and method definition."""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield node
