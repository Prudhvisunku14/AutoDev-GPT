"""Project templates: the first files of a new project, written without paying a model for them.

A template is a folder under app/stacks/templates. File names are kept except for a leading `dot-`, which becomes `.`, so that
tools and packaging do not act on a template's own .gitignore. `{{name}}` and `{{slug}}` are the only placeholders.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).with_name("templates")


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-") or "app"


@lru_cache(maxsize=32)
def _files(template: str) -> tuple[tuple[str, str], ...]:
    root = ROOT / template
    found = []
    for path in sorted(p for p in (ROOT / "common", root) for p in p.rglob("*") if p.is_file()):
        base = ROOT / "common" if path.is_relative_to(ROOT / "common") else root
        parts = [f".{part[4:]}" if part.startswith("dot-") else part for part in path.relative_to(base).parts]
        found.append(("/".join(parts), path.read_text(encoding="utf-8")))
    return tuple(found)


def available() -> list[str]:
    return sorted(p.name for p in ROOT.iterdir() if p.is_dir() and p.name != "common")


def render(template: str, *, project_name: str) -> dict[str, str]:
    """Path to text. A template's own file replaces a common one of the same name."""
    if template not in available():
        raise ValueError(f"there is no project template {template!r}")
    name = " ".join(re.sub(r"[^\w .,'&()-]", " ", project_name).split())[:80] or "Application"
    return {path: text.replace("{{name}}", name).replace("{{slug}}", slug(project_name)) for path, text in _files(template)}
