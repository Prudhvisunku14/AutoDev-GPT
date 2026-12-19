"""Verification recipes: how each stack's tests run, fixed in code. GPT and repository READMEs never supply a command.

A recipe names an exact argument list, the folder it runs in (the plan's component folder, checked here), a runtime
image with no network, the packages that image provides, resource limits, the test output format and its parser, the
failure conditions, and how the evaluator's acceptance suite runs. Nothing is installed when a recipe runs: a project
that needs a package the image does not provide fails before running, with the missing names.

**A runtime is trusted per computer, never by its name.** `python-cli` uses the sandbox's own image and is always ready. Every
other runtime is built by `devpilot setup --stack <stack>`, must judge known working and broken projects correctly in the real
sandbox, and is then approved by its exact image ID (`approve_runtime`, app/cli/stackruntime.py). Until then a project that
needs it is blocked, with the command that enables it.

Each recipe's job is made by `recipe_spec`, through `sandbox.policy.build_job`: its limits are the smaller of the
recipe's and the settings', so no recipe can raise the sandbox's memory, CPU, process or time limits.

- **fastapi-pytest** runs pytest with DevPilot's own configuration from the image (`--config-file`), so a project's pytest.ini,
  pyproject.toml, tox.ini or setup.cfg is never read; with `--rootdir`, `--confcutdir` and `pythonpath` all set to the
  checked component folder, its code imports and no conftest.py outside the folder loads. The candidate's conftest.py
  inside the folder still runs, so this run is evidence for its own tests only; the evaluator's suite is the check.
- **react-vitest** calls the image's fixed runner (backend/sandbox_images/verify-react/run-vitest.mjs), which copies the
  component's approved files into /tmp and runs Vitest with DevPilot's own config.
- **the `-stages` recipes** call the images' shared runner (backend/sandbox_images/common/stage_runner.py): lint, type-check, build, then
  tests, stopping at the first stage that fails.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import Settings
from app.sandbox.policy import APPROVED_COMMANDS, APPROVED_IMAGES, Limits, SandboxPolicyError, approve_local_image, approved_image, build_job, valid_reference
from app.sandbox.spec import WORKSPACE_TARGET, ExecResult, ExecSpec, ExecStatus
from app.verification.results import TestCounts, Verdict, VerificationResult, parse_unittest, title_name

UNITTEST, PYTEST, VITEST_JSON, STAGES = "unittest-verbose", "pytest-verbose", "vitest-json", "devpilot-stages"
STAGE_MARKER = "DEVPILOT-STAGES "
STAGE_RUNNER = "/opt/verify/stage_runner.py"  # backend/sandbox_images/common/stage_runner.py, in each of its images
IMAGES_DIR = Path(__file__).resolve().parents[2] / "sandbox_images"
FOLDER = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
SLOT = "{folder}"  # stands for /workspace/<component> in a recipe's arguments, filled only with a checked folder
PYTEST_CONFIG = "/opt/verify/pytest.ini"  # backend/sandbox_images/verify-fastapi/pytest.ini, in the image
VITEST_RUNNER = "/opt/verify/run-vitest.mjs"  # backend/sandbox_images/verify-react/run-vitest.mjs, in the image


class RecipeError(ValueError):
    pass


@dataclass(frozen=True)
class Runtime:
    image: str
    approved: bool  # True only for an image that exists and has been verified in the sandbox
    provides: tuple[str, ...]  # the packages baked into the image; nothing is installed at run time
    memory: str  # what the recipe asks for; the settings cap each one (sandbox.policy.capped)
    cpus: float
    pids: int
    timeout_seconds: float
    network: str = "none"
    tmp_mb: int | None = None  # a larger /tmp, for a runtime that builds the project there
    tmp_exec: bool = False  # programs may run from /tmp: only for runtimes that compile them
    open_files: int | None = None

    def __post_init__(self) -> None:
        if not valid_reference(self.image):
            raise ValueError(f"runtime image {self.image!r} must look like name:tag or be a full image ID")
        if self.network != "none":
            raise ValueError("a verification runtime never has a network")
        Limits(self.memory, self.cpus, self.pids, self.timeout_seconds)  # raises on an invalid limit

    @property
    def limits(self) -> Limits:
        return Limits(self.memory, self.cpus, self.pids, self.timeout_seconds)


@dataclass(frozen=True)
class Recipe:
    name: str
    stack: str
    argv: tuple[str, ...]  # exact; the folder arguments are appended by `command_for`, after the folder is checked
    takes_folder: bool
    result_format: str
    manifest: str | None  # the file whose dependencies must all be provided by the runtime
    runtime: Runtime
    failure_conditions: tuple[str, ...]
    acceptance: str  # how the evaluator's frozen suite runs for this stack
    folder_args: tuple[str, ...] = (SLOT,)  # appended to argv, with SLOT filled by the checked component folder
    acceptance_job: tuple[str, tuple[str, ...]] | None = None  # (command, argv) for the evaluator's suite in this runtime
    whole_project: bool = False  # it may also verify a project that is one component, at its root
    image_folder: str | None = None  # backend/sandbox_images/<folder>, which `devpilot setup --stack` builds


def _package_names(folder: str) -> tuple[str, ...]:
    """What an image really installs, read from the same pinned file its Dockerfile uses, so the two cannot drift apart."""
    root = IMAGES_DIR / folder
    if (root / "package.json").is_file():
        return tuple(sorted(json.loads((root / "package.json").read_text(encoding="utf-8"))["dependencies"]))
    if not (root / "requirements.txt").is_file():  # an installation without the image sources: nothing can be built from it either
        return ()
    lines = (root / "requirements.txt").read_text(encoding="utf-8").splitlines()
    return tuple(sorted(line.split("==")[0].lower() for line in lines if "==" in line and not line.startswith("#")))


_COMMON_FAILURES = ("a non-zero exit code", "no test ran", "output the parser cannot read", "the time, memory, output or process limit", "a dependency the runtime does not provide")
_PYTHON_ACCEPTANCE = ("python-unittest", APPROVED_COMMANDS["python-unittest"].argv)  # run at the staged folder's root
RECIPES: dict[str, Recipe] = {
    "python-cli": Recipe(
        "python-unittest", "python-cli", APPROVED_COMMANDS["python-unittest"].argv, False, UNITTEST, None,
        Runtime("python:3.12-alpine", True, ("python standard library",), "512m", 1.0, 128, 120.0), _COMMON_FAILURES,
        "the same command, in a separate folder holding the candidate without its own tests and the evaluator's files", acceptance_job=_PYTHON_ACCEPTANCE,
    ),
    "python-fastapi": Recipe(
        "fastapi-pytest", "python-fastapi", ("python", "-I", "-B", "-m", "pytest", f"--config-file={PYTEST_CONFIG}", "-p", "no:cacheprovider", "-v", "--color=no"), True, PYTEST, "requirements.txt",
        Runtime("devpilot/verify-fastapi:1", False, ("fastapi", "starlette", "pydantic", "httpx", "anyio", "uvicorn", "pytest", "python-dotenv"), "1g", 1.0, 256, 180.0),
        _COMMON_FAILURES, "python -I -B -m unittest in the same image, so the evaluator's tests can import FastAPI's TestClient",
        folder_args=(f"--rootdir={SLOT}", f"--confcutdir={SLOT}", f"--override-ini=pythonpath={SLOT}", SLOT), acceptance_job=_PYTHON_ACCEPTANCE,
        whole_project=True, image_folder="verify-fastapi",
    ),
    # Asks for more than the settings' defaults (1g, 1 CPU, 256 processes), so it gets the defaults until a person decides
    # otherwise, after measuring on Docker (docs/DOCKER_READINESS.md §4.1).
    "react-vite": Recipe(
        "react-vitest", "react-vite", ("node", VITEST_RUNNER), True, VITEST_JSON, "package.json",
        Runtime("devpilot/verify-react:1", False, _package_names("verify-react"), "2g", 2.0, 512, 300.0),
        _COMMON_FAILURES, "the evaluator's frozen Vitest files for this component, by the same runner with --acceptance; the Python suite runs in the FastAPI image",
        acceptance_job=("react-acceptance", ("node", VITEST_RUNNER, SLOT, "--acceptance")), image_folder="verify-react",
    ),
}  # fmt: skip


_STAGE_FAILURES = ("a failed lint, type-check, build or notebook stage", *_COMMON_FAILURES)


def _staged(stack: str, profile: str, image: str, manifest: str | None, provides: tuple[str, ...], *, memory: str = "2g", cpus: float = 2.0, pids: int = 512, seconds: float = 600.0,
            tmp_mb: int = 512, tmp_exec: bool = False) -> Recipe:  # fmt: skip
    """A stack verified by the shared stage runner: lint, type-check, build, then its tests."""
    python = profile == "python"
    return Recipe(
        f"{stack}-stages", stack, ("python3", "-I", STAGE_RUNNER, profile), True, STAGES, manifest,
        Runtime(f"devpilot/{image}:1", False, provides, memory, cpus, pids, seconds, tmp_mb=tmp_mb, tmp_exec=tmp_exec, open_files=4_096), _STAGE_FAILURES,
        "python -I -B -m unittest in the same image" if python else "none: an evaluator's Python suite needs a Python stack",
        acceptance_job=_PYTHON_ACCEPTANCE if python else None, whole_project=True, image_folder=image,
    )  # fmt: skip


RECIPES |= {
    "python-app": _staged("python-app", "python", "verify-python", "requirements.txt", _package_names("verify-python"), memory="1g"),
    "python-ml": _staged("python-ml", "python", "verify-ml", "requirements.txt", _package_names("verify-ml")),
    "python-dl": _staged("python-dl", "python", "verify-dl", "requirements.txt", (*_package_names("verify-ml"), "torch", "torchvision"), memory="3g", tmp_mb=1_024),
    "python-rag": _staged("python-rag", "python", "verify-rag", "requirements.txt", _package_names("verify-rag")),
    "node-app": _staged("node-app", "node", "verify-node", "package.json", _package_names("verify-node"), memory="1g"),
    "next-app": _staged("next-app", "next", "verify-next", "package.json", _package_names("verify-next"), memory="3g", tmp_mb=1_024),
    "cpp-cmake": _staged("cpp-cmake", "cpp", "verify-cpp", None, ("the C and C++ standard libraries",), memory="1g", tmp_exec=True),
}
# Runtimes built and self-tested on this computer, by stack: the image's full ID. Empty until app/cli/stackruntime.py loads them.
_LOCAL_RUNTIMES: dict[str, str] = {}


def approve_runtime(stack: str, image_id: str) -> None:
    """Use this exact image for the stack in this process. Only for an image that passed its self-test here."""
    recipe = RECIPES.get(stack)
    if recipe is None or recipe.image_folder is None:
        raise RecipeError(f"{stack} has no runtime that can be built here")
    approve_local_image(f"local-{stack}", image_id)
    _LOCAL_RUNTIMES[stack] = image_id


def forget_local_runtimes() -> None:
    for stack in list(_LOCAL_RUNTIMES):
        APPROVED_IMAGES.pop(f"local-{stack}", None)
        del _LOCAL_RUNTIMES[stack]


def image_of(recipe: Recipe) -> str:
    """The image a job uses: the one approved on this computer, or the recipe's own reference."""
    return _LOCAL_RUNTIMES.get(recipe.stack, recipe.runtime.image)


def recipe_for(stack: str) -> Recipe | None:
    return RECIPES.get(stack)


# A static site has no one-container recipe: it is verified by app.verification.web (DevPilot's server, HTTP and asset checks,
# a real browser, and the run's browser acceptance checks frozen before any code existed, all with no network). The engine runs
# that path as its VERIFYING step (tools/adapters/coding.py, verification/backends.py). It was enabled after the whole pipeline
# passed with the real Docker verifier and Chromium: tests/integration/test_website_pipeline_docker.py, in which a broken
# candidate failed one frozen check in the browser, was repaired by the bounded recovery and then passed and was delivered.
# What that proves and what it does not: GPT and the coding provider were scripted there; the first real, approved paid build
# is still to come (docs/WEBSITES_AND_REPOSITORIES.md). A static site is still refused unless the verifier image passed its
# self-test on this computer. React + Vite keeps its react-vitest recipe below (its runtime is not built or approved).
WEB_ENGINE_WIRED = True
WEB_STACKS = ("static-html",)


def _web_readiness(stack: str) -> tuple[bool, str]:
    from app.verification.web import approved_image_ids

    if not approved_image_ids():
        return False, "the website verifier (devpilot/verify-web) has not been built and self-tested on this computer: run `devpilot setup --web`"
    if not WEB_ENGINE_WIRED:
        return False, ("the website verifier is self-tested here, but the build engine cannot yet run it as a complete verified build: "
                       "independent browser acceptance, component integration and a real approved build remain unverified. "
                       "Existing sites can be checked with `devpilot verify-site`")  # fmt: skip
    return True, f"{stack} is verified in the self-tested devpilot/verify-web image: built-in browser checks plus independent acceptance checks frozen before coding"


def readiness(stack: str, *, component: bool = False) -> tuple[bool, str]:
    """Whether this stack's work can be verified now, and if not, exactly why. `component`: it is one part of a multi-stack
    plan. Only React differs: alone it is a website, judged in a real browser, and as a part its own component tests judge it."""
    if stack in WEB_STACKS:
        return _web_readiness(stack)
    if stack == "react-vite" and not component:
        ok, why = _web_readiness(stack)
        if ok or stack in _LOCAL_RUNTIMES:
            return ok, why
    recipe = RECIPES.get(stack)
    if stack in _LOCAL_RUNTIMES and recipe is not None:
        return True, f"{recipe.name} runs in {recipe.runtime.image}, built and self-tested on this computer"
    if recipe is None:
        return False, f"no verification recipe exists for stack {stack}"
    if not recipe.runtime.approved:
        how = f": run `devpilot setup --stack {stack}`" if recipe.image_folder is not None else ""
        return False, f"the {recipe.name} recipe needs the {recipe.runtime.image} runtime, which is defined but not built or approved{how}"
    try:
        approved_image(recipe.runtime.image)
    except SandboxPolicyError:
        return False, f"the {recipe.name} recipe's runtime {recipe.runtime.image} is not on the sandbox's approved image list"
    return True, f"{recipe.name} runs in {recipe.runtime.image}"


def _filled(recipe: Recipe, args: tuple[str, ...], folder: str | None) -> tuple[str, ...]:
    if folder is None and recipe.whole_project:  # a plan without components: the project itself is the component
        return tuple(a.replace(SLOT, WORKSPACE_TARGET) for a in args)
    if folder is None or not FOLDER.fullmatch(folder):
        raise RecipeError(f"{recipe.name} runs in a component folder named like 'backend'; {folder!r} is not one")
    target = f"{WORKSPACE_TARGET}/{folder}"
    return tuple(a.replace(SLOT, target) for a in args)


def command_for(recipe: Recipe, folder: str | None) -> tuple[str, ...]:
    """The exact argument list. The folder must be one plain level, as the plan gate allows."""
    if not recipe.takes_folder:
        return recipe.argv
    return (*recipe.argv, *_filled(recipe, recipe.folder_args, folder))


def recipe_spec(recipe: Recipe, folder: str | None, root: Path, settings: Settings) -> ExecSpec:
    """One component's test job: the recipe's fixed command, its runtime's image, its limits capped by the settings."""
    return _job(recipe, recipe.name, command_for(recipe, folder), root, settings)


def _job(recipe: Recipe, command: str, argv: tuple[str, ...], root: Path, settings: Settings) -> ExecSpec:
    r = recipe.runtime
    return build_job(command, image_of(recipe), argv, root, settings, r.limits, tmp_mb=r.tmp_mb, tmp_exec=r.tmp_exec, open_files=r.open_files)


def acceptance_spec(recipe: Recipe, folder: str | None, root: Path, settings: Settings) -> ExecSpec:
    """The evaluator's suite in this recipe's runtime, over the staged folder at `root`."""
    if recipe.acceptance_job is None:
        raise RecipeError(f"{recipe.name} has no way to run an acceptance suite")
    command, argv = recipe.acceptance_job
    args = _filled(recipe, argv, folder) if any(SLOT in a for a in argv) else argv
    return _job(recipe, command, args, root, settings)


def dependency_problems(recipe: Recipe, files: Mapping[str, bytes], folder: str | None) -> list[str]:
    """Dependencies the project declares that the runtime does not provide. Read only; nothing is installed."""
    if recipe.manifest is None:
        return []
    rel = f"{folder}/{recipe.manifest}" if folder else recipe.manifest
    data = files.get(rel)
    if data is None:
        return [f"{rel} is missing"]
    text = data.decode("utf-8", errors="replace")
    if recipe.manifest == "package.json":
        try:
            manifest = json.loads(text)
        except ValueError:
            return [f"{rel} is not valid JSON"]
        names = {*(manifest.get("dependencies") or {}), *(manifest.get("devDependencies") or {})}
    elif recipe.manifest == "requirements.txt":
        names = {re.split(r"[\s<>=!~;\[]", line.strip(), maxsplit=1)[0].lower() for line in text.splitlines() if line.strip() and not line.lstrip().startswith(("#", "-"))}
    else:
        names = set(tomllib.loads(text).get("project", {}).get("dependencies", []))
    missing = sorted(n for n in names if n.lower() not in {p.lower() for p in recipe.runtime.provides})
    return [f"{rel} needs {', '.join(missing)}, which {recipe.runtime.image} does not provide"] if missing else []


_PYTEST_CASE = re.compile(r"^(?P<file>[^\s:]+\.py)::(?:(?P<cls>\w+)::)?(?P<name>\w+)(?:\[[^\]]*\])? (?P<outcome>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)", re.MULTILINE)
_PYTEST_SUMMARY = re.compile(r"^=+ (?P<body>.+?) in [\d.]+s(?: \([^)]*\))? =+$", re.MULTILINE)


def parse_pytest(output: str) -> TestCounts:
    summary = list(_PYTEST_SUMMARY.finditer(output))
    if not summary:
        return TestCounts(readable=False)
    counts = {kind: int(n) for n, kind in re.findall(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed)", summary[-1]["body"])}
    passed, failed = [], []
    for case in _PYTEST_CASE.finditer(output):
        (passed if case["outcome"] in ("PASSED", "XFAIL") else failed if case["outcome"] in ("FAILED", "ERROR", "XPASS") else []).append(case["name"])
    errors = counts.get("error", 0) + counts.get("errors", 0)
    ran = counts.get("passed", 0) + counts.get("failed", 0) + errors + counts.get("skipped", 0) + counts.get("xfailed", 0) + counts.get("xpassed", 0)
    return TestCounts(True, ran, counts.get("failed", 0) + counts.get("xpassed", 0), errors, counts.get("skipped", 0), tuple(passed), tuple(failed), summary[-1]["body"])


def parse_vitest_json(output: str) -> TestCounts:
    start = output.find("{")
    try:
        data = json.loads(output[start:]) if start >= 0 else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or "numTotalTests" not in data:
        return TestCounts(readable=False)
    passed, failed = [], []
    for suite in data.get("testResults", []):
        for case in suite.get("assertionResults", []):
            (passed if case.get("status") == "passed" else failed if case.get("status") == "failed" else []).append(title_name(case.get("fullName") or case.get("title", "")))
    return TestCounts(True, int(data["numTotalTests"]), int(data.get("numFailedTests", 0)), 0, int(data.get("numPendingTests", 0)), tuple(passed), tuple(failed),
                      f"{data.get('numPassedTests', 0)} passed, {data.get('numFailedTests', 0)} failed")  # fmt: skip


def parse_stages(output: str) -> tuple[TestCounts, list[dict[str, Any]]]:
    """The stage runner's own last line. The project's output never reaches this stream, so a line it printed is not taken for it."""
    line = next((x for x in reversed(output.splitlines()) if x.startswith(STAGE_MARKER)), None)
    try:
        data = json.loads(line[len(STAGE_MARKER):]) if line is not None else None
        stages = [s for s in data["stages"] if isinstance(s, dict)]
        tests = data["tests"]
        if tests is None:
            return TestCounts(readable=False), stages
        names = {k: tuple(_test_name(str(n)) for n in tests[k]) for k in ("passed", "failed")}
        counts = TestCounts(True, int(tests["ran"]), int(tests["failures"]), int(tests["errors"]), int(tests["skipped"]), names["passed"], names["failed"],
                            f"{len(names['passed'])} passed, {len(names['failed'])} failed")  # fmt: skip
        return counts, stages
    except (ValueError, KeyError, TypeError):
        return TestCounts(readable=False), []


def _test_name(name: str) -> str:
    """A Python test keeps its name without its parameters; a title such as `AC-001 adds two numbers` becomes one."""
    plain = name.split("[", 1)[0]
    return plain if re.fullmatch(r"\w+", plain) else title_name(name)


def judge_recipe(recipe: Recipe, result: ExecResult) -> VerificationResult:
    """One component's run, judged by its recipe's parser. Every way of not knowing is NOT_RUN or FAILED, never PASSED."""
    tail = (result.stdout + result.stderr)[-4_000:]
    base = {"exec_status": result.status.value, "exit_code": result.exit_code, "output_tail": tail, "container": result.container, "duration_ms": result.duration_ms, "cleanup": result.cleanup}
    if result.status in (ExecStatus.UNAVAILABLE, ExecStatus.ERROR, ExecStatus.CANCELLED):
        return VerificationResult(Verdict.NOT_RUN, result.detail or f"the sandbox ended with {result.status.value}", counts=TestCounts(readable=False), criteria=(), **base)
    stages: list[dict[str, Any]] = []
    if recipe.result_format == STAGES:
        counts, stages = parse_stages(result.stdout)
        if stages:  # the failed stage's own output, not the runner's summary line
            broken = [s for s in stages if s.get("ok") is not True]
            base["output_tail"] = "\n".join(f"[{s.get('name')} failed]\n{s.get('output')}" for s in broken)[-4_000:] or f"every stage passed: {', '.join(str(s.get('name')) for s in stages)}"
    else:
        counts = parse(recipe, result.stdout, result.stderr)
    reason = None
    if result.status not in (ExecStatus.SUCCEEDED, ExecStatus.FAILED):
        reason = result.detail or f"the tests ended with {result.status.value}"
    elif (failed_stage := next((str(s.get("name")) for s in stages if s.get("ok") is not True and s.get("name") != "tests"), None)) is not None:
        reason = f"the {failed_stage} stage failed, so the tests were not run"
        counts = TestCounts(readable=False)
    elif not counts.readable:
        reason = f"the {recipe.name} output could not be read"
    elif counts.ran == 0:
        reason = "no tests ran"
    elif result.status is ExecStatus.FAILED or result.exit_code != 0 or counts.failures or counts.errors:
        reason = f"{counts.failures} failed and {counts.errors} errored of {counts.ran} tests"
    return VerificationResult(Verdict.PASSED if reason is None else Verdict.FAILED, reason or "every test passed", counts=counts, criteria=(), **base)


def parse(recipe: Recipe, stdout: str, stderr: str) -> TestCounts:
    if recipe.result_format == UNITTEST:
        return parse_unittest(stderr)
    if recipe.result_format == PYTEST:
        return parse_pytest(stdout)
    return parse_vitest_json(stdout)
