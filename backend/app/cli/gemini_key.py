"""The person's own Gemini key. The same rules as the OpenAI key: never printed, logged, put in a URL or kept as plain text.

Sources, in order: the GEMINI_API_KEY environment variable, then GOOGLE_API_KEY, then a file encrypted with Windows DPAPI.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from app.cli.credentials import CredentialError, _transform, store_available

ENV_VARS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
# Google has changed its key format before, so only the shape is checked: long, one word, no spaces.
_PLAUSIBLE = re.compile(r"^[A-Za-z0-9_.\-]{30,200}$")


def plausible(key: str) -> bool:
    return bool(_PLAUSIBLE.fullmatch(key)) and not key.startswith("sk-")


def store(path: Path, key: str) -> None:
    if not plausible(key):
        raise CredentialError("That does not look like a Gemini API key (create one at https://aistudio.google.com/apikey)")
    if not store_available():
        raise CredentialError(f"There is no encrypted store on this system: set the {ENV_VARS[0]} environment variable instead")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_transform(key.encode("utf-8"), protect=True))


def stored(path: Path) -> str | None:
    if not store_available() or not path.is_file():
        return None
    try:
        return _transform(path.read_bytes(), protect=False).decode("utf-8")
    except (OSError, CredentialError, UnicodeDecodeError):
        return None


def load(path: Path) -> str | None:
    return next((v for name in ENV_VARS if (v := os.environ.get(name, "").strip())), None) or stored(path)


def source(path: Path) -> str | None:
    for name in ENV_VARS:
        if os.environ.get(name, "").strip():
            return f"the {name} environment variable"
    return "the encrypted store" if stored(path) else None


def forget(path: Path) -> bool:
    if path.is_file():
        path.unlink()
        return True
    return False
