"""The fixed entry point of DevPilot's verification images: lint, type-check, build and test one project, with no network.

    python3 -I stage_runner.py <python|node|next|cpp> <project folder>

It copies the project to /tmp (the workspace is read-only), runs the profile's stages in order and stops at the first that
fails. Everything the project prints is captured, so the last line of this program's own output is always its result:

    DEVPILOT-STAGES {"stages": [{"name", "ok", "output"}], "tests": {"ran", "failures", ..., "passed": [], "failed": []} | null}

Standard library only: it also runs in the Node and C++ images. No project file can choose a command, an option or a stage.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

MARKER = "DEVPILOT-STAGES "
WORK = Path("/tmp/project")
JUNIT = Path("/tmp/junit.xml")
DEPENDENCIES = Path("/opt/deps/node_modules")
TAIL = 6_000
MAX_NAMES = 400
SKIPPED = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", "coverage", ".pytest_cache", ".ipynb_checkpoints"}
DEADLINE = time.monotonic() + float(os.environ.get("DEVPILOT_STAGE_SECONDS", "540"))


class StageFailed(Exception):
    pass


stages: list[dict[str, object]] = []


def run(name: str, argv: list[str], *, cwd: Path = WORK, env: dict[str, str] | None = None, fatal: bool = True) -> int:
    """One stage. Its output is captured through files, so a flood of it cannot fill this program's own."""
    log = Path(f"/tmp/stage-{len(stages)}.log")
    seconds = max(DEADLINE - time.monotonic(), 1.0)
    with log.open("wb") as sink:
        try:
            code = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT, timeout=seconds, env={**os.environ, **(env or {})}).returncode
            note = ""
        except subprocess.TimeoutExpired:
            code, note = 124, f"\n[stopped: the time limit passed during {name}]"
        except FileNotFoundError:
            code, note = 127, f"\n[{argv[0]} is not installed in this image]"
    data = log.read_bytes()
    text = data[-TAIL:].decode("utf-8", errors="replace").replace(str(WORK) + "/", "") + note
    stages.append({"name": name, "ok": code == 0, "output": text if code != 0 else text[-600:]})
    if code != 0 and fatal:
        raise StageFailed(name)
    return code


def fail(name: str, text: str) -> None:
    stages.append({"name": name, "ok": False, "output": text})
    raise StageFailed(name)


def files(*suffixes: str) -> list[str]:
    found = []
    for folder, dirs, names in os.walk(WORK):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED)
        found += [str((Path(folder) / n).relative_to(WORK)) for n in sorted(names) if n.endswith(suffixes)]
    return found


def junit() -> dict[str, object] | None:
    """The test results, from the JUnit file every runner here writes."""
    try:
        root = ET.parse(JUNIT).getroot()
    except (OSError, ET.ParseError):
        return None
    passed, failed, skipped, errors = [], [], 0, 0
    for case in root.iter("testcase"):
        name = case.get("name", "")
        kinds = {child.tag for child in case}
        if "skipped" in kinds or case.get("status") in ("notrun", "disabled"):
            skipped += 1
        elif kinds & {"failure", "error"} or case.get("status") == "fail":
            failed.append(name)
            errors += "error" in kinds and "failure" not in kinds
        else:
            passed.append(name)
    return {"ran": len(passed) + len(failed) + skipped, "failures": len(failed) - errors, "errors": errors, "skipped": skipped, "passed": passed[:MAX_NAMES], "failed": failed[:MAX_NAMES]}


def python() -> None:
    run("syntax", [sys.executable, "-I", "-m", "compileall", "-q", "-j", "1", "."])
    # Definite errors only: undefined names, broken syntax, misused comparisons. Style is never a reason to fail a build.
    run("lint", ["ruff", "check", "--isolated", "--no-cache", "--select", "E9,F63,F7,F82", "--output-format", "concise", "."])
    for name in files(".ipynb"):
        run(f"notebook {name}", [sys.executable, "/opt/verify/run_notebook.py", name], env={"MPLBACKEND": "Agg", "PYTHONPATH": str(WORK)})
    source = [str(WORK / "src"), str(WORK)] if (WORK / "src").is_dir() else [str(WORK)]
    run("tests", [sys.executable, "-B", "-m", "pytest", "--config-file=/opt/verify/pytest.ini", f"--rootdir={WORK}", f"--override-ini=pythonpath={' '.join(source)}", "-p", "no:cacheprovider",
                  "-q", "--tb=short", "--color=no", f"--junitxml={JUNIT}", "."], env={"MPLBACKEND": "Agg"})  # fmt: skip


def link_dependencies() -> None:
    if not (WORK / "package.json").is_file():
        fail("manifest", "package.json is missing from the project folder")
    os.symlink(DEPENDENCIES, WORK / "node_modules", target_is_directory=True)


def node_tool(name: str) -> str:
    return str(DEPENDENCIES / ".bin" / name)


def type_check() -> None:
    if (WORK / "tsconfig.json").is_file():
        run("types", [node_tool("tsc"), "--noEmit", "--skipLibCheck", "-p", "tsconfig.json"])


def node() -> None:
    link_dependencies()
    for name in files(".js", ".mjs", ".cjs"):
        if subprocess.run(["node", "--check", name], cwd=WORK, stdin=subprocess.DEVNULL, capture_output=True).returncode != 0:
            run(f"syntax {name}", ["node", "--check", name])
    type_check()
    endings = tuple(f".{kind}.{ext}" for kind in ("test", "spec") for ext in ("js", "mjs", "cjs", "ts", "mts"))
    tests = files(*endings)
    if not tests:
        fail("tests", "no test file was found: name them *.test.js or *.test.ts and use node:test")
    loader = ["--import", "tsx"] if any(t.endswith("ts") for t in tests) or files(".ts") else []
    run("tests", ["node", *loader, "--test", "--test-reporter=spec", "--test-reporter-destination=stdout", "--test-reporter=junit", f"--test-reporter-destination={JUNIT}", *tests], env={"NODE_ENV": "test"})


def next_app() -> None:
    link_dependencies()
    quiet = {"NEXT_TELEMETRY_DISABLED": "1", "CI": "1"}
    run("build", [node_tool("next"), "build", "--webpack"], env={**quiet, "NODE_ENV": "production"})  # it type-checks too
    if not files(*(f".{k}.{e}" for k in ("test", "spec") for e in ("js", "jsx", "ts", "tsx"))):
        fail("tests", "no test file was found: name them *.test.tsx or *.test.ts and use vitest")
    shutil.copyfile("/opt/verify/vitest.config.mjs", WORK / "devpilot.vitest.config.mjs")
    run("tests", [node_tool("vitest"), "run", "--config", "devpilot.vitest.config.mjs", "--configLoader", "native", "--reporter=default", "--reporter=junit", f"--outputFile.junit={JUNIT}"], env={**quiet, "NODE_ENV": "test"})


def cpp() -> None:
    if not (WORK / "CMakeLists.txt").is_file():
        fail("manifest", "CMakeLists.txt is missing from the project folder")
    out = "/tmp/build"
    run("configure", ["cmake", "-S", ".", "-B", out, "-DCMAKE_BUILD_TYPE=Release", "-DBUILD_TESTING=ON", "-DCMAKE_CXX_FLAGS=-Wall -Wextra"])
    run("build", ["cmake", "--build", out, "--parallel", "2"])
    run("tests", ["ctest", "--test-dir", out, "--output-on-failure", "--no-tests=error", "--output-junit", str(JUNIT)])


PROFILES = {"python": python, "node": node, "next": next_app, "cpp": cpp}


def main() -> int:
    profile, source = sys.argv[1], Path(sys.argv[2])
    tests = None
    try:
        shutil.copytree(source, WORK, ignore=shutil.ignore_patterns(*SKIPPED), symlinks=True)
        PROFILES[profile]()
        ok = True
    except StageFailed:
        ok = False
    except OSError as exc:
        stages.append({"name": "prepare", "ok": False, "output": f"{type(exc).__name__}: {exc}"})
        ok = False
    tests = junit()
    if ok and tests is None:
        stages.append({"name": "tests", "ok": False, "output": "the test runner wrote no results"})
        ok = False
    print("\n".join(f"[{'ok' if s['ok'] else 'FAILED'}] {s['name']}" for s in stages))
    print(MARKER + json.dumps({"stages": stages, "tests": tests}), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
