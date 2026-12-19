"""The staged runtimes: detection, templates, the stage runner's result, the plan-to-sandbox path, and image approval. Docker is faked;
tests/integration/test_stack_runtimes_docker.py runs the real images."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app.cli import stackruntime
from app.cli.paths import paths as make_paths
from app.cli.request import classify, decide
from app.coding.simulated import ScriptedAttempt
from app.db.models import RunState
from app.orchestrator.fake_llm import call
from app.sandbox import policy
from app.sandbox.docker_cli import build_create_args
from app.sandbox.fake import FakeSandbox
from app.sandbox.spec import ExecResult, ExecSpec, ExecStatus
from app.stacks import templates
from app.tools.adapters import coding as coding_tools
from app.stacks.catalog import StackCatalog
from app.stacks.detect import detect
from app.verification import recipes
from app.verification.artifact import name_rule
from app.verification.results import Verdict
from app.verification.stack_fixtures import FIXTURES
from app.verification.static_checks import check_files
from tests.helpers import make_settings
from tests.unit.test_coding_tools import Rig, finish, generate, pause, submit

IMAGE = "sha256:" + "b" * 64
STAGED = [s for s, r in recipes.RECIPES.items() if r.result_format == recipes.STAGES]


@pytest.fixture(autouse=True)
def _no_approvals_left() -> Iterator[None]:
    yield
    recipes.forget_local_runtimes()


def staged(*stages: tuple[str, bool], passed: list[str] | None = None, failed: list[str] | None = None, noise: str = "") -> str:
    tests = None if passed is None else {"ran": len(passed) + len(failed or []), "failures": len(failed or []), "errors": 0, "skipped": 0, "passed": passed, "failed": failed or []}
    return f"{noise}\n{recipes.STAGE_MARKER}" + json.dumps({"stages": [{"name": n, "ok": ok, "output": f"output of {n}"} for n, ok in stages], "tests": tests}) + "\n"


def result(stdout: str, code: int = 0) -> ExecResult:
    return ExecResult(ExecStatus.SUCCEEDED if code == 0 else ExecStatus.FAILED, "c", "n", exit_code=code, stdout=stdout, cleanup="removed")


# --- Detection, templates and the catalog --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "stack"),
    [
        ("Build a blog with Next.js and Tailwind", "next-app"), ("A REST API with Express and TypeScript for invoices", "node-app"), ("Write a C++ matrix library with tests", "cpp-cmake"),
        ("Train a CNN on CIFAR-like images in PyTorch", "python-dl"), ("A LightGBM credit risk pipeline with a notebook", "python-ml"), ("A RAG pipeline over our PDF documents with FAISS", "python-rag"),
        ("A GraphQL API in Python backed by Postgres", "python-app"), ("Create a python tool that converts csv files to json", None), ("A landing page for a bakery", None),
        ("Create a RAG-enabled website that answers questions about my PDFs", None), ("An express delivery tracker for a courier", None),
    ],
)  # fmt: skip
def test_a_stack_is_named_only_on_strong_evidence(text: str, stack: str | None) -> None:
    assert detect(text) == stack


def test_a_detected_stack_is_declined_with_the_command_that_enables_it_and_accepted_once_approved() -> None:
    request = classify("Build a customer portal with Next.js")
    before = decide(request)
    assert not before.accepted and before.stack == "next-app" and "devpilot setup --stack next-app" in before.reason
    recipes.approve_runtime("next-app", IMAGE)
    assert decide(request).accepted and "next-app" in StackCatalog.load().describe() and "can be built and tested now: yes" in next(x for x in StackCatalog.load().describe().splitlines() if x.startswith("- next-app"))


def test_a_command_line_tool_about_a_web_framework_is_not_built_as_a_website() -> None:
    assert decide(classify("A command-line tool that compares Next.js release notes")).stack == "python-cli"


def test_every_staged_stack_is_complete() -> None:
    catalog = StackCatalog.load()
    for stack in STAGED:
        entry, recipe = catalog.get(stack), recipes.RECIPES[stack]
        assert entry is not None and entry.notes and entry.template in templates.available() and recipe.runtime.provides
        assert (recipes.IMAGES_DIR / str(recipe.image_folder) / "Dockerfile").is_file()
        fixtures = FIXTURES[stack]
        assert any(f.must_pass for f in fixtures) and any(not f.must_pass and f.says for f in fixtures)
        for fixture in fixtures:
            files = {p: t.encode() for p, t in fixture.files.items()}
            assert recipes.dependency_problems(recipe, files, None) == [], fixture.label


@pytest.mark.parametrize("template", templates.available())
def test_templates_parse_render_and_can_be_delivered(template: str) -> None:
    files = templates.render(template, project_name='My "App" <x> & Co: v2')
    assert {"README.md", ".gitignore", ".dockerignore"} <= set(files) and not any("{{" in t for t in files.values())
    assert check_files(files) == [] and all(name_rule(p) is None for p in files)
    assert ".env\n" in files[".gitignore"] and "!.env.example" in files[".gitignore"]


# --- The result ----------------------------------------------------------------------------------------------------


def test_a_pass_needs_every_stage_and_every_test() -> None:
    recipe = recipes.RECIPES["node-app"]
    good = recipes.judge_recipe(recipe, result(staged(("types", True), ("tests", True), passed=["AC-001 adds two", "test_ac_002_x[1-2]"])))
    assert good.verdict is Verdict.PASSED and good.counts.passed_names == ("ac_001_adds_two", "test_ac_002_x")
    broken = recipes.judge_recipe(recipe, result(staged(("types", False)), 1))
    assert broken.verdict is Verdict.FAILED and broken.reason == "the types stage failed, so the tests were not run" and "output of types" in broken.output_tail
    failing = recipes.judge_recipe(recipe, result(staged(("tests", False), passed=["a"], failed=["AC-002 b"]), 1))
    assert failing.verdict is Verdict.FAILED and failing.counts.failed_names == ("ac_002_b",) and "1 failed" in failing.reason


@pytest.mark.parametrize("stdout", ["", "DEVPILOT-STAGES {broken", 'DEVPILOT-STAGES {"stages": []}', 'DEVPILOT-STAGES {"stages": [], "tests": {"ran": 1}}', staged(("tests", True), passed=[])])
def test_a_result_that_cannot_be_read_or_ran_nothing_never_passes(stdout: str) -> None:
    assert recipes.judge_recipe(recipes.RECIPES["python-app"], result(stdout)).verdict is Verdict.FAILED


def test_the_stage_runner_reports_stages_and_tests_without_any_network(tmp_path: Path) -> None:
    """The runner itself, outside a container, on the Python profile this test environment can run."""
    runner = (recipes.IMAGES_DIR / "common" / "stage_runner.py").read_text(encoding="utf-8")
    work = tmp_path / "work"
    runner = runner.replace('Path("/tmp/project")', f"Path({str(work)!r})").replace('Path("/tmp/junit.xml")', f"Path({str(tmp_path / 'j.xml')!r})").replace('f"/tmp/stage-', f'f"{tmp_path.as_posix()}/stage-')
    runner = runner.replace("/opt/verify/pytest.ini", (recipes.IMAGES_DIR / "common" / "pytest.ini").as_posix())
    script = tmp_path / "runner.py"
    script.write_text(runner, encoding="utf-8")
    import shutil

    if shutil.which("ruff") is None and not (Path(sys.executable).parent / "ruff").exists():
        pytest.skip("ruff is in the images, and not installed here")
    import os

    env = {**os.environ, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    for body, code, verdict in (("assert add(2, 3) == 5", 0, Verdict.PASSED), ("print('DEVPILOT-STAGES {}')\n    assert add(2, 3) == 6", 1, Verdict.FAILED)):
        source = tmp_path / f"p{code}"
        (source / "tests").mkdir(parents=True)
        (source / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (source / "tests" / "test_calc.py").write_text(f"from calc import add\n\n\ndef test_ac_001_adds():\n    {body}\n", encoding="utf-8")
        shutil.rmtree(work, ignore_errors=True)
        done = subprocess.run([sys.executable, "-I", str(script), "python", str(source)], capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
        assert done.returncode == code, done.stdout + done.stderr
        judged = recipes.judge_recipe(recipes.RECIPES["python-app"], result(done.stdout, code))
        assert judged.verdict is verdict and judged.counts.ran == 1  # a marker the project prints is captured, so it cannot forge the result


# --- Container arguments -------------------------------------------------------------------------------------------


def test_a_build_job_gets_a_larger_tmp_and_keeps_every_other_protection(tmp_path: Path) -> None:
    recipes.approve_runtime("cpp-cmake", IMAGE)
    settings = make_settings(tmp_path)
    args = build_create_args(recipes.recipe_spec(recipes.RECIPES["cpp-cmake"], None, tmp_path, settings), settings)
    joined = " ".join(args)
    assert IMAGE in args and args[-4:] == ["-I", recipes.STAGE_RUNNER, "cpp", "/workspace"]
    assert "/tmp:rw,exec,nosuid,nodev,size=512m,mode=1777" in args and all(x in joined for x in ("--network none", "--cap-drop ALL", "--read-only", "no-new-privileges", "--user 65534:65534", "readonly"))
    plain = build_create_args(recipes.recipe_spec(recipes.RECIPES["python-cli"], None, tmp_path, settings), settings)
    assert "/tmp:rw,noexec,nosuid,nodev,size=64m" in plain and "nofile=256:256" in plain


def test_only_a_full_image_id_is_ever_approved() -> None:
    for bad in ("devpilot/verify-node:1", "sha256:abc", IMAGE.upper()):
        with pytest.raises(policy.SandboxPolicyError):
            recipes.approve_runtime("node-app", bad)
    with pytest.raises(recipes.RecipeError):
        recipes.approve_runtime("python-cli", IMAGE)


# --- A whole run ---------------------------------------------------------------------------------------------------

ANALYSIS = {"summary": "An API.", "requirements": [{"code": "R-001", "text": "Answer a health check", "kind": "functional"}], "assumptions": [], "ambiguities": []}
PLAN = {"stack": "node-app", "stack_rationale": "Express was asked for.", "summary": "One service.", "components": None, "tasks": [
    {"title": "Write the API", "description": "The app and its test.", "capability": "code_generation", "requirement_refs": ["R-001"], "component": None, "depends_on": [],
     "features": {"language": "javascript", "framework": "express", "multi_file": True, "size": "small"}}]}  # fmt: skip
CRITERIA = {"criteria": [{"code": "AC-001", "given": "a running app", "when": "GET /health", "then": "it answers ok", "priority": "MUST", "method": "api", "requirement_refs": ["R-001"], "browser": None}]}
APP = ScriptedAttempt({"src/app.js": "export const ok = true;\n", "test/app.test.js": "// test\n"})


@pytest.fixture(autouse=True)
def _keep_briefs(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    sent: list[str] = []
    original = coding_tools.build_brief
    monkeypatch.setattr(coding_tools, "build_brief", lambda spec: sent.append(original(spec)) or sent[-1])
    _SENT[:] = [sent]
    yield


_SENT: list[list[str]] = []


def briefs(_rig: Rig) -> list[str]:
    return _SENT[0]


def opening() -> list[Any]:
    return [call("submit_analysis", ANALYSIS), call("submit_plan", PLAN), call("submit_criteria", CRITERIA)]


def test_a_single_component_plan_is_scaffolded_verified_by_its_recipe_and_delivered(tmp_path: Path) -> None:
    recipes.approve_runtime("node-app", IMAGE)
    r = Rig(tmp_path, *opening(), generate(1), submit(), finish(), coding=[APP], sandbox=FakeSandbox(lambda _s: result(staged(("types", True), ("tests", True), passed=["AC-001 answers ok"]))))
    assert r.advance().state is RunState.COMPLETED
    spec: ExecSpec = r.sandbox.specs[0]
    assert spec.image == IMAGE and spec.argv == ("python3", "-I", recipes.STAGE_RUNNER, "node", "/workspace")
    delivered = r.h.workspace.list_files(r.project_id)
    assert {"package.json", "Dockerfile", ".gitignore", ".env.example", "src/app.js"} <= set(delivered)
    assert r.h.workspace.read_text(r.project_id, "README.md") == "the user's file\n"  # a template never replaces a file
    brief = briefs(r)[0]
    assert "node:test" in brief and "Packages available to the tests" in brief and "express" in brief and "unittest" not in brief


def test_a_package_the_runtime_lacks_is_sent_back_to_be_fixed_not_the_end_of_the_run(tmp_path: Path) -> None:
    recipes.approve_runtime("node-app", IMAGE)
    wanting = ScriptedAttempt({"package.json": json.dumps({"dependencies": {"left-pad": "1"}})})
    r = Rig(tmp_path, *opening(), generate(1), submit(), generate(1, "Do without left-pad."), submit("Again."), finish(), coding=[wanting, ScriptedAttempt({"package.json": '{"type": "module"}\n'})],
            sandbox=FakeSandbox(lambda _s: result(staged(("tests", True), passed=["AC-001 ok"]))))  # fmt: skip
    assert r.advance().state is RunState.COMPLETED and len(r.sandbox.specs) == 1
    refused = r.output("submit_implementation", 0)
    assert refused["ok"] is False and "left-pad" in json.dumps(refused)


def test_a_failed_build_stage_goes_to_repair_with_its_output(tmp_path: Path) -> None:
    recipes.approve_runtime("node-app", IMAGE)
    answers = iter([result(staged(("types", False)), 1), result(staged(("types", True), ("tests", True), passed=["AC-001 ok"]))])
    r = Rig(tmp_path, *opening(), generate(1), submit(), generate(1, "Fix the type."), submit("Again."), finish(), coding=[APP, ScriptedAttempt({"src/app.js": "export const ok = 1;\n"})], sandbox=FakeSandbox(lambda _s: next(answers)))
    assert r.advance().state is RunState.COMPLETED
    assert "output of types" in briefs(r)[1] and "the types stage failed" in briefs(r)[1]


def test_a_single_fastapi_service_can_be_verified(tmp_path: Path) -> None:
    """It had a recipe, but a plan without components never reached it: submitting always answered "no approved test command"."""
    recipes.approve_runtime("python-fastapi", IMAGE)
    plan = json.loads(json.dumps(PLAN).replace("node-app", "python-fastapi").replace('"javascript"', '"python"'))
    r = Rig(tmp_path, call("submit_analysis", ANALYSIS), call("submit_plan", plan), call("submit_criteria", CRITERIA), generate(1), submit(), pause(), coding=[ScriptedAttempt({"main.py": "x = 1\n", "requirements.txt": "fastapi\n"})],
            sandbox=FakeSandbox(lambda _s: result("tests/test_api.py::test_ac_001_ok PASSED [100%]\n===== 1 passed in 0.01s =====\n")))  # fmt: skip
    assert r.advance().state is RunState.DOCUMENTING and r.sandbox.specs[0].argv[-1] == "/workspace"


# --- Approval ------------------------------------------------------------------------------------------------------


class Docker:
    def __init__(self, image: str | None = None) -> None:
        self.image = image
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv[1] == "build":
            self.image = IMAGE
        return subprocess.CompletedProcess(argv, 0 if argv[1] == "build" or self.image else 1, f"{self.image or ''}\n", "")


def judge_like_a_real_image(spec: ExecSpec) -> ExecResult:
    files = {p.relative_to(spec.workspace_dir).as_posix(): p.read_text(encoding="utf-8") for p in spec.workspace_dir.rglob("*") if p.is_file()}
    fixture = next(f for f in FIXTURES["cpp-cmake"] if all(files.get(p) == t for p, t in f.files.items()))
    if fixture.must_pass:
        return result(staged(("build", True), ("tests", True), passed=["ac_001_adds"]))
    return result(staged(("build", False)) if "build" in fixture.says else staged(("tests", False), passed=[], failed=["ac_001_adds"]), 1)


def test_an_image_is_approved_only_after_it_judged_every_fixture_and_only_while_unchanged(tmp_path: Path) -> None:
    where, docker = make_paths(tmp_path / "home"), Docker()
    stackruntime.setup_stack(where, "cpp-cmake", run=docker, say=lambda _t: None, sandbox=FakeSandbox(judge_like_a_real_image))
    assert docker.calls[1][1] == "build" and recipes.readiness("cpp-cmake")[0]
    recipes.forget_local_runtimes()
    assert stackruntime.load_approvals(where, run=docker) == ["cpp-cmake"] and recipes.readiness("cpp-cmake")[0]
    recipes.forget_local_runtimes()
    said: list[str] = []
    docker.image = "sha256:" + "c" * 64
    assert stackruntime.load_approvals(where, said.append, run=docker) == [] and "rebuilt or removed" in said[0] and not recipes.readiness("cpp-cmake")[0]


def test_an_image_that_passes_a_broken_project_is_not_approved(tmp_path: Path) -> None:
    where = make_paths(tmp_path / "home")
    always = FakeSandbox(lambda _s: result(staged(("tests", True), passed=["x"])))
    with pytest.raises(stackruntime.StackRuntimeError, match="should fail with"):
        stackruntime.setup_stack(where, "cpp-cmake", run=Docker(IMAGE), say=lambda _t: None, sandbox=always)
    assert not recipes.readiness("cpp-cmake")[0] and not (where.home / stackruntime.APPROVALS).exists()
    with pytest.raises(stackruntime.StackRuntimeError, match="is not one of"):
        stackruntime.setup_stack(where, "cobol", run=Docker(IMAGE), say=lambda _t: None)
