"""The models DevPilot may call, by tier, with the prices its spending cap is enforced at (config/models.yaml)."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

TIERS = (1, 2, 3)
# Above this many input tokens OpenAI bills the whole request at a higher rate, so the configured prices would not hold.
DEFAULT_MAX_INPUT = 272_000


class ModelCatalogError(ValueError):
    pass


class Purpose(StrEnum):
    """What a request is for. The tier policy (routing.py) maps each one to the cheapest tier that does it well."""

    ORCHESTRATE = "orchestrate"
    CODE = "code"
    COMMIT_MESSAGE = "commit_message"


class ModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal["openai", "gemini"]
    model: str = Field(pattern=r"^[a-z0-9][a-z0-9.\-]{1,80}$")
    tier: Literal[1, 2, 3]
    input: float = Field(ge=0)
    output: float = Field(ge=0)
    cached_input: float | None = Field(default=None, ge=0)
    cache_write: float | None = Field(default=None, ge=0)
    free_tier: bool = False
    max_output: int = Field(ge=256, le=64_000)
    max_input: int = Field(default=DEFAULT_MAX_INPUT, ge=1_000)
    reasoning: Literal["minimal", "low", "medium", "high"] | None = None

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}"

    @property
    def uncached_input(self) -> float:
        """What a token that was not read from a cache can cost at most. A provider may bill it as a cache write."""
        return max(self.input, self.cache_write or 0.0)

    def cost(self, *, input_tokens: int, cached_tokens: int, output_tokens: int, free: bool) -> float:
        if free and self.free_tier:
            return 0.0
        cached = min(max(cached_tokens, 0), input_tokens) if self.cached_input is not None else 0
        return ((input_tokens - cached) * self.uncached_input + cached * (self.cached_input or 0.0) + output_tokens * self.output) / 1_000_000


class ModelCatalog:
    def __init__(self, specs: list[ModelSpec]) -> None:
        if not specs:
            raise ModelCatalogError("the model catalog is empty")
        keys = [s.key for s in specs]
        if len(keys) != len(set(keys)):
            raise ModelCatalogError("a model is listed twice")
        self._specs = tuple(specs)

    @classmethod
    def load(cls, path: Path) -> ModelCatalog:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise ModelCatalogError(f"cannot read the model catalog {path}: {exc}") from exc
        tiers = data.get("tiers") if isinstance(data, dict) else None
        if not isinstance(tiers, dict) or not set(tiers) <= set(TIERS):
            raise ModelCatalogError("the model catalog must define `tiers` with the keys 1, 2 and 3")
        try:
            return cls([ModelSpec(tier=tier, **entry) for tier, entries in sorted(tiers.items()) for entry in entries or []])
        except (TypeError, ValidationError) as exc:
            raise ModelCatalogError(f"invalid model catalog entry: {exc}") from exc

    def tier(self, tier: int, providers: frozenset[str]) -> list[ModelSpec]:
        return [s for s in self._specs if s.tier == tier and s.provider in providers]

    def chain(self, tier: int, providers: frozenset[str]) -> list[ModelSpec]:
        """The request's tier first, then stronger tiers, then weaker ones: quality before price once the first choice is out."""
        order = [tier, *(t for t in TIERS if t > tier), *(t for t in reversed(TIERS) if t < tier)]
        return [spec for t in order for spec in self.tier(t, providers)]

    @property
    def specs(self) -> tuple[ModelSpec, ...]:
        return self._specs
