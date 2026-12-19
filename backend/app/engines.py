"""Which coding engines a backend offers, from its settings. One place, so every entry point offers the same ones."""

from __future__ import annotations

from app.coding.launcher import OpenCodeLauncher
from app.coding.model_writer import ModelWriterLauncher
from app.config import Settings
from app.core.egress import EgressPolicy
from app.llm.router import RoutingLLMClient
from app.llm.wiring import routing_problem
from app.sandbox.runner import DockerSandbox
from app.selection.catalog import CODING_CAPABILITIES, build_selector, opencode_profile, writer_profile
from app.selection.selector import ProviderOption, Selector
from app.stacks.catalog import StackCatalog


def coding_selector(settings: Settings, egress: EgressPolicy, sandbox: DockerSandbox, router: RoutingLLMClient | None) -> Selector | None:
    """None when no engine is configured: a run then plans and pauses before writing code, as before."""
    options: list[ProviderOption] = []
    if settings.opencode_enabled and settings.coding_engine != "writer":  # first: it can stop containers an earlier backend left
        launcher = OpenCodeLauncher(settings, sandbox.cli, egress)
        options.append(ProviderOption(launcher.name, launcher, CODING_CAPABILITIES, profile=opencode_profile(settings)))
    if router is not None and settings.coding_engine != "opencode":
        writer = ModelWriterLauncher(settings, lambda: router, problem=lambda: routing_problem(settings))
        options.append(ProviderOption(writer.name, writer, CODING_CAPABILITIES, profile=writer_profile(StackCatalog.load().ids)))
    return build_selector(settings, egress, options) if options else None
