"""Builds the router from settings: which providers have a key, and one client per model."""

from __future__ import annotations

import threading

import httpx

from app.config import Settings
from app.core.egress import EgressPolicy
from app.llm.gemini import GeminiClient
from app.llm.models import ModelCatalog, ModelSpec
from app.llm.router import RoutingLLMClient
from app.orchestrator.llm_client import LLMClient, OpenAIResponsesClient


def providers(settings: Settings) -> frozenset[str]:
    found = {"openai"} if settings.openai_api_key is not None else set()
    return frozenset(found | ({"gemini"} if settings.gemini_api_key is not None else set()))


def routing_problem(settings: Settings) -> str | None:
    """Why LLM_ROUTING=tiered cannot work, or None. Never includes a secret."""
    if not providers(settings):
        return "no model provider is configured: set OPENAI_API_KEY, GEMINI_API_KEY or both in .env"
    return None


def build_router(settings: Settings, egress: EgressPolicy, *, http_client: httpx.Client | None = None, stop: threading.Event | None = None) -> RoutingLLMClient:
    catalog = ModelCatalog.load(settings.models_file)

    def client_for(spec: ModelSpec) -> LLMClient:
        if spec.provider == "gemini":
            assert settings.gemini_api_key is not None
            return GeminiClient(settings.gemini_api_key.get_secret_value(), spec.model, max_output_tokens=spec.max_output, reasoning=spec.reasoning,
                                timeout=settings.openai_timeout_seconds, egress=egress, http_client=http_client)  # fmt: skip
        return OpenAIResponsesClient(settings, model=spec.model, max_output_tokens=spec.max_output, reasoning=spec.reasoning, wait_out_rate_limits=False, http_client=http_client)

    return RoutingLLMClient(catalog, providers(settings), client_for, gemini_free=settings.gemini_free_tier, stop=stop)
