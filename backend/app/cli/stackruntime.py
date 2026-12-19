"""`devpilot setup --stack`: build a stack's verification image, prove it on known projects, and only then approve it here.

The same rule as for the website verifier: an image is trusted by its exact ID, on this computer, after the real sandbox has run
it on projects that must pass and projects that must fail, each for the expected reason. A rebuilt or replaced image loses its
approval until it passes again. Building downloads packages; nothing is sent to a model.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.cli.paths import Paths
from app.config import Settings
from app.sandbox.docker_cli import SandboxError
from app.sandbox.runner import DockerSandbox, SandboxRunner
from app.verification import recipes
from app.verification.recipes import IMAGES_DIR, RECIPES, Recipe
from app.verification.results import Verdict
from app.verification.stack_fixtures import FIXTURES

Runner = Callable[..., subprocess.CompletedProcess[str]]
Say = Callable[[str], None]
APPROVALS = "approved-stack-runtimes.json"
_BASES = {"python-dl": "python-ml"}  # built on top of another stack's image
_OWN_CONTEXT = frozenset({"python-fastapi", "react-vite"})  # its Dockerfile copies from its own folder


class StackRuntimeError(Exception):
    pass


def buildable() -> list[str]:
    return [stack for stack, recipe in RECIPES.items() if recipe.image_folder is not None]


def _recipe(stack: str) -> Recipe:
    if stack not in buildable():
        raise StackRuntimeError(f"{stack!r} is not one of: {', '.join(buildable())} (or `all`)")
    return RECIPES[stack]


def _docker(args: list[str], *, run: Runner, timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        return run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError as exc:
        raise StackRuntimeError("docker was not found: install Docker Desktop and start it") from exc
    except subprocess.TimeoutExpired as exc:
        raise StackRuntimeError(f"`docker {args[0]}` did not finish in {timeout / 60:.0f} minutes") from exc


def image_id(recipe: Recipe, *, run: Runner = subprocess.run) -> str | None:
    done = _docker(["image", "inspect", "--format", "{{.Id}}", recipe.runtime.image], run=run, timeout=60)
    value = done.stdout.strip()
    return value if done.returncode == 0 and re.fullmatch(r"sha256:[0-9a-f]{64}", value) else None


def build_image(stack: str, *, run: Runner = subprocess.run, say: Say = print) -> None:
    recipe = _recipe(stack)
    base = _BASES.get(stack)
    if base is not None and image_id(RECIPES[base], run=run) is None:
        build_image(base, run=run, say=say)
    assert recipe.image_folder is not None
    folder = IMAGES_DIR / recipe.image_folder
    context = folder if stack in _OWN_CONTEXT else IMAGES_DIR
    say(f"Building {recipe.runtime.image} (the first time downloads its packages; this can take several minutes)…")
    done = _docker(["build", "-t", recipe.runtime.image, "-f", str(folder / "Dockerfile"), str(context)], run=run, timeout=3_600)
    if done.returncode != 0:
        tail = "\n".join((done.stdout + done.stderr).strip().splitlines()[-10:])
        raise StackRuntimeError(f"docker build failed:\n{tail}")


def self_test(stack: str, sandbox: SandboxRunner, settings: Settings, *, work: Path, say: Say = print) -> list[dict[str, Any]]:
    """Every fixture through the real sandbox with the recipe's own command and limits. Raises unless each is judged correctly."""
    recipe, results = _recipe(stack), []
    for fixture in FIXTURES[stack]:
        work.mkdir(parents=True, exist_ok=True)
        part = None if recipe.whole_project else "web"  # a runtime that only ever verifies a component gets one
        folder = Path(tempfile.mkdtemp(prefix="selftest-", dir=work))
        try:
            folder.chmod(0o755)  # the sandbox's user is not this one
            for rel, text in fixture.files.items():
                target = folder / (part or "") / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8", newline="\n")
            try:
                result = recipes.judge_recipe(recipe, sandbox.run(recipes.recipe_spec(recipe, part, folder, settings)))
            except SandboxError as exc:
                raise StackRuntimeError(str(exc)) from exc
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        say(f"  {fixture.label}: {result.verdict.value}, {result.reason} ({result.duration_ms / 1000:.0f} s)")
        right = result.verdict is Verdict.PASSED if fixture.must_pass else result.verdict is Verdict.FAILED and fixture.says in result.reason
        if not right:
            wanted = "pass" if fixture.must_pass else f"fail with “{fixture.says}”"
            raise StackRuntimeError(f"the {fixture.label} should {wanted}, but: {result.verdict.value}, {result.reason}\n{result.output_tail[-1_500:]}")
        results.append({"fixture": fixture.label, "must_pass": fixture.must_pass, "verdict": result.verdict.value, "reason": result.reason})
    return results


def _read(paths: Paths) -> dict[str, Any]:
    try:
        data = json.loads((paths.home / APPROVALS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def sandbox_settings(paths: Paths) -> Settings:
    """The sandbox limits a build of this installation uses, so the self-test proves the image under the same ones."""
    from app.cli.tiered import tiered_settings
    from app.cli.userconfig import UserConfig

    return tiered_settings(paths, UserConfig(), cap_usd=0.01)


def setup_stack(paths: Paths, stack: str, *, run: Runner = subprocess.run, rebuild: bool = False, say: Say = print, sandbox: SandboxRunner | None = None) -> str:
    recipe = _recipe(stack)
    if rebuild or image_id(recipe, run=run) is None:
        build_image(stack, run=run, say=say)
    found = image_id(recipe, run=run)
    if found is None:
        raise StackRuntimeError(f"{recipe.runtime.image} is not present after the build")
    settings = sandbox_settings(paths)
    recipes.approve_runtime(stack, found)  # for this process only, so the sandbox may run it; recorded only after it passes
    say(f"Self-testing {recipe.runtime.image} ({found[:19]}…):")
    try:
        results = self_test(stack, sandbox or DockerSandbox.from_settings(settings), settings, work=paths.work / "stack-selftest", say=say)
    except StackRuntimeError:
        recipes.forget_local_runtimes()
        raise
    approved = _read(paths) | {stack: {"image_id": found, "tag": recipe.runtime.image, "approved_at": datetime.now(UTC).isoformat(timespec="seconds"), "self_test": results}}
    paths.home.mkdir(parents=True, exist_ok=True)
    (paths.home / APPROVALS).write_text(json.dumps(approved, indent=2) + "\n", encoding="utf-8")
    say(f"{stack} can now be built and verified on this computer.")
    return found


def load_approvals(paths: Paths, say: Say | None = None, *, run: Runner = subprocess.run) -> list[str]:
    """Approve, for this process, every recorded runtime whose image is still exactly the one that passed."""
    loaded = []
    for stack, record in sorted(_read(paths).items()):
        if stack not in buildable() or not isinstance(record, dict):
            continue
        try:
            current = image_id(RECIPES[stack], run=run)
        except StackRuntimeError as exc:
            if say is not None:
                say(f"Stack runtimes: {exc}")
            return loaded
        if current is not None and current == record.get("image_id"):
            recipes.approve_runtime(stack, current)
            loaded.append(stack)
        elif say is not None:
            say(f"{stack}: its image was rebuilt or removed since it passed its self-test. Run `devpilot setup --stack {stack}` again.")
    return loaded
