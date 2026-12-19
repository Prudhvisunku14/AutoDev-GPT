"""Start the backend: `backend\\.venv\\Scripts\\python.exe -m app`."""

from __future__ import annotations

import uvicorn

from app.cli import stackruntime
from app.cli.build import load_web_approval
from app.cli.paths import paths
from app.config import get_settings
from app.core.egress import EgressPolicy
from app.engines import coding_selector
from app.integrations import integrations_for
from app.llm.wiring import build_router
from app.api.session import login_url
from app.main import create_app
from app.sandbox.runner import DockerSandbox


def main() -> None:
    settings = get_settings()
    where = paths()
    load_web_approval(where)  # what `devpilot setup --web` and `--stack` proved on this computer counts for the dashboard too
    stackruntime.load_approvals(where, print)
    sandbox = DockerSandbox.from_settings(settings)
    # Off by default. Once enabled, the launcher itself refuses to start until a run is approved.
    egress = EgressPolicy.from_file(settings.egress_allowlist_file)
    router = build_router(settings, egress) if settings.llm_routing == "tiered" else None
    coding = coding_selector(settings, egress, sandbox, router)
    # log_config=None keeps the redacting JSON handler installed by create_app.
    # access_log=False: uvicorn's access line includes the query string; the app's own
    # request log records the path only.
    # GitHub, Google Drive and n8n, each only if its own setting enables it (app/integrations.py).
    app = create_app(settings, router=router, sandbox=sandbox, coding=coding, **integrations_for(settings, sandbox))
    print(f"Open this link once to sign the dashboard in (it works once, for ten minutes; no token to paste):\n  {login_url(app.state.web_sessions, settings.dashboard_url)}", flush=True)
    uvicorn.run(
        app,
        host=settings.devpilot_host,
        port=settings.devpilot_port,
        log_config=None,
        access_log=False,
    )


if __name__ == "__main__":
    main()
