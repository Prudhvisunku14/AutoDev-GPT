"""Checks that need no sandbox: does each written file parse? Nothing is imported, built or run.

They cost nothing and catch the commonest reason for a wasted test run, so they come first in the build loop:
write, check here, then lint and test in the sandbox.
"""

from __future__ import annotations

import ast
import json
import re
import tomllib
import warnings
from collections.abc import Mapping
from pathlib import PurePosixPath

import yaml

_JSON_WITH_COMMENTS = re.compile(r"^(tsconfig.*|jsconfig|\.eslintrc|settings|launch)\.json$")
_MAGIC = re.compile(r"^\s*[%!?]")


def _python(text: str) -> str | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ast.parse(text)
    except SyntaxError as exc:
        return f"line {exc.lineno}: {exc.msg}"
    except (ValueError, RecursionError) as exc:
        return f"cannot be parsed: {exc}"
    return None


def _notebook(text: str) -> str | None:
    try:
        data = json.loads(text)
    except ValueError as exc:
        return f"is not valid notebook JSON: {exc}"
    cells = data.get("cells") if isinstance(data, dict) else None
    if not isinstance(cells, list) or not isinstance(data.get("nbformat"), int):
        return "is not a notebook: it needs `cells` and `nbformat`"
    for number, cell in enumerate(cells, start=1):
        if not isinstance(cell, dict) or cell.get("cell_type") not in ("code", "markdown", "raw"):
            return f"cell {number} has no valid cell_type"
        if cell["cell_type"] != "code":
            continue
        source = cell.get("source", "")
        code = "".join(source) if isinstance(source, list) else str(source)
        if code.lstrip().startswith("%%"):
            continue
        problem = _python("\n".join("pass" if _MAGIC.match(line) else line for line in code.splitlines()))
        if problem is not None:
            return f"cell {number}, {problem}"
    return None


def check_file(path: str, text: str) -> str | None:
    """Why this file does not parse, or None. Types that cannot be checked here return None."""
    name, suffix = PurePosixPath(path).name, PurePosixPath(path).suffix.lower()
    try:
        if suffix in (".py", ".pyi"):
            return _python(text)
        if suffix == ".ipynb":
            return _notebook(text)
        if suffix == ".json" and not _JSON_WITH_COMMENTS.match(name):
            json.loads(text)
            if name == "package.json" and not isinstance(json.loads(text), dict):
                return "must be a JSON object"
        elif suffix == ".toml":
            tomllib.loads(text)
        elif suffix in (".yaml", ".yml"):
            for _ in yaml.safe_load_all(text):
                pass
    except (ValueError, yaml.YAMLError, RecursionError) as exc:
        return f"does not parse: {str(exc).splitlines()[0][:200]}"
    return None


def check_files(files: Mapping[str, str]) -> list[str]:
    return [f"{path}: {problem}" for path, text in sorted(files.items()) if (problem := check_file(path, text)) is not None]
