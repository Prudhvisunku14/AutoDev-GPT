"""Nothing a run has finished is lost: after a crash, a pause or a limit it continues where it stopped. Through the real API and CLI."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.cli import resume
from app.cli.engine import Session
from app.cli.paths import paths as make_paths
from app.cli.userconfig import UserConfig
from app.coding.simulated import PROVIDER_NAME, ScriptedAttempt, SimulatedLauncher
from app.db.models import Run, RunState, new_id
from app.demo import mvp
from app.main import create_app
from app.orchestrator.fake_llm import FakeLLM, Step, fail
from app.orchestrator.llm_client import LLMErrorKind, LLMRequest, LLMResponse
from app.sandbox.fake import FakeSandbox
from app.selection.selector import ProviderOption, ProviderSelector
from tests.helpers import API_TOKEN, make_settings
from tests.unit.test_cli_build import ScriptedIO
from tests.unit.test_coding_tools import CAPABILITIES, GOOD, TESTS, finish, generate, opening, passed, submit

HEADERS = {"Authorization": f"Bearer {API_TOKEN}"}
PRICES = {"openai_price_input_per_mtok": 1.0, "openai_price_output_per_mtok": 1.0}


class NewProcess(FakeLLM):
    """Real providers never repeat a call id. The plain FakeLLM numbers them from 1, so a second process would reuse the first one's."""

    def create(self, request: LLMRequest) -> LLMResponse:
        response = super().create(request)
        return replace(response, function_calls=[replace(c, call_id=f"{new_id()}_{c.call_id}") for c in response.function_calls])


class Backend:
    """One backend process: its own app and scripted model, over a database and folders that outlive it."""

    def __init__(self, tmp_path: Path, *steps: Step, coding: list[ScriptedAttempt] | None = None, **overrides: Any) -> None:
        self.launcher = SimulatedLauncher(coding or [])
        self.settings = make_settings(tmp_path, log_level="ERROR", **{**PRICES, **overrides})
        self.llm = NewProcess(*steps)
        self.app = create_app(self.settings, llm=self.llm, sandbox=FakeSandbox(passed), coding=ProviderSelector([ProviderOption(PROVIDER_NAME, self.launcher, CAPABILITIES, simulated=True)]))
        self.client = TestClient(self.app)

    def __enter__(self) -> Backend:
        self.client.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        self.client.__exit__(None, None, None)

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        return self.client.post(f"/api/v1{path}", headers=HEADERS, json=body)

    def run(self, run_id: str) -> dict[str, Any]:
        return self.client.get(f"/api/v1/runs/{run_id}", headers=HEADERS).json()

    def new(self) -> str:
        project = self.post("/projects", {"name": "Calculator", "requirement_text": "Create a Python calculator application."}).json()["id"]
        run = self.post(f"/projects/{project}/runs").json()["id"]
        assert self.start(run).status_code == 202
        return run

    def start(self, run: str) -> Any:
        return self.post(f"/runs/{run}/start", {"approved_max_usd": self.settings.run_budget_usd})

    def until(self, run: str, check: Any) -> dict[str, Any]:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            found = self.run(run)
            if check(found):
                return found
            time.sleep(0.03)
        raise AssertionError(f"never reached: {found}")


def ended(run: dict[str, Any]) -> bool:
    return run["ended_at"] is not None


def paused(run: dict[str, Any]) -> bool:
    return run["pause_reason"] is not None


def test_a_run_whose_backend_crashed_is_shown_as_paused_and_resumes_without_repeating_work(tmp_path: Path) -> None:
    with Backend(tmp_path, *opening(), generate(1), fail(LLMErrorKind.RATE_LIMIT), coding=[GOOD]) as first:
        run = first.new()
        first.until(run, paused)
    with first.app.state.session_factory.begin() as s:  # as a killed process leaves it: working, with nothing to say why it stopped
        s.get(Run, run).pause_reason = None
    with Backend(tmp_path, generate(2), submit(), finish(), coding=[TESTS]) as second:
        found = second.run(run)
        assert found["pause_reason"] == "backend_restarted" and found["state"] == "IMPLEMENTING"  # the dashboard offers Resume on exactly this
        assert second.start(run).status_code == 202
        assert second.until(run, ended)["state"] == "COMPLETED"
        names = [f for f in second.app.state.workspace_fs.list_files(found["project_id"])]
        assert names == ["calculator.py", "test_calculator.py"] and second.llm.remaining == 0  # each file once; nothing was planned again
        assert "submit_plan" in str(second.llm.requests[0].history)  # the new process tells the model what was already done


def test_a_run_stopped_by_its_budget_keeps_its_code_and_continues_under_a_higher_limit(tmp_path: Path) -> None:
    with Backend(tmp_path, *opening(), generate(1), fail(LLMErrorKind.RATE_LIMIT), coding=[GOOD], run_budget_usd=0.5) as first:
        run = first.new()
        first.until(run, paused)
        with first.app.state.session_factory.begin() as s:
            s.get(Run, run).cost_usd = 0.499  # almost everything is spent
        first.start(run)
        stopped = first.until(run, ended)
        assert (stopped["state"], stopped["outcome"], stopped["stopped_from"]) == ("STOPPED_BY_POLICY", "budget_limit", "IMPLEMENTING")
    with Backend(tmp_path, generate(2), submit(), finish(), coding=[TESTS], run_budget_usd=1.0) as second:
        assert (second.settings.coding_work_dir / run / "calculator.py").is_file()  # a restart used to delete the code here
        assert second.post(f"/runs/{run}/start", {"approved_max_usd": 0.5}).status_code == 409  # the new limit must be the one approved
        assert second.start(run).status_code == 202
        done = second.until(run, lambda r: r["state"] == "COMPLETED")
        assert 0.499 < done["cost_usd"] < 1.0  # what was spent before still counts


def test_reopening_goes_back_to_the_state_the_limit_stopped(tmp_path: Path) -> None:
    with Backend(tmp_path, *opening(), generate(1), generate(2), coding=[GOOD, TESTS], max_turns=4) as first:
        run = first.new()
        stopped = first.until(run, ended)
        assert (stopped["outcome"], stopped["stopped_from"]) == ("turn_limit", "IMPLEMENTING")
        refused = first.start(run)
        assert refused.status_code == 409 and "MAX_TURNS=4" in refused.json()["detail"]
    with Backend(tmp_path, generate(2), submit(), finish(), coding=[TESTS], max_turns=40) as second:
        assert (second.settings.coding_work_dir / run / "calculator.py").is_file()
        assert second.start(run).status_code == 202
        done = second.until(run, lambda r: ended(r) and r["state"] != "STOPPED_BY_POLICY")
        assert done["state"] == "COMPLETED" and done["stopped_from"] is None
        assert second.llm.requests[0].previous_response_id is None  # the stored conversation had a call without its answer


@pytest.mark.parametrize("state", [RunState.FAILED, RunState.CANCELLED, RunState.COMPLETED])
def test_a_run_that_ended_for_any_other_reason_stays_ended(tmp_path: Path, state: RunState) -> None:
    with Backend(tmp_path, fail(LLMErrorKind.RATE_LIMIT)) as b:
        run = b.new()
        b.until(run, paused)
        with b.app.state.session_factory.begin() as s:
            s.get(Run, run).state = state
        assert b.start(run).status_code == 409


# --- devpilot runs / resume ------------------------------------------------------------------------------------------


def test_the_terminal_lists_and_resumes_a_paused_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.cli import build

    monkeypatch.setattr(build, "POLL_SECONDS", 0.01)
    where = make_paths(tmp_path / "home")
    where.ensure()
    shared = {"database_url": f"sqlite:///{where.database.as_posix()}", "require_spend_approval": True, "run_budget_usd": 0.5}
    with Backend(tmp_path, *opening(), generate(1), fail(LLMErrorKind.RATE_LIMIT), coding=[GOOD], **shared) as first:
        run = first.new()
        first.until(run, paused)
    said: list[str] = []
    assert resume.runs_command(where, said.append) == 0 and run in said[0] and "can be resumed" in said[0]

    class Engine:
        def __init__(self, *_args: Any) -> None:
            self.backend = Backend(tmp_path, generate(2), submit(), finish(), coding=[TESTS], **shared)

        def __enter__(self) -> Session:
            self.backend.__enter__()
            return Session(self.backend.client, HEADERS, self.backend.app, self.backend.settings)

        def __exit__(self, *exc: object) -> None:
            self.backend.__exit__()

    config = UserConfig(model="m", price_input_per_mtok=1.0, price_output_per_mtok=1.0)
    io = ScriptedIO("no")
    assert resume.resume_command(where, config, wanted=None, max_usd=0.5, approve_spend=None, output=tmp_path / "out", io=io, engine=Engine) == 0 and "nothing was started" in io.text
    io = ScriptedIO("approve 0.50")
    resume.resume_command(where, config, wanted=run[:6], max_usd=0.5, approve_spend=None, output=tmp_path / "out", io=io, engine=Engine)
    assert "Build resumed" in io.text and "Final state: COMPLETED" in io.text and "Planning the work" not in io.text  # earlier progress is not repeated
    assert resume.find(where, None) == "No build can be resumed. `devpilot runs` lists them." and "nothing to resume" in str(resume.find(where, run))
    assert "0 builds match" in str(resume.find(where, "zzz"))


def test_a_limit_already_spent_is_refused_before_anything_starts(tmp_path: Path) -> None:
    where = make_paths(tmp_path / "home")
    where.ensure()
    with Backend(tmp_path, *opening(), fail(LLMErrorKind.RATE_LIMIT), database_url=f"sqlite:///{where.database.as_posix()}") as b:
        run = b.new()
        b.until(run, paused)
        with b.app.state.session_factory.begin() as s:
            s.get(Run, run).cost_usd = 0.4
    io = ScriptedIO()
    assert resume.resume_command(where, UserConfig(), wanted=run, max_usd=0.3, approve_spend=0.3, output=None, io=io, engine=None) == 2
    assert "--max-usd" in io.text
    assert mvp  # the scripted calculator these runs build


def test_resuming_loads_the_runtimes_that_verify_the_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without them a resumed Node.js or machine-learning build would be stopped as impossible to verify."""
    from app.cli import build, stackruntime

    loaded: list[Any] = []
    monkeypatch.setattr(stackruntime, "load_approvals", lambda paths, say=None, **_kw: loaded.append(paths) or [])
    where = make_paths(tmp_path / "home")
    build.open_engine(where, UserConfig(routing="tiered"), 0.1, ScriptedIO())
    assert loaded == [where]


@pytest.mark.parametrize(("stack", "words"), [("node-app", "npm test"), ("python-ml", "-m pytest"), ("cpp-cmake", "ctest"), ("python-cli", "unittest")])
def test_the_how_to_run_file_fits_the_stack(stack: str, words: str) -> None:
    from app.cli.build import how_to_run

    text = how_to_run({"project": {"name": "P", "stack": stack}}, ["README.md", ".env.example", "main.py"])
    assert words in text and (stack == "python-cli" or "unittest" not in text)
