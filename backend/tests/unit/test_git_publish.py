"""Publishing with git: real repositories on disk stand in for GitHub, so clone, staging, commit and push are the real ones."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from app.cli.publish import publish_command
from app.cli.userconfig import UserConfig
from app.core.redaction import Redactor
from app.llm.commit_message import compose, semantic
from app.orchestrator.llm_client import FunctionCall, LLMError, LLMErrorKind, LLMRequest, LLMResponse
from app.repos import git_push, push_guard
from app.repos.git_push import PushError, Target, explain, git_environment, parse_target, push_project
from tests.unit.test_cli_build import ScriptedIO

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
GEMINI = "AIza" + "Sy" + "D" * 33
TOKEN = "ghp_" + "T" * 36
REDACTOR = Redactor([TOKEN])
APP = {"app.py": b"print('hi')\n", "tests/test_app.py": b"def test_ok():\n    assert True\n", ".env.example": b"KEY=\n"}


def git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True, capture_output=True, text=True, encoding="utf-8").stdout.strip()


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    path = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", "--initial-branch=main", str(path)], check=True)
    return path


def seed(tmp_path: Path, remote: Path, files: dict[str, bytes], name: str = "seed") -> Path:
    """Someone else's commit on the remote's main branch."""
    clone = tmp_path / name
    subprocess.run(["git", "clone", "--quiet", str(remote), str(clone)], check=True, capture_output=True)
    for rel, data in files.items():
        (clone / rel).parent.mkdir(parents=True, exist_ok=True)
        (clone / rel).write_bytes(data)
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "their work")
    git(clone, "push", "-q", "origin", "HEAD:main")
    return clone


def push(tmp_path: Path, remote: Path, files: dict[str, bytes], **kw: Any) -> Any:
    return push_project(files, Target(remote.as_uri() if os.name == "nt" else str(remote), "me/app"), message=kw.pop("message", "feat: add the app"), work_dir=tmp_path / "work", redactor=REDACTOR, **kw)


def show(remote: Path, ref: str, path: str) -> bytes:
    return subprocess.run(["git", "-C", str(remote), "show", f"{ref}:{path}"], check=True, capture_output=True).stdout


def tree(remote: Path, ref: str = "main") -> list[str]:
    return git(remote, "ls-tree", "-r", "--name-only", ref).splitlines()


# --- Pushing ---------------------------------------------------------------------------------------------------------


def test_an_empty_repository_gets_the_project_on_main(tmp_path: Path, remote: Path) -> None:
    done = push(tmp_path, remote, {**APP, "win.txt": b"a\r\nb\r\n"}, message="feat: add the app — ünïcode\n\nBody.")
    assert done.branch == "main" and done.new_repository and tree(remote) == [".env.example", ".gitignore", "app.py", "tests/test_app.py", "win.txt"]
    assert git(remote, "log", "-1", "--format=%s", "main") == "feat: add the app — ünïcode" and show(remote, "main", "win.txt") == b"a\r\nb\r\n"  # bytes as verified, whatever autocrlf says
    ignores = show(remote, "main", ".gitignore").decode().splitlines()
    assert ".env" in ignores and ignores.index("!.env.example") > ignores.index(".env.*")
    assert list((tmp_path / "work").iterdir()) == []  # nothing is left behind, read-only git objects included


def test_an_existing_repository_keeps_its_files_and_its_history(tmp_path: Path, remote: Path) -> None:
    seed(tmp_path, remote, {"LICENSE": b"theirs\n", "app.py": b"old\n", ".gitignore": b"mine/\n.env\n"})
    done = push(tmp_path, remote, APP)
    assert set(done.files) == {"app.py", "tests/test_app.py", ".env.example", ".gitignore"} and show(remote, "main", "LICENSE") == b"theirs\n"
    assert show(remote, "main", ".gitignore").startswith(b"mine/\n.env\n") and git(remote, "rev-list", "--count", "main") == "2"
    assert push(tmp_path, remote, APP).up_to_date and git(remote, "rev-list", "--count", "main") == "2"  # publishing twice adds nothing


def test_a_pull_request_goes_to_a_new_branch_and_main_is_untouched(tmp_path: Path, remote: Path) -> None:
    seed(tmp_path, remote, {"README.md": b"x\n"})
    before = git(remote, "rev-parse", "main")
    assert push(tmp_path, remote, APP, branch="devpilot/app-1").branch == "devpilot/app-1"
    assert git(remote, "rev-parse", "main") == before and "app.py" in tree(remote, "devpilot/app-1")
    with pytest.raises(PushError, match="never moves an existing branch"):
        push(tmp_path, remote, {**APP, "b.py": b"x = 1\n"}, branch="devpilot/app-1")
    with pytest.raises(PushError, match="not a valid branch name"):
        push(tmp_path, remote, APP, branch="--force")


def test_a_branch_that_moved_meanwhile_is_never_overwritten(tmp_path: Path, remote: Path) -> None:
    clone = seed(tmp_path, remote, {"README.md": b"x\n"})

    def someone_pushes(_planned: Any) -> bool:
        (clone / "new.txt").write_text("theirs", encoding="utf-8")
        git(clone, "add", "-A")
        git(clone, "commit", "-qm", "in between")
        git(clone, "push", "-q", "origin", "HEAD:main")
        return True

    with pytest.raises(PushError, match="Nothing was overwritten"):
        push(tmp_path, remote, APP, confirm=someone_pushes)
    assert "new.txt" in tree(remote) and "app.py" not in tree(remote)


def test_a_no_sends_nothing(tmp_path: Path, remote: Path) -> None:
    seen: list[Any] = []
    assert push(tmp_path, remote, APP, confirm=lambda p: bool(seen.append(p))) is None
    assert "app.py" in seen[0].files and git(remote, "for-each-ref") == ""


def test_the_remotes_hooks_configuration_and_links_have_no_power(tmp_path: Path, remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "ran"
    templates = tmp_path / "templates" / "hooks"
    templates.mkdir(parents=True)
    for name in ("pre-commit", "pre-push", "post-checkout"):
        (templates / name).write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\n", encoding="utf-8")
        (templates / name).chmod(0o755)
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(templates.parent))
    push(tmp_path, remote, APP)
    assert not marker.exists()
    if os.name != "nt":
        outside = tmp_path / "outside"
        outside.mkdir()
        clone = tmp_path / "evil"
        subprocess.run(["git", "clone", "--quiet", str(remote), str(clone)], check=True, capture_output=True, env={k: v for k, v in os.environ.items() if k != "GIT_TEMPLATE_DIR"})
        (clone / "src").symlink_to(outside)
        git(clone, "add", "-A")
        git(clone, "commit", "-qm", "link")
        git(clone, "push", "-q", "origin", "HEAD:main")
        with pytest.raises(PushError):
            push(tmp_path, remote, {"src/x.py": b"x = 1\n"})
        assert list(outside.iterdir()) == []


# --- The guard -------------------------------------------------------------------------------------------------------


def test_a_credential_blocks_the_push_and_is_never_shown(tmp_path: Path, remote: Path) -> None:
    with pytest.raises(PushError) as caught:
        push(tmp_path, remote, {**APP, "config.py": f'KEY = "{GEMINI}"\n'.encode()})
    assert "config.py" in str(caught.value) and GEMINI not in str(caught.value) and git(remote, "for-each-ref") == ""


def test_what_never_belongs_in_a_repository_is_left_out_and_named(tmp_path: Path, remote: Path) -> None:
    extra = {".env": b"KEY=1", ".env.production": b"KEY=1", "models/best.pt": b"x", "data/train.csv": b"1,2\n" * 400_000, "sample.csv": b"1,2\n", "node_modules/a/index.js": b"x", "tool.exe": b"MZ\x90", "id_rsa": b"x", "dump.zip": b"PK"}
    done = push(tmp_path, remote, {**APP, **extra})
    assert "sample.csv" in tree(remote) and {p for p, _ in done.left_out} == set(extra) - {"sample.csv"} and not set(tree(remote)) & (set(extra) - {"sample.csv"})
    too_big = push_guard.check({"notes.md": b"a" * 11_000_000}, REDACTOR)
    assert "11.0 MB" in too_big.blocked[0] and push_guard.check({".env": b"x"}, REDACTOR).blocked == ("there is no file to push",)


def test_staged_files_are_checked_again_whatever_happened_before(tmp_path: Path, remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = git_push._write

    def slipped_in(clone: Path, files: Any) -> None:
        original(clone, files)
        (clone / "late.py").write_text(f'K = "{GEMINI}"\n', encoding="utf-8")

    monkeypatch.setattr(git_push, "_write", slipped_in)
    with pytest.raises(PushError, match="staged files hold something"):
        push(tmp_path, remote, APP)
    assert git(remote, "for-each-ref") == ""


# --- Addresses, credentials and errors -------------------------------------------------------------------------------


@pytest.mark.parametrize(("text", "name", "ssh"), [("me/app", "me/app", False), ("https://github.com/me/app.git", "me/app", False), ("https://github.com/me/app/", "me/app", False), ("git@github.com:me/app.git", "me/app", True), ("ssh://git@github.com/me/my.app", "me/my.app", True)])
def test_addresses_are_understood(text: str, name: str, ssh: bool) -> None:
    target = parse_target(text)
    assert (target.name, target.ssh) == (name, ssh) and "@" not in target.url.removeprefix("git@")


@pytest.mark.parametrize("text", [f"https://{TOKEN}@github.com/me/app", "https://gitlab.com/me/app", "https://github.com.evil.com/me/app", "../app", "--upload-pack=x", "me/../app", "file:///etc", "me/app; rm -rf", ""])
def test_other_addresses_are_refused_without_echoing_a_token(text: str) -> None:
    with pytest.raises(PushError) as caught:
        parse_target(text)
    assert TOKEN not in str(caught.value)


def test_the_token_is_only_in_gits_environment() -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((argv, kw["env"]))
        return subprocess.CompletedProcess(argv, 128, b"", f"fatal: Authentication failed for 'https://github.com/me/app.git/' {TOKEN}".encode())

    with pytest.raises(PushError) as caught:
        push_project(APP, parse_target("me/app"), message="feat: x", work_dir=Path(os.environ.get("TEMP", "/tmp")) / "dp-push-test", redactor=REDACTOR, token=TOKEN, run=run)
    argv, env = calls[0]
    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert not any(TOKEN in a or encoded in a for a in argv) and encoded in env["GIT_CONFIG_VALUE_0"] and env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert env["GIT_TERMINAL_PROMPT"] == "0" and "BatchMode=yes" in env["GIT_SSH_COMMAND"]
    assert "Contents: Read and write" in str(caught.value) and TOKEN not in str(caught.value)
    clean = git_environment({"OPENAI_API_KEY": "x", "GIT_TRACE_CURL": "1", "PATH": "p"}, None)
    assert "OPENAI_API_KEY" not in clean and "GIT_TRACE_CURL" not in clean and "GIT_CONFIG_COUNT" not in clean


@pytest.mark.parametrize(
    ("stderr", "advice"),
    [("remote: error: GH006: Protected branch update failed", "--pr"), ("remote: - Push cannot contain secrets GH013", "revoke"), ("! [rejected] HEAD -> main (fetch first)", "Nothing was overwritten"),
     ("remote: Permission to me/app.git denied to you. fatal: ... error: 403", "read and write"), ("git@github.com: Permission denied (publickey).", "ssh -T"), ("fatal: unable to access: Could not resolve host: github.com", "internet"),
     ("remote: Repository not found.", "--create"), ("something odd\nlast line", "last line")],
)  # fmt: skip
def test_gits_errors_become_advice(stderr: str, advice: str) -> None:
    assert advice.lower() in explain(stderr).lower()


# --- Commit messages -------------------------------------------------------------------------------------------------


class Model:
    def __init__(self, answer: Any) -> None:
        self.answer, self.requests = answer, []

    def create(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if isinstance(self.answer, LLMError):
            raise self.answer
        return LLMResponse(id="r", function_calls=[FunctionCall("c", "commit_message", json.dumps(self.answer))], cost_usd=0.0001)


def test_a_tier_1_model_writes_the_message_from_names_only() -> None:
    model = Model({"type": "feat", "scope": "API!", "subject": "Export invoices as CSV.", "body": "Lets users download invoices."})
    message, cost = compose(model, project="Invoices", summary="Adds export", paths=["src/a.py"], trailer="Verified.")
    assert message == "feat(api): Export invoices as CSV\n\nLets users download invoices.\n\nVerified." and cost == 0.0001
    assert model.requests[0].tier == 1 and model.requests[0].budget_usd == 0.01


@pytest.mark.parametrize("answer", [{"type": "evil", "subject": "x"}, {"type": "feat", "scope": None, "subject": ""}, ["no"], LLMError(LLMErrorKind.RATE_LIMIT, "busy", charged_usd=0.0)])
def test_a_bad_or_missing_answer_falls_back_to_a_plain_message(answer: Any) -> None:
    assert compose(Model(answer), project="Invoice Export", summary="Done.", paths=[])[0] == "feat: add Invoice Export\n\nDone."


def test_titles_become_headers() -> None:
    assert semantic("Add CSV export.") == "feat: add CSV export" and semantic("fix(api)!: handle empty input") == "fix(api)!: handle empty input"
    assert len(semantic("add " + "very " * 40 + "long title")) <= 72 and semantic("README for users") == "feat: README for users"


# --- devpilot publish ------------------------------------------------------------------------------------------------


def delivered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, simulated: bool = False) -> Any:
    """A finished build in the terminal's own database and folders."""
    from app.cli.paths import paths as make_paths
    from app.config import Settings
    from app.db.models import Project, Run, RunState, new_id, utcnow
    from app.db.session import create_db_engine, create_session_factory, init_db
    from app.verification import artifact

    for name in ("GITHUB_TOKEN", "GH_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    where = make_paths(tmp_path / "home")
    where.ensure()
    engine = create_db_engine(Settings(_env_file=None, devpilot_api_token="x" * 32, database_url=f"sqlite:///{where.database.as_posix()}"))
    init_db(engine)
    with create_session_factory(engine).begin() as s:
        project = Project(id=new_id(), name="Invoice Export", requirement_text="r", workspace_path="w")
        s.add(project)
        s.flush()
        s.add(Run(id="ab" * 16, project_id=project.id, state=RunState.COMPLETED, ended_at=utcnow(), status_detail="Exports invoices.", report_json="{}"))
        folder = where.workspaces / project.id
    engine.dispose()
    for rel, data in {**APP, ".env": b"K=1"}.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_bytes(data)
    if not simulated:
        monkeypatch.setattr(artifact, "unavailable_reason", lambda _report: None)
    return where


def test_publish_shows_everything_and_pushes_only_after_a_yes(tmp_path: Path, remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    where = delivered(tmp_path, monkeypatch)

    def to_disk(files: Any, target: Target, **kw: Any) -> Any:
        assert target.url == "https://github.com/me/app.git"
        return push_project(files, Target(str(remote), target.name), **kw)

    args: dict[str, Any] = {"wanted": None, "repo": "me/app", "pull_request": False, "branch": None, "create": False, "public": False, "message": None, "assume_yes": False, "push": to_disk}
    io = ScriptedIO("no")
    assert publish_command(where, UserConfig(), **args, io=io) == 0 and git(remote, "for-each-ref") == "" and "Nothing was pushed" in io.text
    assert "branch main" in io.text and "feat: add Invoice Export" in io.text and "    app.py" in io.text and ".env: an environment file" in io.text
    io = ScriptedIO("yes")
    assert publish_command(where, UserConfig(), **{**args, "wanted": "abab"}, io=io) == 0
    assert "https://github.com/me/app/tree/main" in io.text and ".env" not in tree(remote) and "app.py" in tree(remote)
    io = ScriptedIO()
    assert publish_command(where, UserConfig(), **{**args, "pull_request": True, "assume_yes": True, "message": "feat: x"}, io=io) == 0 and "already has exactly these files" in io.text


def test_publish_refuses_what_was_not_verified_and_explains_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    where = delivered(tmp_path, monkeypatch, simulated=True)
    args: dict[str, Any] = {"wanted": None, "repo": "me/app", "pull_request": False, "branch": None, "create": False, "public": False, "message": "feat: x", "assume_yes": True}
    io = ScriptedIO()
    assert publish_command(where, UserConfig(), **args, io=io) == 1 and "Refused" in io.text
    assert publish_command(where, UserConfig(), **{**args, "repo": "https://gitlab.com/a/b"}, io=ScriptedIO()) == 2
    io = ScriptedIO()
    assert publish_command(where, UserConfig(), **{**args, "create": True}, io=io) == 2 and "setup --github-token" in io.text
    assert publish_command(where, UserConfig(), **{**args, "wanted": "zz"}, io=ScriptedIO()) == 2
