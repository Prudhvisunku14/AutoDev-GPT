"""Pushing a verified project with the person's own git, over HTTPS with a token, over SSH, or with their saved credentials.

- The work happens in a fresh clone in a temporary folder. The person's own checkout, if they have one, is never touched.
- It only adds and changes files. A file the repository has and the project does not is kept, and nothing is ever forced.
- What is really staged is read back from git and checked again before the commit, so a mistake before it cannot leak.
- The token reaches git through its environment only: not an argument, not a URL, not a file, not the clone's configuration.
- git never asks a question: a missing credential is an error with advice, not a hidden prompt that hangs the build.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.redaction import Redactor
from app.repos import push_guard
from app.repos.github_url import check_ref
from app.tools.adapters.workspace_fs import PathRejected, check_relative_path

Runner = Callable[..., subprocess.CompletedProcess[bytes]]
DEFAULT_BRANCH = "main"
_NAME = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}?"
_HTTPS = re.compile(rf"^(?:https://github\.com/)?({_NAME})(?:\.git)?/?$")
_SSH = re.compile(rf"^(?:git@github\.com:|ssh://git@github\.com/)({_NAME})(?:\.git)?/?$")
_AUTHOR = ("DevPilot AI", "devpilot@users.noreply.github.com")  # only when the person's git has no identity of its own


class PushError(Exception):
    """Safe to show: what happened and what to do about it. Never holds a credential."""


@dataclass(frozen=True)
class Target:
    url: str  # what git is given; never holds a credential
    name: str  # owner/name
    ssh: bool = False


@dataclass(frozen=True)
class Pushed:
    branch: str
    commit: str
    files: tuple[str, ...]  # added or changed
    left_out: tuple[tuple[str, str], ...]
    new_repository: bool
    up_to_date: bool = False


def parse_target(text: str) -> Target:
    """owner/name, an https://github.com/… URL, or an SSH address. Anything else, and any URL with a credential in it, is refused."""
    value = text.strip()
    if re.match(r"^[a-z+]+://[^/]*@", value) and not value.startswith("ssh://git@github.com/"):
        raise PushError("the repository address holds a credential. Give owner/name, and the token through `devpilot setup --github-token` or GITHUB_TOKEN")
    for pattern, ssh in ((_SSH, True), (_HTTPS, False)):
        match = pattern.match(value)
        if match is not None:
            name = match[1]
            if ".." in name or name.endswith((".git", ".")):
                break
            return Target(f"git@github.com:{name}.git" if ssh else f"https://github.com/{name}.git", name, ssh)
    raise PushError(f"{value[:120]!r} is not a GitHub repository: give owner/name, https://github.com/owner/name or git@github.com:owner/name.git")


# What git says, and what it means for the person. The first match wins.
_MEANINGS: tuple[tuple[str, str], ...] = (
    (r"GH013|push protection|secret scanning|contains secrets", "GitHub's push protection found a credential in the commit. Remove it, revoke it if it was real, and publish again"),
    (r"GH006|protected branch|required status check|changes must be made through a pull request", "the branch is protected, so GitHub does not accept a direct push. Publish with --pr instead"),
    (r"GH001|exceeds GitHub's file size limit|large files detected", "a file is over GitHub's size limit"),
    (r"non-fast-forward|fetch first|stale info|\[rejected\]", "the branch moved on GitHub while the project was being pushed. Nothing was overwritten: run the same command again"),
    (r"Repository not found|does not appear to be a git repository|not found", "the repository does not exist, or your credential cannot see it. Check the name and the token's access, or add --create to make it"),
    (r"Authentication failed|could not read Username|invalid credentials|HTTP 401|terminal prompts disabled|Invalid username or (?:token|password)", "GitHub did not accept the credential. Run `devpilot setup --github-token` with a token that has Contents: Read and write on this repository, or use its SSH address"),
    (r"Permission to .* denied|HTTP 403|The requested URL returned error: 403|Write access to repository not granted", "this credential may read the repository but not write to it. The token needs Contents: Read and write"),
    (r"Permission denied \(publickey|Host key verification failed|no such identity", "SSH is not set up for GitHub: `ssh -T git@github.com` must work in this terminal first"),
    (r"Could not resolve host|Failed to connect|Connection (?:timed out|refused|reset)|unable to access", "GitHub could not be reached. Check the internet connection, a VPN or a proxy"),
)  # fmt: skip


def explain(stderr: str) -> str:
    for pattern, meaning in _MEANINGS:
        if re.search(pattern, stderr, re.IGNORECASE):
            return meaning
    lines = [line for line in stderr.strip().splitlines() if line.strip()]
    return f"git said: {lines[-1][:300]}" if lines else "git failed without saying why"


class Git:
    def __init__(self, folder: Path, *, token: str | None, redactor: Redactor, run: Runner = subprocess.run, hooks: Path) -> None:
        self.folder = folder
        self._run = run
        self._redactor = redactor
        self._env = git_environment(os.environ, token)
        self.options = ["-c", f"core.hooksPath={hooks.as_posix()}", "-c", "core.autocrlf=false", "-c", "core.longpaths=true", "-c", "core.symlinks=false", "-c", "core.fsmonitor=false",
                         "-c", "commit.gpgsign=false", "-c", "advice.detachedHead=false"]  # fmt: skip

    def raw(self, *args: str, cwd: Path | None = None, timeout: float = 300.0, ok: tuple[int, ...] = (0,)) -> bytes:
        try:
            done = self._run(["git", *self.options, *args], cwd=str(cwd or self.folder), env=self._env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        except FileNotFoundError as exc:
            raise PushError("git is not installed or not on PATH: install Git for Windows from https://git-scm.com") from exc
        except subprocess.TimeoutExpired as exc:
            raise PushError(f"git {args[0]} did not finish in {timeout:.0f} seconds. Nothing was overwritten") from exc
        if done.returncode not in ok:
            said = self._redactor.redact_text(done.stderr.decode("utf-8", errors="replace"))
            raise PushError(f"{args[0]} failed: {explain(said)}")
        return done.stdout

    def text(self, *args: str, **kw: Any) -> str:
        return self.raw(*args, **kw).decode("utf-8", errors="replace").strip()


def git_environment(base: Mapping[str, str], token: str | None) -> dict[str, str]:
    """git's environment: no prompt of any kind, and the token as a header for github.com only, set where only git can see it."""
    env = {k: v for k, v in base.items() if not k.upper().startswith(("GIT_CONFIG_", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_ASKPASS", "GIT_TRACE", "GIT_CURL_VERBOSE"))}
    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "DEVPILOT_API_TOKEN"):
        env.pop(name, None)  # git and its helpers have no use for them
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_SSH_COMMAND="ssh -oBatchMode=yes -oConnectTimeout=20", LC_ALL="C")
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader", GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {basic}",
                   GIT_CONFIG_KEY_1="credential.helper", GIT_CONFIG_VALUE_1="")  # fmt: skip  # the given token is used, not a saved one
    return env


def remove_tree(path: Path) -> None:
    """git marks its objects read-only, and Windows refuses to delete a read-only file."""

    def writable(function: Callable[[str], object], name: str, _error: BaseException) -> None:
        try:
            os.chmod(name, stat.S_IWRITE | stat.S_IREAD)
            function(name)
        except OSError:
            pass

    shutil.rmtree(path, onexc=writable)


@contextmanager
def _scratch(parent: Path) -> Iterator[Path]:
    parent.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="push-", dir=parent))
    try:
        yield folder
    finally:
        remove_tree(folder)


def push_project(
    files: Mapping[str, bytes], target: Target, *, message: str, work_dir: Path, redactor: Redactor, token: str | None = None, branch: str | None = None,
    confirm: Callable[[Pushed], bool] | None = None, run: Runner = subprocess.run,
) -> Pushed | None:  # fmt: skip
    """One commit with the project's files, pushed to the repository's default branch, or to a new `branch`. `confirm` sees
    exactly what would be pushed, after it is committed locally; a no ends it with nothing sent, and the answer is None."""
    checked = push_guard.check(files, redactor)
    if checked.blocked:
        raise PushError("nothing was pushed: " + "; ".join(checked.blocked[:5]))
    if branch is not None:
        try:
            check_ref(branch)
        except ValueError as exc:
            raise PushError(f"{branch!r} is not a valid branch name: {exc}") from exc
    with _scratch(work_dir) as scratch:
        hooks, clone = scratch / "no-hooks", scratch / "clone"
        hooks.mkdir()
        git = Git(scratch, token=None if target.ssh else token, redactor=redactor, run=run, hooks=hooks)
        git.raw("clone", "--quiet", "--depth", "1", "--no-tags", "--", target.url, str(clone), timeout=600)
        git.folder = clone
        empty = git.raw("rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1)) == b""
        default = DEFAULT_BRANCH if empty else git.text("symbolic-ref", "--short", "HEAD")
        if branch is not None and empty:
            raise PushError("the repository is empty, so there is nothing a pull request could be compared with. Publish without --pr first")
        goes_to = branch or default
        if branch is not None and git.raw("ls-remote", "--heads", "origin", f"refs/heads/{branch}"):
            raise PushError(f"{target.name} already has a branch {branch!r}. DevPilot never moves an existing branch: choose another with --branch")
        if empty or branch is not None:
            git.raw("checkout", "--quiet", "-B", goes_to)
        _write(clone, checked.files)
        git.raw("add", "--all")
        staged = _check_staged(git, redactor)
        if not staged:
            return Pushed(goes_to, "" if empty else git.text("rev-parse", "HEAD"), (), checked.left_out, empty, up_to_date=True)
        identity = [] if git.raw("config", "user.email", ok=(0, 1)).strip() else ["-c", f"user.name={_AUTHOR[0]}", "-c", f"user.email={_AUTHOR[1]}"]
        git.options += identity
        (scratch / "message.txt").write_text(message.strip() + "\n", encoding="utf-8", newline="\n")  # a file: no shell or code page can change it
        git.raw("commit", "--quiet", "--no-verify", "--file", str(scratch / "message.txt"))
        result = Pushed(goes_to, git.text("rev-parse", "HEAD"), tuple(staged), checked.left_out, empty)
        if confirm is not None and not confirm(result):
            return None
        git.raw("push", "--quiet", "--no-verify", "origin", f"HEAD:refs/heads/{goes_to}", timeout=600)  # no --force, ever
        return result


def _write(clone: Path, files: Mapping[str, bytes]) -> None:
    root = clone.resolve()
    for rel, data in files.items():
        try:
            check_relative_path(rel)
        except PathRejected as exc:
            raise PushError(f"{rel!r} cannot be pushed: {exc}") from exc
        path = clone / rel
        for parent in (path, *path.parents):  # the repository's own content is not trusted: a link in it could lead outside
            if parent == clone:
                break
            if parent.is_symlink() or (parent != path and parent.is_file()):  # git writes a link as a plain file here
                raise PushError(f"{rel!r} cannot be written: the repository already has a file or link named {parent.relative_to(clone).as_posix()!r}")
        if path.is_dir() or not path.resolve().is_relative_to(root) or ".git" in (p.lower() for p in Path(rel).parts):
            raise PushError(f"{rel!r} cannot be written into the repository")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    ignore = clone / ".gitignore"
    ignore.write_text(push_guard.with_ignores(ignore.read_text(encoding="utf-8", errors="replace") if ignore.is_file() else None), encoding="utf-8", newline="\n")


def _check_staged(git: Git, redactor: Redactor) -> list[str]:
    """The added and changed files exactly as git holds them, checked once more. This is the last look before a commit."""
    names = [n for n in git.raw("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").decode("utf-8", errors="replace").split("\0") if n]
    staged = {name: git.raw("show", f":{name}") for name in names}
    if not staged:
        return []
    found = push_guard.check(staged, redactor)
    if found.blocked or found.left_out:
        problems = [*found.blocked, *(f"{path}: {why}" for path, why in found.left_out)]
        raise PushError("nothing was pushed, because the staged files hold something that must stay out: " + "; ".join(problems[:5]))
    return names
