"""What a coding request needs to see of the project, and nothing more.

Sending a whole project with every request is the largest avoidable cost. Files the task or the last failure names are sent in
full; every other file is sent as an outline (its classes, functions and imports), which is enough to call it correctly; and
once the space is used up, only the path is listed. The model can ask for any file it still needs.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

FULL_FILE_CHARS = 24_000
_MANIFESTS = frozenset({"requirements.txt", "pyproject.toml", "package.json", "cmakelists.txt", "dockerfile", "tsconfig.json"})
_SKIPPED_SUFFIXES = (".lock", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".csv", ".parquet", ".zip", ".woff", ".woff2", ".map", ".min.js")
_SKIPPED_NAMES = frozenset({"package-lock.json", "yarn.lock", "pnpm-lock.yaml"})
_DECLARATION = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|const|enum|struct|namespace|template|public|module\.exports|import|#include|app\.|router\.)\b.*")


@dataclass(frozen=True)
class Context:
    text: str
    full: tuple[str, ...]
    outlined: tuple[str, ...]
    listed: tuple[str, ...]


def readable(path: str) -> bool:
    name = PurePosixPath(path).name.lower()
    return name not in _SKIPPED_NAMES and not name.endswith(_SKIPPED_SUFFIXES) and not (name == ".env" or (name.startswith(".env.") and name != ".env.example"))


def outline(path: str, text: str) -> str:
    """The file's public surface: enough to use it, without its bodies."""
    if path.endswith(".py"):
        try:
            return _python_outline(ast.parse(text))
        except (SyntaxError, ValueError, RecursionError):
            pass
    lines = [line.rstrip()[:160] for line in text.splitlines() if _DECLARATION.match(line)]
    return "\n".join(lines[:60]) or "\n".join(text.splitlines()[:8])[:600]


def _python_outline(tree: ast.Module) -> str:
    lines: list[str] = []

    def signature(node: ast.FunctionDef | ast.AsyncFunctionDef, indent: str) -> str:
        returns = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
        doc = (ast.get_docstring(node) or "").split("\n")[0][:100]
        return f"{indent}{'async ' if isinstance(node, ast.AsyncFunctionDef) else ''}def {node.name}({ast.unparse(node.args)}){returns}: ..." + (f"  # {doc}" if doc else "")

    for node in tree.body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            lines.append(ast.unparse(node))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            lines.append(signature(node, ""))
        elif isinstance(node, ast.ClassDef):
            lines.append(f"class {node.name}({', '.join(ast.unparse(b) for b in node.bases)}):" if node.bases else f"class {node.name}:")
            members = [signature(m, "    ") for m in node.body if isinstance(m, ast.FunctionDef | ast.AsyncFunctionDef)]
            members += [f"    {ast.unparse(m)[:140]}" for m in node.body if isinstance(m, ast.AnnAssign)]
            lines += members or ["    ..."]
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            lines.append(ast.unparse(node)[:140])
    return "\n".join(lines)


def _relevance(path: str, hints: str) -> int:
    """How strongly the task's own words point at this file. 0: not at all."""
    name = PurePosixPath(path)
    if path in hints or path.replace("/", "\\") in hints:  # a traceback from a Windows tool names it with backslashes
        return 4
    if name.name in hints:
        return 3
    if name.name.lower() in _MANIFESTS:
        return 2
    stem = name.stem.removeprefix("test_")
    return 1 if len(stem) > 3 and re.search(rf"\b{re.escape(stem)}\b", hints) else 0


def select_context(files: Mapping[str, str], hints: str, *, budget_chars: int) -> Context:
    """`files`: path to text, in the project's own forward-slash form. `hints`: the task and the last failure."""
    usable = {p: t for p, t in files.items() if readable(p)}
    ranked = sorted(usable, key=lambda p: (-_relevance(p, hints), len(usable[p]), p))
    small_project = sum(len(t) for t in usable.values()) <= budget_chars // 2
    parts: list[str] = []
    full: list[str] = []
    outlined: list[str] = []
    listed: list[str] = []
    left = budget_chars
    for path in ranked:
        text = usable[path]
        if (_relevance(path, hints) > 0 or small_project) and len(text) <= min(left, FULL_FILE_CHARS):
            block, bucket = f"=== {path} (complete)\n{text}", full
        else:
            block, bucket = f"=== {path} (outline only)\n{outline(path, text)}", outlined
        if len(block) > left:
            listed.append(path)
            continue
        left -= len(block)
        parts.append(block)
        bucket.append(path)
    listed += sorted(set(files) - set(usable))
    if listed:
        parts.append("=== Other files (ask for one with read_files if you need it)\n" + "\n".join(listed[:200]))
    return Context("\n\n".join(parts) or "(the project folder is empty)", tuple(full), tuple(outlined), tuple(listed))
