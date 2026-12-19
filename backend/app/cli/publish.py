"""`devpilot publish`: push a finished, verified build to GitHub, to its main branch or, with --pr, to a new branch.

Only a build DevPilot itself would let you download can be published, by the same rule (verification/artifact.decide). What is
about to be pushed, and where, is shown from the finished local commit, and nothing leaves this computer before a typed yes.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from sqlalchemy import select

from app.cli import credentials, gemini_key, github_token
from app.cli.paths import Paths
from app.cli.userconfig import UserConfig
from app.config import Settings
from app.core.egress import EgressPolicy
from app.core.redaction import Redactor
from app.db.models import Project, Run, RunState
from app.db.session import create_db_engine, create_session_factory, init_db
from app.llm.commit_message import MAX_USD, compose
from app.repos.git_push import Pushed, PushError, Target, parse_target, push_project
from app.repos.github_write import GitHubWriteError, GitHubWriter
from app.stacks.templates import slug
from app.tools.adapters.workspace_fs import WorkspaceFS
from app.verification import artifact


def finished(paths: Paths, wanted: str | None) -> tuple[Run, Project] | str:
    if not paths.database.is_file():
        return "No builds yet."
    engine = create_db_engine(Settings(_env_file=None, devpilot_api_token="x" * 32, database_url=f"sqlite:///{paths.database.as_posix()}"))
    try:
        init_db(engine)
        with create_session_factory(engine)() as s:
            query = select(Run, Project).join(Project, Run.project_id == Project.id).where(Run.state == RunState.COMPLETED).order_by(Run.ended_at.desc())
            rows = [(r, p) for r, p in s.execute(query) if wanted is None or r.id.startswith(wanted.strip().lower())]
            s.expunge_all()
    finally:
        engine.dispose()
    if not rows:
        return "No finished build matches. `devpilot runs` lists them." if wanted else "No build has finished yet."
    if wanted is not None and len(rows) > 1:
        return f"{len(rows)} finished builds match {wanted!r}: give more of the ID."
    return rows[0]


def _router(paths: Paths, config: UserConfig) -> Any:
    from app.cli.tiered import tiered_settings
    from app.llm.wiring import build_router, routing_problem

    settings = tiered_settings(paths, config, cap_usd=MAX_USD)
    return None if routing_problem(settings) else build_router(settings, EgressPolicy.from_file(settings.egress_allowlist_file))


def publish_command(
    paths: Paths, config: UserConfig, *, wanted: str | None, repo: str, pull_request: bool, branch: str | None, create: bool, public: bool, message: str | None, assume_yes: bool, ai_message: bool = True,
    io: Any = None, router: Any = None, push: Callable[..., Pushed | None] = push_project, writer: Callable[[EgressPolicy, str], GitHubWriter] = GitHubWriter,
) -> int:  # fmt: skip
    from app.cli.build import ConsoleIO

    io = io or ConsoleIO()
    try:
        target = parse_target(repo)
    except PushError as exc:
        io.say(f"Refused: {exc}.")
        return 2
    found = finished(paths, wanted)
    if isinstance(found, str):
        io.say(found)
        return 2
    run, project = found
    token = github_token.load(paths.github_credentials)
    if create and token is None:
        io.say("Refused: --create needs a GitHub token. Run `devpilot setup --github-token`, or make the repository on github.com first.")
        return 2
    redactor = Redactor([k for k in (token, credentials.load_key(paths.credentials), gemini_key.load(paths.gemini_credentials)) if k])
    fs = WorkspaceFS(paths.workspaces, max_file_bytes=20_000_000, max_files=20_000)
    report = json.loads(run.report_json or "null")
    delivery = artifact.decide(report, fs.list_files(project.id) if fs.has_project(project.id) else [], lambda p: fs.read_bytes(project.id, p), redactor)
    if delivery.reason is not None:
        io.say(f"Refused: {delivery.reason}.")
        return 1
    files = {rel: fs.read_bytes(project.id, rel) for rel in fs.list_files(project.id)}  # all of them: the push guard names what it leaves out
    if pull_request and branch is None:
        branch = f"devpilot/{slug(project.name)}-{run.id[:6]}"

    if message is None:
        if ai_message and config.tiered:
            io.say(f"Asking the cheapest model for a commit message (file names only, at most ${MAX_USD:.2f})…")
            router = router or _router(paths, config)
        message, _cost = compose(router if ai_message and config.tiered else None, project=project.name, summary=run.status_detail or "", paths=sorted(files), trailer=f"Verified by DevPilot AI (run {run.id}).")

    egress = EgressPolicy.from_file(Settings(_env_file=None, devpilot_api_token="x" * 32).egress_allowlist_file)
    if create:
        kind = "public" if public else "private"
        if not assume_yes and io.ask(f"Create the {kind} repository {target.name} on GitHub? Type yes: ").strip().lower() != "yes":
            io.say("Nothing was created or pushed.")
            return 0
        try:
            writer(egress, str(token)).create_empty_repository(target.name, private=not public, description=project.name)
        except GitHubWriteError as exc:
            io.say(f"The repository was not created: {exc}")
            return 1
        io.say(f"Created {target.name} ({kind}).")

    def confirm(planned: Pushed) -> bool:
        io.say(_describe(planned, target, message or ""))
        return assume_yes or io.ask(f"Push this to {target.name}, branch {planned.branch}? Type yes: ").strip().lower() == "yes"

    try:
        done = push(files, target, message=message, work_dir=paths.work / "publish", redactor=redactor, token=token, branch=branch, confirm=confirm)
    except PushError as exc:
        io.say(f"\nNot published: {exc}.")
        return 1
    if done is None:
        io.say("\nNothing was pushed.")
        return 0
    if done.up_to_date:
        io.say(f"{target.name} already has exactly these files on {done.branch}. Nothing to push.")
        return 0
    io.say(f"\nPushed {len(done.files)} file(s) to https://github.com/{target.name}/tree/{done.branch} as {done.commit[:12]}.")
    if pull_request:
        io.say(_open_pull_request(target, done, message, token, lambda t: writer(egress, t)))
    return 0


def _describe(planned: Pushed, target: Target, message: str) -> str:
    shown = [f"    {name}" for name in planned.files[:40]] + ([f"    … and {len(planned.files) - 40} more"] if len(planned.files) > 40 else [])
    lines = [f"\nTo push: {target.name}, branch {planned.branch}" + (" (a new repository)" if planned.new_repository else ""), "  Commit message:", *(f"    {line}" for line in message.splitlines()),
             f"  Files added or changed ({len(planned.files)}):", *shown]  # fmt: skip
    if planned.left_out:
        lines += [f"  Left out ({len(planned.left_out)}):", *(f"    {path}: {why}" for path, why in planned.left_out[:20])]
    return "\n".join(lines)


def _open_pull_request(target: Target, done: Pushed, message: str, token: str | None, writer: Callable[[str], GitHubWriter]) -> str:
    compare = f"https://github.com/{target.name}/compare/{done.branch}?expand=1"
    if token is None:
        return f"Open the pull request here: {compare}"
    title, _, body = message.partition("\n")
    try:
        return f"Pull request: {writer(token).pull_request_for(target.name, branch=done.branch, title=title, body=body.strip())}"
    except GitHubWriteError as exc:
        return f"The branch is pushed, but the pull request was not opened ({exc}). Open it here: {compare}"
