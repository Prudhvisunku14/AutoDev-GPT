"""What may be pushed. Every path that publishes generated code goes through here, whatever asked for it.

Two kinds of answer, because they need different things from a person:
- **left out**: the file never belongs in a repository (an environment file, a cache, a dataset, a trained model). The push goes
  on without it, and the list is shown.
- **blocked**: pushing would leak a credential or hand over an incomplete project, so nothing is pushed until it is fixed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from app.core.redaction import Redactor
from app.verification.artifact import name_rule

MAX_FILE_BYTES = 10_000_000  # GitHub warns at 50 MB and refuses at 100; source files are far smaller
MAX_DATA_BYTES = 1_000_000  # a small sample is fine in a repository, a dataset is not
MAX_TOTAL_BYTES = 50_000_000
MAX_FILES = 2_000
_MODELS = (".pt", ".pth", ".ckpt", ".onnx", ".safetensors", ".h5", ".hdf5", ".pkl", ".pickle", ".joblib", ".npy", ".npz", ".gguf", ".tflite", ".pb")
_DATA = (".csv", ".tsv", ".parquet", ".feather", ".arrow", ".jsonl", ".ndjson", ".xlsx")
_ARCHIVES = (".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".whl", ".jar", ".iso", ".dmg")
_PROGRAMS = (b"MZ", b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe")
# What a project's .gitignore must hold before anything is staged. Added when missing; nothing a project wrote is removed.
REQUIRED_IGNORES = (".env", ".env.*", "!.env.example", "*.pem", "*.key", "__pycache__/", ".venv/", "node_modules/", ".next/", "*.log", "*.db", "*.sqlite3")


@dataclass(frozen=True)
class PushCheck:
    files: dict[str, bytes]
    left_out: tuple[tuple[str, str], ...]
    blocked: tuple[str, ...]


def _left_out(path: str, data: bytes) -> str | None:
    named = name_rule(path)
    if named is not None:
        return named
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in _MODELS:
        return "a trained model or array file: keep it outside Git"
    if suffix in _ARCHIVES:
        return "an archive or package"
    if suffix in _DATA and len(data) > MAX_DATA_BYTES:
        return f"a dataset of {len(data) / 1e6:.1f} MB: keep it outside Git"
    if data.startswith(_PROGRAMS):
        return "a compiled program"
    return None


def check(files: Mapping[str, bytes], redactor: Redactor) -> PushCheck:
    kept: dict[str, bytes] = {}
    left: list[tuple[str, str]] = []
    blocked: list[str] = []
    for path, data in sorted(files.items()):
        reason = _left_out(path, data)
        if reason is not None:
            left.append((path, reason))
        elif redactor.contains_secret(data.decode("utf-8", errors="ignore")):
            blocked.append(f"{path} holds what looks like a real credential. Remove it and read it from the environment instead; if it was real, revoke it")
        elif len(data) > MAX_FILE_BYTES:
            blocked.append(f"{path} is {len(data) / 1e6:.1f} MB; the limit is {MAX_FILE_BYTES // 1_000_000} MB")
        else:
            kept[path] = data
    if len(kept) > MAX_FILES or sum(map(len, kept.values())) > MAX_TOTAL_BYTES:
        blocked.append(f"the project is over {MAX_FILES} files or {MAX_TOTAL_BYTES // 1_000_000} MB")
    if not kept and not blocked:
        blocked.append("there is no file to push")
    return PushCheck(kept, tuple(left), tuple(blocked))


def with_ignores(existing: str | None) -> str:
    """The project's .gitignore with every required entry. Its own lines come first and are kept as they are."""
    lines = (existing or "").replace("\r\n", "\n").rstrip("\n")
    present = {line.strip().rstrip("/") for line in lines.split("\n")}
    missing = [entry for entry in REQUIRED_IGNORES if entry.rstrip("/") not in present]
    if not missing:
        return lines + "\n"
    if any(entry.startswith(".env") for entry in missing) and "!.env.example" not in missing:
        missing.append("!.env.example")  # later lines win: the exception must come after the rule it is an exception to
    return (lines + "\n\n" if lines else "") + "# Added by DevPilot AI\n" + "\n".join(missing) + "\n"
