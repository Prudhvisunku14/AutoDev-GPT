"""`devpilot runs` and `devpilot resume`: see what earlier builds left, and continue one instead of paying for it twice.

Everything a run needs is in DevPilot's own database and folders: the plan, every finished step and the code written so far.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.cli.paths import Paths
from app.cli.userconfig import MAX_CAP_USD, UserConfig
from app.config import Settings
from app.db.models import Project, Run, RunState
from app.db.session import create_db_engine, create_session_factory, init_db

Say = Callable[[str], None]


def resumable(run: Run) -> bool:
    return run.stopped_from is not None if run.is_terminal else run.state is not RunState.CREATED


def _rows(paths: Paths, limit: int = 20) -> list[tuple[Run, str]]:
    if not paths.database.is_file():
        return []
    engine = create_db_engine(Settings(_env_file=None, devpilot_api_token="x" * 32, database_url=f"sqlite:///{paths.database.as_posix()}"))
    try:
        init_db(engine)  # a database from an older version gets the new columns
        with create_session_factory(engine)() as s:
            rows = [(run, name) for run, name in s.execute(select(Run, Project.name).join(Project, Run.project_id == Project.id).order_by(Run.created_at.desc(), Run.id).limit(limit))]
            s.expunge_all()
            return rows
    finally:
        engine.dispose()


def describe(run: Run, name: str) -> str:
    state = f"paused ({run.pause_reason})" if run.pause_reason else f"stopped by {run.outcome}" if run.stopped_from else (run.outcome or run.state.value).lower()
    return f"  {run.id}  {state:32}  ${run.cost_usd:.4f}  {name[:60]}"


def runs_command(paths: Paths, say: Say = print) -> int:
    rows = _rows(paths)
    if not rows:
        say("No builds yet.")
        return 0
    for run, name in rows:
        say(describe(run, name) + ("   <- can be resumed" if resumable(run) else ""))
    return 0


def find(paths: Paths, wanted: str | None) -> tuple[Run, str] | str:
    """The run to resume, or why there is none. An ID may be shortened while it names one run."""
    rows = _rows(paths, limit=200)
    if wanted is None:
        open_runs = [row for row in rows if resumable(row[0])]
        return open_runs[0] if open_runs else "No build can be resumed. `devpilot runs` lists them."
    matches = [row for row in rows if row[0].id.startswith(wanted.strip().lower())]
    if not wanted.strip() or len(matches) != 1:
        return f"{len(matches)} builds match {wanted!r}. `devpilot runs` lists them."
    run, name = matches[0]
    return (run, name) if resumable(run) else f"Build {run.id} is {(run.outcome or run.state.value).lower()}, so there is nothing to resume."


def resume_command(paths: Paths, config: UserConfig, *, wanted: str | None, max_usd: float | None, approve_spend: float | None, output: Path | None, io: Any = None, engine: Any = None) -> int:
    from app.cli import build
    from app.cli.engine import EngineRefused

    io = io or build.ConsoleIO()
    found = find(paths, wanted)
    if isinstance(found, str):
        io.say(found)
        return 2
    run, name = found
    cap = max_usd if max_usd is not None else config.run_cap_usd
    if not 0 < cap <= MAX_CAP_USD:
        io.say(f"Refused: the spending limit must be above 0 and at most ${MAX_CAP_USD:.2f}.")
        return 2
    io.say(f"Resuming {run.id}: {name}\n  It stopped in {run.stopped_from or run.state.value}: {run.status_detail or run.pause_reason or 'the program ended'}\n  Spent so far: ${run.cost_usd:.4f} of this limit of ${cap:.2f}.")
    if run.cost_usd >= cap:
        io.say(f"Refused: ${run.cost_usd:.4f} is already spent, so a limit of ${cap:.2f} leaves nothing. Give a higher one with --max-usd.")
        return 2
    if not build.confirm_spend(config, cap, io, approve_spend, paths=paths):
        io.say("\nNot approved: nothing was started or spent.")
        return 0
    out = output or (Path(config.output_dir) if config.output_dir else Path.cwd() / "devpilot-output")
    try:
        with (engine or build.open_engine)(paths, config, cap, io) as session:
            result = build.continue_run(session, run.id, cap, out, io)
    except EngineRefused as exc:
        io.say(f"\nNothing was spent. {exc}")
        return 1
    except build.BuildError as exc:
        io.say(f"\nThe engine refused: {exc}")
        return 1
    build.summarise(result, io)
    return 0 if result.ok else 1
