"""The whole product, as a person runs it, with only the model's HTTP answers scripted: `devpilot build` in tiered mode plans, writes,
verifies in real containers, repairs and packages an Express API, and `devpilot publish` pushes it to a real git repository.
Opt-in (RUN_DOCKER_TESTS=true); needs the node-app image (`devpilot setup --stack node-app`)."""

from __future__ import annotations

import json
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.cli import build, stackruntime
from app.cli.paths import paths
from app.cli.publish import publish_command
from app.cli.userconfig import UserConfig, save
from app.repos.git_push import Target, push_project
from app.verification import recipes
from app.verification.stack_fixtures import FIXTURES
from tests.unit.test_cli_build import ScriptedIO
from tests.unit.test_stack_runtimes import ANALYSIS, CRITERIA, PLAN

pytestmark = pytest.mark.docker
GOOD = FIXTURES["node-app"][0].files
BROKEN = FIXTURES["node-app"][1].files["src/app.ts"]


class Gemini:
    """Answers like generativelanguage.googleapis.com: one call per request, chosen by the tools it is offered."""

    def __init__(self) -> None:
        self.models: list[str] = []
        self.prompts: list[str] = []
        self.writes = 0
        self.limited = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        model = request.url.path.rsplit("/", 1)[-1].split(":")[0]
        tools = {t["name"] for t in body["tools"][0]["functionDeclarations"]}
        state = body["systemInstruction"]["parts"][0]["text"]
        if model == "gemini-3.1-pro-preview":  # what a free-tier key really gets for a paid-only model
            return httpx.Response(429, json={"error": {"message": "quota", "details": [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}})
        if "write_files" in tools and not self.limited:  # a per-minute limit on the first coding request
            self.limited = True
            return httpx.Response(429, json={"error": {"message": "slow down", "details": [{"retryDelay": "40s"}]}})
        self.models.append(model)
        self.prompts.append(body["contents"][0]["parts"][0]["text"])
        name, arguments = self.decide(tools, state)
        return httpx.Response(200, json={"responseId": f"r{len(self.models)}", "usageMetadata": {"promptTokenCount": 2_000, "cachedContentTokenCount": 500, "candidatesTokenCount": 400},
                                         "candidates": [{"finishReason": "STOP", "content": {"parts": [{"functionCall": {"name": name, "args": arguments}}]}}]})  # fmt: skip

    def decide(self, tools: set[str], state: str) -> tuple[str, dict[str, Any]]:
        if "write_files" in tools:
            self.writes += 1
            files = {**GOOD, "src/app.ts": BROKEN} if self.writes == 1 else {"src/app.ts": GOOD["src/app.ts"]}
            return "write_files", {"files": [{"path": p, "content": t} for p, t in files.items()], "edits": [], "delete": [], "read_files": [], "done": True, "notes": "Wrote the API."}
        if "commit_message" in tools:
            return "commit_message", {"type": "feat", "scope": "api", "subject": "Add health check", "body": "Answers GET /health."}
        if "submit_analysis" in tools:
            return "submit_analysis", ANALYSIS
        if "submit_plan" in tools:
            return "submit_plan", PLAN
        if "submit_criteria" in tools:
            return "submit_criteria", CRITERIA
        if "finish" in tools:
            return "finish", {"summary": "A tested health check API."}
        if "REPAIRING" in state and self.writes == 1:
            return "generate_code", {"task_order": 1, "instructions": "Fix the type error."}
        if "[DONE]" in state or "REPAIRING" in state:
            return "submit_implementation", {"summary": "Built."}
        return "generate_code", {"task_order": 1, "instructions": "Write the API and its test."}


def test_a_gemini_key_alone_builds_repairs_verifies_packages_and_publishes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if stackruntime.image_id(recipes.RECIPES["node-app"]) is None or shutil.which("git") is None:
        pytest.skip("needs the node-app runtime image and git")
    where = paths(tmp_path / "home")
    where.ensure()
    config = UserConfig(routing="tiered", run_cap_usd=0.10)
    save(where.config, config)
    for name in ("OPENAI_API_KEY", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AIza" + "F" * 35)
    gemini = Gemini()
    from app.llm import wiring

    real = wiring.build_router

    def scripted(settings: Any, egress: Any, **_kw: Any) -> Any:
        router = real(settings, egress, http_client=httpx.Client(transport=httpx.MockTransport(gemini)))
        router._sleep = lambda _seconds: router._health.clear()  # a minute passes
        return router

    monkeypatch.setattr(wiring, "build_router", scripted)
    try:
        stackruntime.setup_stack(where, "node-app", say=lambda _t: None)
        recipes.forget_local_runtimes()  # the build must load the approval itself, as a new process would
        io = ScriptedIO("approve 0.10")
        out = tmp_path / "out"
        code = build.build_command(where, config, prompt="A REST API with Express and TypeScript that answers a health check", stack=None, max_usd=None, output=out, approve_spend=None, io=io)
        print(io.text)
        assert code == 0, io.text
        assert "Stack: node-app" in io.text and "free tier" in io.text and "the types stage failed" in io.text and "Final state: COMPLETED" in io.text
        archive = next(out.glob("*.zip"))
        names = {n.split("/", 1)[1] for n in zipfile.ZipFile(archive).namelist()}
        assert {"src/app.ts", "test/app.test.ts", "package.json", "Dockerfile", ".gitignore", "README.md"} <= names
        assert b'"text"' not in zipfile.ZipFile(archive).read(next(n for n in zipfile.ZipFile(archive).namelist() if n.endswith("src/app.ts")))  # the repaired file
        assert "Type 'string' is not assignable to type 'number'" in "".join(gemini.prompts)  # the compiler's own words reached the repair
        assert set(gemini.models) == {"gemini-3.5-flash-lite", "gemini-3.8-flash"}

        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(remote)], check=True)
        io = ScriptedIO("yes")
        code = publish_command(where, config, wanted=None, repo="me/health-api", pull_request=False, branch=None, create=False, public=False, message=None, assume_yes=False, io=io,
                               push=lambda files, target, **kw: push_project(files, Target(str(remote), target.name), **kw))  # fmt: skip
        assert code == 0, io.text
        log = subprocess.run(["git", "-C", str(remote), "log", "--format=%s", "main"], check=True, capture_output=True, text=True).stdout.strip()
        assert log == "feat(api): Add health check"
    finally:
        recipes.forget_local_runtimes()
