"""Every staged runtime whose image is present, on the real sandbox: working projects pass and broken ones fail, for the right reason.
Opt-in (RUN_DOCKER_TESTS=true). Build the images first with `devpilot setup --stack <stack>`."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.cli import stackruntime
from app.cli.paths import paths
from app.verification import recipes

pytestmark = pytest.mark.docker


@pytest.mark.parametrize("stack", stackruntime.buildable())
def test_a_runtime_judges_every_fixture_correctly(stack: str, tmp_path: Path) -> None:
    if stackruntime.image_id(recipes.RECIPES[stack]) is None:
        pytest.skip(f"{recipes.RECIPES[stack].runtime.image} is not built")
    try:
        stackruntime.setup_stack(paths(tmp_path / "home"), stack)
        assert recipes.readiness(stack, component=True)[0]
    finally:
        recipes.forget_local_runtimes()
