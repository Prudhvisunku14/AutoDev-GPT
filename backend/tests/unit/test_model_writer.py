"""The model writer: through the real generate_code tool, with a scripted model behind the real router interface."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.coding.context import outline, select_context
from app.coding.model_writer import ModelWriterLauncher
from app.coding.types import AttemptPhase
from app.db.models import RunState
from app.demo import mvp
from app.orchestrator.fake_llm import fail
from app.orchestrator.llm_client import FunctionCall, LLMError, LLMErrorKind, LLMRequest, LLMResponse, Usage
from app.selection.selector import ProviderOption, ProviderSelector
from app.verification.static_checks import check_files
from tests.unit.test_coding_tools import CAPABILITIES, Rig, finish, generate, opening, submit

CALC = {"path": "calculator.py", "content": mvp.CALCULATOR}
TESTS = {"path": "test_calculator.py", "content": mvp.CALCULATOR_TESTS}


def answer(*files: dict[str, str], edits: list[dict[str, str]] | None = None, done: bool = True, reads: list[str] | None = None, delete: list[str] | None = None, cost: float = 0.01) -> LLMResponse:
    arguments = {"files": list(files), "edits": edits or [], "delete": delete or [], "read_files": reads or [], "done": done, "notes": "Written."}
    return LLMResponse(id="r", function_calls=[FunctionCall("c", "write_files", json.dumps(arguments))], usage=Usage(1_000, 200, 300), model="m", provider="gemini", tier=2, cost_usd=cost)


class Model:
    def __init__(self, *steps: LLMResponse | LLMError) -> None:
        self.steps = list(steps)
        self.requests: list[LLMRequest] = []
        self.affordable = True

    def ceiling_usd(self, request: LLMRequest) -> float | None:
        return 0.05 if self.affordable else None

    def create(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        step = self.steps.pop(0)
        if isinstance(step, LLMError):
            raise step
        return step


def rig(tmp_path: Path, model: Model, *steps: Any, **overrides: Any) -> Rig:
    r = Rig(tmp_path, *steps, coding=[], openai_price_input_per_mtok=1.0, openai_price_output_per_mtok=1.0, coding_live_approved=True, **overrides)
    r.runtime.selector._options[:] = [ProviderOption("model_writer", ModelWriterLauncher(r.h.settings, lambda: model), CAPABILITIES)]  # type: ignore[attr-defined]
    return r


def test_a_project_is_written_tested_and_delivered(tmp_path: Path) -> None:
    model = Model(answer(CALC), answer(TESTS))
    r = rig(tmp_path, model, *opening(), generate(1), generate(2), submit(), finish())
    run = r.advance()
    assert run.state is RunState.COMPLETED and r.attempts() == [AttemptPhase.KEPT] * 2
    assert r.h.workspace.read_text(r.project_id, "calculator.py") == mvp.CALCULATOR
    calls = r.h.events_of(r.run_id, "coding.model_call")
    assert [c["provider"] for c in calls] == ["gemini"] * 2 and calls[0]["cached_input_tokens"] == 300
    assert run.cost_usd >= 0.02 and "def add" in model.requests[1].history[0]["content"]  # the second task sees what the first wrote


def test_a_file_that_does_not_parse_goes_back_before_any_test_is_run(tmp_path: Path) -> None:
    broken = {"path": "calculator.py", "content": "def add(a, b)\n    return a + b\n"}
    model = Model(answer(broken), answer(edits=[{"path": "calculator.py", "find": "def add(a, b)\n", "replace": "def add(a, b):\n"}]))
    r = rig(tmp_path, model, *opening(), generate(1), fail(LLMErrorKind.RATE_LIMIT))
    r.advance()
    feedback = model.requests[1].messages[0]
    assert "calculator.py: line 1: expected ':'" in feedback and "def add(a, b)\n" in feedback
    assert (r.candidates.path(r.run_id) / "calculator.py").read_text() == "def add(a, b):\n    return a + b\n" and r.sandbox.specs == []


def test_edits_must_match_once_and_windows_paths_and_line_endings_are_kept(tmp_path: Path) -> None:
    model = Model(
        answer({"path": "pkg\\app.py", "content": "x = 1\r\ny = 1\r\n"}, edits=[{"path": "README.md", "find": "nowhere", "replace": "z"}], done=False),
        answer(edits=[{"path": "pkg/app.py", "find": "= 1", "replace": "= 2"}]),
        answer(edits=[{"path": "README.md", "find": "the user's file\nsecond", "replace": "the user's file\nthird"}]),
    )
    r = rig(tmp_path, model, *opening(), generate(1), fail(LLMErrorKind.RATE_LIMIT))
    r.h.workspace.write_bytes(r.project_id, "README.md", b"the user's file\r\nsecond\r\n")
    r.advance()
    copy = r.candidates.path(r.run_id)
    assert (copy / "pkg" / "app.py").read_bytes() == b"x = 1\ny = 1\n"  # an ambiguous edit changed nothing
    assert "occurs 0 times" in model.requests[1].messages[0] and "occurs 2 times" in model.requests[2].messages[0]
    assert (copy / "README.md").read_bytes() == b"the user's file\r\nthird\r\n"


@pytest.mark.parametrize("path", ["../outside.py", "C:\\Windows\\x.py", "/etc/x", "con.txt", "a/../../b.py"])
def test_a_path_outside_the_project_is_never_written(tmp_path: Path, path: str) -> None:
    model = Model(*[answer({"path": path, "content": "x"})] * 4)
    r = rig(tmp_path, model, *opening(), generate(1), fail(LLMErrorKind.RATE_LIMIT))
    r.advance()
    assert r.output("generate_code")["data"]["kept"] is False and sorted(p.name for p in r.candidates.path(r.run_id).iterdir()) == ["README.md"]
    assert not list(tmp_path.rglob("outside.py")) and not list(tmp_path.rglob("b.py"))


def test_a_forbidden_file_is_caught_by_the_same_audit_as_every_engine(tmp_path: Path) -> None:
    r = rig(tmp_path, Model(answer(CALC, {"path": ".env", "content": "KEY=1"})), *opening(), generate(1))
    run = r.advance()
    assert run.state is RunState.FAILED and r.untouched()


def test_when_no_model_can_answer_the_run_pauses_and_resumes_without_losing_the_attempt(tmp_path: Path) -> None:
    busy = LLMError(LLMErrorKind.RATE_LIMIT, "every model is rate limited", charged_usd=0.0)
    model = Model(answer(CALC), busy, busy, busy, busy, answer(TESTS))
    r = rig(tmp_path, model, *opening(), generate(1), generate(2), generate(2, "again"), generate(2, "and again"), generate(2, "once more"), generate(2, "last"), submit(), finish())
    run = r.advance()
    assert run.pause_reason == "model_unavailable" and run.state is RunState.IMPLEMENTING
    for _ in range(3):  # more often than the limit of three attempts: an outage never counts as a failed one
        assert r.advance().pause_reason == "model_unavailable"
    assert (r.candidates.path(r.run_id) / "calculator.py").is_file()  # the finished task is kept
    assert r.advance().state is RunState.COMPLETED


def test_an_attempt_that_cannot_be_paid_for_sends_nothing(tmp_path: Path) -> None:
    model = Model()
    model.affordable = False
    r = rig(tmp_path, model, *opening(), generate(1))
    run = r.advance()
    assert model.requests == [] and run.is_terminal and "budget" in (run.status_detail or "")


def test_a_crash_in_the_middle_of_a_request_is_charged_at_startup(tmp_path: Path) -> None:
    class Crash(BaseException):
        pass

    class Dying(Model):
        def create(self, request: LLMRequest) -> LLMResponse:
            if self.steps:
                return super().create(request)
            raise Crash

    r = rig(tmp_path, Dying(answer(CALC, done=False, reads=["README.md"], cost=0.02)), *opening(), generate(1))
    with pytest.raises(Crash):
        r.advance()
    before = r.h.run(r.run_id).cost_usd
    from app.tools.adapters.coding import recover_attempts

    recover_attempts(r.runtime, r.h.settings, r.h.sessions)
    assert r.h.run(r.run_id).cost_usd == pytest.approx(before + 0.02 + 0.05)  # what was spent, and the request in flight at its worst
    assert sorted(p.name for p in r.candidates.path(r.run_id).iterdir()) == ["README.md"]  # its half-done files are undone


def test_the_tier_rises_with_failures(tmp_path: Path) -> None:
    nothing = answer(done=True)
    model = Model(*[nothing] * 4, *[nothing] * 4, answer(CALC))
    r = rig(tmp_path, model, *opening(), generate(1), generate(1, "again"), generate(1, "harder"), fail(LLMErrorKind.RATE_LIMIT), recovery_policy="bounded")
    r.advance()
    assert [q.tier for q in model.requests] == [2] * 8 + [3]


# --- Context and static checks ----------------------------------------------------------------------


def test_only_relevant_files_are_sent_in_full() -> None:
    files = {f"pkg/mod_{i}.py": f'def helper_{i}(x: int) -> int:\n    """Doc {i}."""\n' + "    y = 1\n" * 300 for i in range(20)} | {"pkg/broken.py": "def target():\n    return 1\n", "data.csv": "1,2", "package-lock.json": "{}"}
    shown = select_context(files, "AssertionError in pkg\\broken.py line 2", budget_chars=12_000)
    assert shown.full == ("pkg/broken.py",) and len(shown.text) < 13_000 < sum(map(len, files.values())) // 4
    assert "def helper_3(x: int) -> int: ...  # Doc 3." in shown.text and "y = 1" not in shown.text and "data.csv" in shown.listed


def test_outlines_keep_signatures_and_drop_bodies() -> None:
    text = outline("a.py", "import os\nclass A(Base):\n    n: int = 1\n    def go(self, a, *, b=2):\n        secret_body()\nX = 1\n")
    assert "class A(Base):" in text and "def go(self, a, *, b=2): ..." in text and "secret_body" not in text
    assert outline("a.ts", "export function f(a: number) {\n  body()\n}\n") == "export function f(a: number) {"


def test_static_checks_name_the_file_and_the_line() -> None:
    notebook = json.dumps({"nbformat": 4, "cells": [{"cell_type": "code", "source": ["%pip install x\n", "!ls\n", "a = 1"]}, {"cell_type": "code", "source": "a ="}]})
    problems = check_files({"a.py": "x = (", "b.json": "{", "tsconfig.json": "{ // ok\n}", "c.toml": "a=", "d.yml": "a: [", "e.ipynb": notebook, "ok.py": "x = 1", "f.js": "anything ("})
    assert [p.split(":")[0] for p in problems] == ["a.py", "b.json", "c.toml", "d.yml", "e.ipynb"] and "cell 2" in problems[-1]
