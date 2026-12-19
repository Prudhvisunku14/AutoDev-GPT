"""The engine behind `devpilot build` with tiered routing: the cheapest capable model for each request, on the keys you have.

It is the same app, gates, sandbox and delivery rules as `engine.LiveEngine`. The difference is who writes the code: a routed
model through `coding/model_writer.py`, so no OpenCode container, binary or runtime image is needed, and a Gemini key alone is
enough. Generated code is still only ever run inside the Docker sandbox.
"""

from __future__ import annotations

import secrets
import warnings
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from app.cli import credentials, gemini_key
from app.cli.engine import LIMITS, EngineRefused, Session
from app.cli.paths import Paths
from app.cli.userconfig import UserConfig
from app.config import Settings
from app.llm.models import ModelCatalog


def tiered_settings(paths: Paths, config: UserConfig, *, cap_usd: float) -> Settings:
    """Settings for one terminal session. The keys come from the environment or the encrypted store, never from the repository's .env."""
    return Settings(
        _env_file=None, devpilot_api_token=secrets.token_urlsafe(32),
        database_url=f"sqlite:///{paths.database.as_posix()}", workspaces_dir=paths.workspaces, coding_checkpoints_dir=paths.checkpoints,
        coding_work_dir=paths.work, history_dir=None, log_level="WARNING",
        llm_routing="tiered", coding_engine="writer", openai_api_key=credentials.load_key(paths.credentials), gemini_api_key=gemini_key.load(paths.gemini_credentials),
        gemini_free_tier=config.gemini_free_tier, run_budget_usd=cap_usd, coding_live_approved=True, require_spend_approval=True, sandbox_memory="3g", sandbox_cpus=2.0, sandbox_pids_limit=512,
        sandbox_timeout_seconds=600.0, **{k: v for k, v in LIMITS.items() if not k.startswith(("openai_", "gateway_"))},
    )  # fmt: skip


def describe_models(settings: Settings) -> str:
    """The models this installation can use, cheapest tier first, with the prices the cap is enforced at."""
    from app.llm.wiring import providers

    have = providers(settings)
    lines = []
    for spec in ModelCatalog.load(settings.models_file).specs:
        if spec.provider in have:
            price = "free tier" if settings.gemini_free_tier and spec.free_tier else f"${spec.input:g} in / ${spec.output:g} out per 1M tokens"
            lines.append(f"    tier {spec.tier}: {spec.provider} {spec.model} ({price})")
    return "\n".join(lines)


class TieredEngine(AbstractContextManager[Session]):
    def __init__(self, paths: Paths, config: UserConfig, *, cap_usd: float, say: Callable[[str], None] = print) -> None:
        self._paths, self._config, self._cap, self._say = paths, config, cap_usd, say
        self._client: Any = None

    def __enter__(self) -> Session:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*httpx.*")
            from fastapi.testclient import TestClient

        from app.coding.guard_process import keep_awake
        from app.core.egress import EgressPolicy
        from app.engines import coding_selector
        from app.integrations import integrations_for
        from app.llm.wiring import build_router, routing_problem
        from app.main import create_app
        from app.sandbox.runner import DockerSandbox

        settings = tiered_settings(self._paths, self._config, cap_usd=self._cap)
        problem = routing_problem(settings)
        if problem is not None:
            raise EngineRefused(problem)
        self._paths.ensure()
        keep_awake()
        egress = EgressPolicy.from_file(settings.egress_allowlist_file)
        router = build_router(settings, egress)
        sandbox = DockerSandbox.from_settings(settings)
        app = create_app(settings, router=router, sandbox=sandbox, coding=coding_selector(settings, egress, sandbox, router), **integrations_for(settings, sandbox))
        self._client = TestClient(app)
        self._client.__enter__()
        return Session(self._client, {"Authorization": f"Bearer {settings.devpilot_api_token.get_secret_value()}"}, app, settings)

    def __exit__(self, *exc: object) -> None:
        if self._client is not None:
            self._client.__exit__(*exc)  # type: ignore[arg-type]
