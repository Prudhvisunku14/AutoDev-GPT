"""RoutingLLMClient: one request in, the cheapest capable model that can answer it now.

For each request it walks a chain of models: the request's tier first, then stronger tiers, then weaker ones. A model is
skipped when its provider has no key, when it is cooling down after a refusal, or when even a short answer could pass what is
left of the budget. Guarantees, all in code:

- **The budget holds.** Before a call is sent, its worst case (every input byte as a token, the whole output cap) must fit what
  is left. The output cap is lowered to make it fit, and a model that still does not fit is skipped. A call that may have been
  billed without an answer, such as a timeout, is charged in full before the next one is considered.
- **A refusal is never retried blindly.** A 429 cools that model down for as long as the provider asks. Another model answers
  meanwhile; only when every model is cooling down does the router wait, and only for a bounded time.
- **Every step is visible.** The models tried, and why each was left, go back with the answer or the error.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from app.llm.models import ModelCatalog, ModelSpec
from app.orchestrator.llm_client import ROUTED_PREFIX, LLMClient, LLMError, LLMErrorKind, LLMRequest, LLMResponse

logger = logging.getLogger("devpilot.llm")

MIN_OUTPUT_TOKENS = 1_500  # below this an answer, with its thinking, is likely to be cut off: the money would be wasted
MAX_OUTPUT_TOKENS = 64_000
INPUT_OVERHEAD_TOKENS = 512
DEFAULT_COOLDOWN = 20.0  # a 429 that names no delay; doubled each time in a row
MAX_COOLDOWN = 300.0
LONG_COOLDOWN = 3_600.0  # a daily quota, a bad key or an unknown model: not worth asking again soon
MAX_WAIT = 65.0  # the longest wait for a per-minute limit to reset when every model is cooling down
TRANSIENT_RETRIES = 1  # the same model once more after a 5xx, then the next one
_LONG = frozenset({LLMErrorKind.QUOTA, LLMErrorKind.AUTH, LLMErrorKind.MODEL_NOT_FOUND, LLMErrorKind.CONFIG})
_WHOLE_PROVIDER = frozenset({LLMErrorKind.AUTH})


@dataclass
class _Health:
    until: float = 0.0
    strikes: int = 0
    reason: str = ""


@dataclass
class _Try:
    charged: float = 0.0
    log: list[dict[str, Any]] = field(default_factory=list)


class RoutingLLMClient:
    """`client_for` builds the client of one model; it is called once per model and cached."""

    def __init__(
        self, catalog: ModelCatalog, providers: frozenset[str], client_for: Callable[[ModelSpec], LLMClient], *, gemini_free: bool = False,
        clock: Callable[[], float] = time.monotonic, stop: threading.Event | None = None, sleep: Callable[[float], None] | None = None,
    ) -> None:  # fmt: skip
        self._catalog = catalog
        self._providers = providers
        self._client_for = client_for
        self._free = gemini_free
        self._clock = clock
        self._stop = stop or threading.Event()
        self._sleep = sleep or self._wait_unless_stopped
        self._clients: dict[str, LLMClient] = {}
        self._health: dict[str, _Health] = {}
        self._lock = threading.Lock()

    # --- What a call can cost ---------------------------------------------------------------------------------------

    def _plan_for(self, spec: ModelSpec, input_tokens: int, request: LLMRequest, budget: float | None) -> tuple[int, float] | None:
        """(output cap, worst-case cost) for this model, or None when it cannot answer within the budget."""
        if input_tokens > spec.max_input:
            return None
        cap = min((request.max_output_tokens or spec.max_output) * max(request.output_scale, 1), MAX_OUTPUT_TOKENS)
        free = self._free and spec.free_tier
        if budget is not None and not free and spec.output > 0:
            left = budget - input_tokens * spec.uncached_input / 1_000_000
            cap = min(cap, int(left * 1_000_000 / spec.output))
        if cap < min(MIN_OUTPUT_TOKENS, request.max_output_tokens or MIN_OUTPUT_TOKENS):
            return None
        return cap, spec.cost(input_tokens=input_tokens, cached_tokens=0, output_tokens=cap, free=self._free)

    def ceiling_usd(self, request: LLMRequest) -> float | None:
        """What must be reserved before the send: the worst case of every model this request could fall back to, within the
        budget. None when no model fits."""
        size = request_tokens(request)
        plans = [p for spec in self._catalog.chain(request.tier, self._providers) if (p := self._plan_for(spec, size, request, request.budget_usd))]
        if not plans:
            return None
        total = sum(cost for _, cost in plans)
        return total if request.budget_usd is None else min(total, request.budget_usd)

    # --- Sending ----------------------------------------------------------------------------------------------------

    def create(self, request: LLMRequest) -> LLMResponse:
        chain = self._catalog.chain(request.tier, self._providers)
        if not chain:
            raise LLMError(LLMErrorKind.CONFIG, "no model can be used: set OPENAI_API_KEY or GEMINI_API_KEY", charged_usd=0.0)
        size = request_tokens(request)
        tried = _Try()
        last: LLMError | None = None
        waited = False
        while True:
            fitted = False
            for spec in chain:
                budget = None if request.budget_usd is None else request.budget_usd - tried.charged
                plan = self._plan_for(spec, size, request, budget)
                if plan is None:
                    continue
                fitted = True
                if self._cooling(spec) > 0:
                    continue
                answer, error = self._ask(spec, request, plan, tried)
                if answer is not None:
                    return answer
                last = error
            if not fitted:
                raise LLMError(LLMErrorKind.BUDGET, "what is left of the budget cannot pay for another model call", charged_usd=tried.charged, attempts=tuple(tried.log))
            pause = min(self._cooling(spec) for spec in chain)
            if waited or not 0 < pause <= MAX_WAIT:
                raise self._give_up(last, chain, tried)
            waited = True
            logger.info("every model is rate limited; waiting %.0f s", pause)
            self._sleep(pause)
            if self._stop.is_set():
                raise LLMError(LLMErrorKind.STOPPED, "the backend is stopping", charged_usd=tried.charged, attempts=tuple(tried.log))

    def _ask(self, spec: ModelSpec, request: LLMRequest, plan: tuple[int, float], tried: _Try) -> tuple[LLMResponse | None, LLMError | None]:
        """One model, with one more try after a server error."""
        cap, ceiling = plan
        error: LLMError | None = None
        for attempt in range(TRANSIENT_RETRIES + 1):
            started = self._clock()
            try:
                response = self._client(spec).create(replace(request, max_output_tokens=cap, output_scale=1))
            except LLMError as exc:
                error = exc
                billed = exc.kind is LLMErrorKind.TIMEOUT or (exc.status_code is None and exc.kind in (LLMErrorKind.TRANSIENT, LLMErrorKind.UNEXPECTED))
                tried.charged += ceiling if billed else 0.0  # no answer came, so what it cost is unknown: count the worst
                tried.log.append({"model": spec.key, "tier": spec.tier, "error": exc.kind.value, "status": exc.status_code, "charged_usd": round(ceiling, 6) if billed else 0.0})
                logger.warning("model %s failed: %s", spec.key, exc.kind.value)
                if exc.kind is LLMErrorKind.TRANSIENT and exc.status_code is not None and attempt < TRANSIENT_RETRIES:
                    self._sleep(2.0)
                    continue
                self._cool(spec, exc)
                return None, exc
            with self._lock:
                self._health.pop(spec.key, None)
            usage = response.usage
            cost = spec.cost(input_tokens=usage.input_tokens, cached_tokens=usage.cached_input_tokens, output_tokens=usage.output_tokens, free=self._free)
            logger.info("model answered", extra={"model": spec.key, "tier": spec.tier, "cost_usd": round(cost, 6), "cached": usage.cached_input_tokens, "seconds": round(self._clock() - started, 2)})
            return replace(response, id=f"{ROUTED_PREFIX}{response.id}"[:128], model=spec.model, provider=spec.provider, tier=spec.tier,
                           cost_usd=cost + tried.charged, attempts=tuple(tried.log)), None  # fmt: skip
        return None, error

    # --- Health -----------------------------------------------------------------------------------------------------

    def _cooling(self, spec: ModelSpec) -> float:
        """Seconds until this model may be asked again; 0 when it may be asked now."""
        now = self._clock()
        with self._lock:
            return max([0.0, *(h.until - now for key in (spec.key, spec.provider) if (h := self._health.get(key)) is not None)])

    def _cool(self, spec: ModelSpec, error: LLMError) -> None:
        key = spec.provider if error.kind in _WHOLE_PROVIDER else spec.key
        with self._lock:
            health = self._health.setdefault(key, _Health())
            health.strikes += 1
            if error.kind in _LONG:
                seconds = LONG_COOLDOWN
            elif error.kind is LLMErrorKind.RATE_LIMIT:
                seconds = min(error.retry_after + 0.5 if error.retry_after is not None else DEFAULT_COOLDOWN * 2 ** (health.strikes - 1), LONG_COOLDOWN)
            else:  # a server error, a timeout or a refused request: try others first for a while
                seconds = min(DEFAULT_COOLDOWN * 2 ** (health.strikes - 1), MAX_COOLDOWN)
            health.until, health.reason = self._clock() + seconds, error.kind.value

    def _give_up(self, last: LLMError | None, chain: list[ModelSpec], tried: _Try) -> LLMError:
        """One error for the whole chain, resumable unless every model refused the request itself."""
        with self._lock:
            reasons = {key: h.reason for key, h in self._health.items() if h.until > self._clock()}
        listed = "; ".join(f"{spec.key}: {reasons.get(spec.key) or reasons.get(spec.provider) or 'does not fit the budget'}" for spec in chain)
        kinds = set(reasons.values())
        kind = last.kind if last is not None else (LLMErrorKind.RATE_LIMIT if LLMErrorKind.RATE_LIMIT.value in kinds else LLMErrorKind.QUOTA)
        detail = f" Last answer: {last.message}" if last is not None else ""
        return LLMError(kind, f"no model could answer ({listed}).{detail}", retry_after=min(self._cooling(s) for s in chain), charged_usd=tried.charged, attempts=tuple(tried.log))

    def status(self) -> list[dict[str, Any]]:
        """Each configured model and whether it can be asked now, for the dashboard and `devpilot doctor`."""
        return [
            {"tier": s.tier, "provider": s.provider, "model": s.model, "configured": s.provider in self._providers, "free": self._free and s.free_tier,
             "cooling_seconds": round(self._cooling(s)), "input_per_mtok": s.input, "output_per_mtok": s.output}
            for s in self._catalog.specs
        ]  # fmt: skip

    def _client(self, spec: ModelSpec) -> LLMClient:
        with self._lock:
            client = self._clients.get(spec.key)
            if client is None:
                client = self._clients[spec.key] = self._client_for(spec)
            return client

    def _wait_unless_stopped(self, seconds: float) -> None:
        self._stop.wait(seconds)

    def request_stop(self) -> None:
        self._stop.set()


def request_tokens(request: LLMRequest) -> int:
    """The most input this request can be billed for: a token covers at least one byte."""
    items = request.full_input() if request.history else request.input
    return len(json.dumps([request.instructions, items, request.tools], ensure_ascii=False).encode("utf-8")) + INPUT_OVERHEAD_TOKENS
