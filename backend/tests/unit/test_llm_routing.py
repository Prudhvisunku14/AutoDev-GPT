"""Tiered routing: the catalog, the tier policy, the Gemini client, the router's budget, fallback and waiting, and the transcript."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import REPO_ROOT
from app.core.egress import EgressPolicy
from app.db.models import RunState
from app.llm import routing
from app.llm.gemini import DAILY_QUOTA, GeminiClient, to_gemini_schema
from app.llm.models import ModelCatalog, ModelCatalogError, ModelSpec
from app.llm.router import MIN_OUTPUT_TOKENS, RoutingLLMClient, request_tokens
from app.llm.wiring import build_router, routing_problem
from app.orchestrator.fake_llm import FakeLLM, call, fail
from app.orchestrator.llm_client import FunctionCall, LLMError, LLMErrorKind, LLMRequest, LLMResponse, OpenAIResponsesClient, Usage
from app.tools.gates import SubmitAnalysisArgs, SubmitCriteriaArgs, SubmitPlanArgs
from tests.harness import Harness
from tests.helpers import ALLOWLIST_FILE, make_settings

EGRESS = EgressPolicy.from_file(ALLOWLIST_FILE)
GEMINI_KEY = "AIza" + "S" * 35
CHEAP = ModelSpec(provider="gemini", model="cheap", tier=1, input=0.3, output=2.5, free_tier=True, max_output=8000)
LUNA = ModelSpec(provider="openai", model="luna", tier=1, input=0.1, cached_input=0.01, cache_write=0.125, output=0.5, max_output=8000)
MID = ModelSpec(provider="openai", model="mid", tier=2, input=1.0, output=5.0, max_output=12000)
TOP = ModelSpec(provider="openai", model="top", tier=3, input=2.0, output=10.0, max_output=12000)
BOTH = frozenset({"openai", "gemini"})


def request(**changes: Any) -> LLMRequest:
    values: dict[str, Any] = {"instructions": "do it", "input": [], "tools": [], "previous_response_id": None, "history": ({"role": "user", "content": "hello"},), "tier": 1, "budget_usd": 1.0}
    return LLMRequest(**{**values, **changes})


class Scripted:
    """One fake client per model: each step is an LLMError to raise or a Usage to answer with."""

    def __init__(self, **steps: list[Any]) -> None:
        self.steps = steps
        self.asked: list[tuple[str, int | None]] = []
        self.now = 0.0
        self.slept: list[float] = []

    def client(self, spec: ModelSpec) -> Any:
        outer = self

        class One:
            def create(self, req: LLMRequest) -> LLMResponse:
                outer.asked.append((spec.model, req.max_output_tokens))
                step = outer.steps[spec.model].pop(0)
                if isinstance(step, LLMError):
                    raise step
                return LLMResponse(id="r", usage=step, function_calls=[FunctionCall("c", "t", "{}")])

        return One()

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def router(self, *specs: ModelSpec, providers: frozenset[str] = BOTH, free: bool = True) -> RoutingLLMClient:
        return RoutingLLMClient(ModelCatalog(list(specs)), providers, self.client, gemini_free=free, clock=lambda: self.now, sleep=self.sleep)


def limited(after: float | None = None) -> LLMError:
    return LLMError(LLMErrorKind.RATE_LIMIT, "slow down", status_code=429, retry_after=after)


# --- Catalog and policy ----------------------------------------------------------------------------------------------


def test_the_shipped_catalog_has_both_providers_in_every_tier_and_a_free_first_choice() -> None:
    catalog = ModelCatalog.load(REPO_ROOT / "config" / "models.yaml")
    for tier in (1, 2, 3):
        assert {s.provider for s in catalog.tier(tier, BOTH)} == BOTH
    assert all(catalog.tier(t, BOTH)[0].free_tier for t in (1, 2))
    assert [s.tier for s in catalog.chain(2, BOTH)] == [2, 2, 3, 3, 1, 1]  # quality before price once the first choice is out


@pytest.mark.parametrize("text", ["tiers: {4: []}", "nothing: 1", "tiers: {1: [{provider: anthropic, model: x, input: 1, output: 1, max_output: 1000}]}", "tiers: {1: []}"])
def test_a_malformed_catalog_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / "models.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ModelCatalogError):
        ModelCatalog.load(path)


def test_tiers_rise_only_after_two_failures() -> None:
    def tier(state: RunState, **k: int) -> int:
        return routing.orchestration_tier(state, **{"requirements": 20, "failures": 0, "repairs": 0, **k})

    assert tier(RunState.ANALYZING) == 1 and tier(RunState.PLANNING) == 3 and tier(RunState.PLANNING, requirements=4) == 2
    assert tier(RunState.ANALYZING, failures=1) == 1 and tier(RunState.ANALYZING, failures=2) == 2
    assert tier(RunState.REPAIRING, repairs=1) == 2 and tier(RunState.REPAIRING, repairs=2) == 3
    assert [routing.coding_tier("code_generation", "medium", failures=n) for n in (0, 1, 2, 9)] == [2, 2, 3, 3]
    assert routing.coding_tier("documentation", "small", failures=0) == 1


# --- The router ------------------------------------------------------------------------------------------------------


def test_a_rate_limited_model_is_left_for_as_long_as_it_asks_and_another_answers() -> None:
    s = Scripted(cheap=[limited(30), Usage(100, 10)], luna=[Usage(1_000, 100, 400), Usage(1, 1)])
    router = s.router(CHEAP, LUNA)
    first = router.create(request())
    assert (first.model, first.provider, first.tier) == ("luna", "openai", 1) and s.slept == []
    assert first.attempts[0]["model"] == "gemini:cheap" and first.attempts[0]["error"] == "RATE_LIMIT"
    assert first.cost_usd == pytest.approx((600 * 0.125 + 400 * 0.01 + 100 * 0.5) / 1e6)  # cached input at its own price, the rest as a cache write
    assert router.create(request()).model == "luna"  # still cooling
    s.now = 31.0
    back = router.create(request())
    assert back.model == "cheap" and back.cost_usd == 0.0  # Gemini's free tier


def test_when_every_model_is_limited_the_router_waits_once_and_then_gives_up_resumably() -> None:
    s = Scripted(cheap=[limited(12), Usage(1, 1)])
    router = s.router(CHEAP, providers=frozenset({"gemini"}))
    assert router.create(request()).model == "cheap" and s.slept == [12.5]
    s = Scripted(cheap=[limited(10), limited(10)])
    with pytest.raises(LLMError) as caught:
        s.router(CHEAP).create(request())
    assert caught.value.kind is LLMErrorKind.RATE_LIMIT and caught.value.resumable and len(s.slept) == 1 and caught.value.charged_usd == 0.0
    s = Scripted(cheap=[LLMError(LLMErrorKind.QUOTA, "daily", status_code=429)])
    with pytest.raises(LLMError) as caught:  # a daily quota is not waited for
        s.router(CHEAP).create(request())
    assert caught.value.kind is LLMErrorKind.QUOTA and s.slept == []


def test_a_bad_key_rules_out_its_whole_provider() -> None:
    s = Scripted(mid=[LLMError(LLMErrorKind.AUTH, "no", status_code=401)], top=[], luna=[], cheap=[Usage(1, 1)])
    assert s.router(LUNA, MID, TOP, CHEAP).create(request(tier=2)).model == "cheap" and [m for m, _ in s.asked] == ["mid", "cheap"]


def test_a_server_error_is_tried_once_more_and_costs_nothing_but_a_timeout_counts_at_its_worst() -> None:
    down = LLMError(LLMErrorKind.TRANSIENT, "503", status_code=503)
    s = Scripted(luna=[down, Usage(10, 10)])
    assert s.router(LUNA).create(request()).attempts[0]["charged_usd"] == 0.0 and s.slept == [2.0]
    s = Scripted(luna=[LLMError(LLMErrorKind.TIMEOUT, "late")], mid=[Usage(0, 0)])
    req = request()
    answer = s.router(LUNA, MID).create(req)
    worst = LUNA.cost(input_tokens=request_tokens(req), cached_tokens=0, output_tokens=8000, free=False)
    assert answer.model == "mid" and answer.cost_usd == pytest.approx(worst)


def test_no_call_is_sent_whose_worst_case_passes_the_budget() -> None:
    req = request(tier=3, budget_usd=0.05)
    size = request_tokens(req)
    s = Scripted(top=[Usage(1, 1)])
    router = s.router(TOP)
    ceiling = router.ceiling_usd(req)
    router.create(req)
    cap = s.asked[0][1]
    assert cap is not None and MIN_OUTPUT_TOKENS <= cap < 12_000  # the output cap was lowered to fit
    assert ceiling is not None and size * 2.0 / 1e6 + cap * 10.0 / 1e6 <= 0.05 + 1e-9
    s = Scripted(top=[], luna=[Usage(1, 1)])
    assert s.router(TOP, LUNA).create(request(tier=3, budget_usd=0.006)).model == "luna"  # too dear now: a cheaper model answers
    s = Scripted(top=[])
    assert s.router(TOP).ceiling_usd(request(tier=3, budget_usd=0.001)) is None
    with pytest.raises(LLMError) as caught:
        s.router(TOP).create(request(tier=3, budget_usd=0.001))
    assert caught.value.kind is LLMErrorKind.BUDGET and s.asked == []


def test_repeated_timeouts_can_never_spend_more_than_the_budget() -> None:
    late = [LLMError(LLMErrorKind.TIMEOUT, "late") for _ in range(9)]
    s = Scripted(luna=list(late), mid=list(late), top=list(late))
    with pytest.raises(LLMError) as caught:
        s.router(LUNA, MID, TOP).create(request(budget_usd=0.03))
    assert caught.value.charged_usd is not None and caught.value.charged_usd <= 0.03 + 1e-9


# --- Gemini ----------------------------------------------------------------------------------------------------------


def gemini(handler: Any, **k: Any) -> GeminiClient:
    return GeminiClient(GEMINI_KEY, "gemini-3.8-flash", max_output_tokens=4000, reasoning=k.get("reasoning"), timeout=5, egress=EGRESS, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


TOOL = {"type": "function", "name": "submit", "description": "d", "parameters": {"type": "object", "properties": {"a": {"anyOf": [{"type": "string", "pattern": "x"}, {"type": "null"}]}}, "required": ["a"], "additionalProperties": False}}


def test_the_gemini_request_keeps_the_key_in_a_header_and_replays_calls_as_text() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"responseId": "abc", "usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 40, "candidatesTokenCount": 7, "thoughtsTokenCount": 5},
                                         "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "hm", "thought": True}, {"functionCall": {"name": "submit", "args": {"a": "ü"}}}, {"functionCall": {"name": "submit", "args": {}}}]}}]})  # fmt: skip

    history = ({"role": "user", "content": "start"}, {"type": "function_call", "call_id": "1", "name": "x", "arguments": "{}"}, {"type": "function_call_output", "call_id": "1", "output": "ok"})
    answer = gemini(handler, reasoning="low").create(request(tools=[TOOL], history=history, messages=("go on",)))
    sent = json.loads(seen[0].content)
    assert GEMINI_KEY not in str(seen[0].url) and seen[0].headers["x-goog-api-key"] == GEMINI_KEY
    text = sent["contents"][0]["parts"][0]["text"]
    assert len(sent["contents"]) == 1 and text.index("start") < text.index("You called x") < text.index("go on")
    assert sent["toolConfig"]["functionCallingConfig"]["mode"] == "ANY" and sent["generationConfig"] == {"maxOutputTokens": 4000, "thinkingConfig": {"thinkingLevel": "low"}}
    assert sent["tools"][0]["functionDeclarations"][0]["parameters"]["properties"]["a"] == {"type": "string", "nullable": True}
    assert len(answer.function_calls) == 1 and json.loads(answer.function_calls[0].arguments) == {"a": "ü"}
    assert answer.usage == Usage(100, 12, 40) and answer.text == ""  # thinking is billed as output and never shown


@pytest.mark.parametrize(
    ("status", "error", "kind", "code", "retry"),
    [
        (429, {"message": "m", "details": [{"retryDelay": "35s"}, {"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]}]}, LLMErrorKind.RATE_LIMIT, "rate_limit_exceeded", 35.0),
        (429, {"message": "m", "details": [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}, {"retryDelay": "5s"}]}, LLMErrorKind.QUOTA, DAILY_QUOTA, None),
        (400, {"message": "API key not valid", "details": [{"reason": "API_KEY_INVALID"}]}, LLMErrorKind.AUTH, None, None),
        (400, {"message": "bad"}, LLMErrorKind.BAD_REQUEST, None, None),
        (404, {"message": "gone"}, LLMErrorKind.MODEL_NOT_FOUND, None, None),
        (503, {"message": "overloaded"}, LLMErrorKind.TRANSIENT, None, None),
        (429, "not an object", LLMErrorKind.RATE_LIMIT, "rate_limit_exceeded", None),
    ],
)
def test_gemini_refusals_are_told_apart(status: int, error: Any, kind: LLMErrorKind, code: str | None, retry: float | None) -> None:
    with pytest.raises(LLMError) as caught:
        gemini(lambda _r: httpx.Response(status, json={"error": error})).create(request())
    assert (caught.value.kind, caught.value.code, caught.value.retry_after) == (kind, code, retry)


def test_a_cut_off_or_blocked_gemini_answer_is_not_taken_for_a_call() -> None:
    cut = {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"functionCall": {"name": "submit", "args": {"a": "half"}}}]}}]}
    assert gemini(lambda _r: httpx.Response(200, json=cut)).create(request()).cut_off
    for body in ({"promptFeedback": {"blockReason": "SAFETY"}}, {"candidates": "?"}, []):
        with pytest.raises(LLMError) as caught:
            gemini(lambda _r, b=body: httpx.Response(200, json=b)).create(request())
        assert caught.value.kind is LLMErrorKind.UNEXPECTED


@pytest.mark.parametrize("model", [SubmitAnalysisArgs, SubmitPlanArgs, SubmitCriteriaArgs])
def test_every_gate_schema_converts_to_what_gemini_accepts(model: Any) -> None:
    allowed = {"type", "description", "enum", "format", "minimum", "maximum", "minItems", "maxItems", "nullable", "properties", "propertyOrdering", "required", "items", "anyOf"}

    def walk(node: dict[str, Any]) -> None:
        assert set(node) <= allowed, set(node) - allowed
        assert "type" in node or "anyOf" in node
        for child in [*node.get("properties", {}).values(), *node.get("anyOf", []), *([node["items"]] if "items" in node else [])]:
            walk(child)

    walk(to_gemini_schema(model.model_json_schema()))


# --- Wiring and the single-model client ------------------------------------------------------------------------------


def test_routing_needs_one_key_and_either_provider_is_enough(tmp_path: Path) -> None:
    none = make_settings(tmp_path, llm_routing="tiered", openai_api_key=None)
    assert "GEMINI_API_KEY" in (routing_problem(none) or "")
    only = make_settings(tmp_path, llm_routing="tiered", openai_api_key=None, gemini_api_key=GEMINI_KEY)
    assert routing_problem(only) is None and only.cost_known and GEMINI_KEY in only.secret_values()
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, json={"usageMetadata": {}, "candidates": [{"content": {"parts": [{"functionCall": {"name": "t", "args": {}}}]}}]})

    answer = build_router(only, EGRESS, http_client=httpx.Client(transport=httpx.MockTransport(handler))).create(request(tier=3))
    assert answer.provider == "gemini" and seen == ["/v1beta/models/gemini-3.1-pro-preview:generateContent"]


def test_an_expired_openai_response_is_replaced_by_the_conversation_from_the_database(tmp_path: Path) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        if "previous_response_id" in bodies[-1]:
            return httpx.Response(400, json={"error": {"message": "Previous response with id 'resp_old' not found.", "type": "invalid_request_error", "code": "previous_response_not_found"}})
        return httpx.Response(200, json={"id": "resp_new", "object": "response", "created_at": 0, "model": "m", "status": "completed", "output": [], "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
                                         "usage": {"input_tokens": 9, "output_tokens": 1, "total_tokens": 10, "input_tokens_details": {"cached_tokens": 4}, "output_tokens_details": {"reasoning_tokens": 0}}})  # fmt: skip

    client = OpenAIResponsesClient(make_settings(tmp_path, openai_model="m"), http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    answer = client.create(request(previous_response_id="resp_old", input=[{"role": "user", "content": "new"}], messages=("new",)))
    assert answer.id == "resp_new" and answer.usage.cached_input_tokens == 4
    assert len(bodies) == 2 and [i["content"] for i in bodies[1]["input"]] == ["hello", "new"]


# --- In a run --------------------------------------------------------------------------------------------------------


def cut(_request: LLMRequest, n: int) -> LLMResponse:
    return LLMResponse(id=f"r{n}", status="incomplete", incomplete_reason="max_output_tokens", usage=Usage(1_000, 4_000), function_calls=[FunctionCall(f"c{n}", "submit_analysis", '{"summary": "ab')])


def test_a_cut_off_answer_is_asked_again_with_more_room_and_never_run(tmp_path: Path) -> None:
    h = Harness(tmp_path, FakeLLM(cut, cut, fail(LLMErrorKind.QUOTA)))
    run = h.new_run()
    h.advance(run)
    assert [r.output_scale for r in h.llm.requests] == [1, 2, 4] and h.invocations(run) == []  # type: ignore[attr-defined]
    assert all(r.previous_response_id is None and "Create a Python calculator" in r.input[0]["content"] for r in h.llm.requests)  # type: ignore[attr-defined]


def test_answers_that_keep_being_cut_off_pause_the_run_instead_of_ending_it(tmp_path: Path) -> None:
    h = Harness(tmp_path, FakeLLM(cut, cut, cut))
    run = h.advance(h.new_run())
    assert run.state is RunState.ANALYZING and run.pause_reason == "output_limit" and "max_output" in (run.status_detail or "")


def test_a_network_error_is_retried_within_the_budget_and_then_pauses(tmp_path: Path) -> None:
    priced = {"openai_price_input_per_mtok": 1.0, "openai_price_output_per_mtok": 10.0, "llm_transient_retries": 2}
    h = Harness(tmp_path, FakeLLM(fail(LLMErrorKind.TRANSIENT), fail(LLMErrorKind.TIMEOUT), fail(LLMErrorKind.TRANSIENT)), **priced)
    h.orchestrator._retry_seconds = (0.0,)
    run = h.advance(h.new_run())
    assert run.pause_reason == "llm_error:transient" and len(h.llm.requests) == 3 and run.cost_usd > 3 * 0.04  # type: ignore[attr-defined]  # each failed call counts at its worst
    assert h.event_types(run.id).count("llm.retry") == 2
    h = Harness(tmp_path / "tight", FakeLLM(*[fail(LLMErrorKind.TIMEOUT)] * 3), run_budget_usd=0.06, **priced)
    h.orchestrator._retry_seconds = (0.0,)
    run = h.advance(h.new_run())
    assert run.state is RunState.STOPPED_BY_POLICY and run.cost_usd <= 0.06 and len(h.llm.requests) == 1  # type: ignore[attr-defined]


def test_the_transcript_shortens_earlier_states_and_keeps_the_current_one(tmp_path: Path) -> None:
    from app.demo.calculator import ANALYSIS, PLAN

    h = Harness(tmp_path, FakeLLM(call("submit_analysis", ANALYSIS), call("submit_plan", PLAN), call("submit_criteria", "{broken"), fail(LLMErrorKind.QUOTA)))
    h.advance(h.new_run())
    history = h.llm.requests[-1].history  # type: ignore[attr-defined]
    names = [i["name"] for i in history if i.get("type") == "function_call"]
    assert names == ["submit_analysis", "submit_plan", "submit_criteria"] and history[0]["role"] == "user"
    arguments = [json.loads(i["arguments"]) for i in history if i.get("type") == "function_call"]
    assert "requirements" not in arguments[0] and "tasks" not in arguments[1]  # the state's instructions already carry them
    assert "not valid JSON" in arguments[2]["note"]  # a replayed call must parse, or a provider refuses the whole request
    outputs = [i["output"] for i in history if i.get("type") == "function_call_output"]
    assert "not valid JSON" in outputs[2] and all(len(o) < 800 for o in outputs[:2])
