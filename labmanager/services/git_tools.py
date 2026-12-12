"""Git helpers: clone, pull, open Git Bash (SEC-008).  No prompts, no import-time folder creation."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ..context import AppContext
from ..logs import get_logger
from ..results import OpResult, Reporter
from .procs import run_capture, run_streaming

log = get_logger("GitHandler")
URL_RE = re.compile(r"^(https?://|ssh://|git@|git://)[^\s]+$")
REMOTE_URL_RE = re.compile(r"^https://[^\s/@]+(?:\.[^\s/@]+)+(?:/[^\s?#]*)?/?$")
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True)
class GitPlan:
    """A target-bound, re-checkable plan for one fixed remote Git action."""

    operation: str
    name: str
    url: str | None
    target: str
    remote: str | None
    head: str | None
    dirty: bool
    status: str

    def to_dict(self) -> dict:
        return {"operation": self.operation, "name": self.name, "url": self.url,
                "target": self.target, "remote": self.remote, "head": self.head,
                "dirty": self.dirty, "status": self.status}


def repo_name(url: str) -> str:
    name = url.rstrip("/").split("/")[-1].split(":")[-1]
    return re.sub(r"\.git$", "", name) or "repo"


def find_git_bash() -> str | None:
    for p in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe", shutil.which("bash")):
        if p and os.path.exists(p):
            return p
    return None


class GitService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    @property
    def base(self) -> Path:
        return self.ctx.paths.git_dir

    @staticmethod
    def validate_remote_url(url: str) -> str:
        """Accept only public HTTPS repository URLs without embedded credentials."""
        url = str(url or "").strip()
        if len(url) > 1024 or not REMOTE_URL_RE.fullmatch(url):
            raise ValueError("Remote Git accepts HTTPS repository URLs only.")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.username or parsed.password or not parsed.hostname:
            raise ValueError("Remote Git URLs must use HTTPS without embedded credentials.")
        if parsed.query or parsed.fragment:
            raise ValueError("Remote Git URLs may not contain a query string or fragment.")
        return url.rstrip("/")

    @staticmethod
    def validate_repo_name(name: str) -> str:
        name = str(name or "").strip()
        if not REPO_NAME_RE.fullmatch(name) or name in {".", ".."}:
            raise ValueError("Repository name contains unsupported characters.")
        return name

    def _git_available(self) -> None:
        if not shutil.which("git"):
            raise ValueError("Git was not found on this endpoint.")

    def _target(self, name: str) -> Path:
        name = self.validate_repo_name(name)
        base = self.base.resolve()
        target = (base / name).resolve()
        if target.parent != base:
            raise ValueError("Repository target must remain inside the fixed Git workspace.")
        return target

    def _capture(self, args: list[str], *, cwd: Path | None = None):
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        return run_capture(args, timeout=30, cwd=cwd, env=env)

    def _state(self, target: Path) -> tuple[str, str, str, bool]:
        remote = self._capture(["git", "-C", str(target), "remote", "get-url", "origin"])
        head = self._capture(["git", "-C", str(target), "rev-parse", "HEAD"])
        branch = self._capture(["git", "-C", str(target), "symbolic-ref", "--quiet", "--short", "HEAD"])
        status = self._capture(["git", "-C", str(target), "status", "--porcelain", "--untracked-files=normal"])
        if not remote.ok or not head.ok or not branch.ok:
            raise ValueError("The selected folder is not a usable Git repository with a checked-out branch.")
        origin = self.validate_remote_url(remote.stdout.strip())
        if status.error:
            raise ValueError(status.error)
        return origin, head.stdout.strip(), status.stdout.strip(), bool(status.stdout.strip())

    def plan_remote(self, operation: str, *, url: str | None = None, name: str | None = None) -> GitPlan:
        self._git_available()
        self.base.mkdir(parents=True, exist_ok=True)
        if operation == "git.clone":
            canonical_url = self.validate_remote_url(url or "")
            expected_name = repo_name(canonical_url)
            repo = self.validate_repo_name(name or expected_name)
            if repo != expected_name:
                raise ValueError("Repository name must match the HTTPS repository name.")
            target = self._target(repo)
            if target.exists():
                raise ValueError(f"Repository target '{repo}' already exists in the endpoint Git workspace.")
            return GitPlan(operation, repo, canonical_url, str(target), None, None, False, "Target folder is available for clone.")
        if operation == "git.pull":
            repo = self.validate_repo_name(name or "")
            target = self._target(repo)
            if not target.is_dir() or not (target / ".git").exists():
                raise ValueError(f"'{repo}' is not a registered repository in the endpoint Git workspace.")
            origin, head, status, dirty = self._state(target)
            if dirty:
                raise ValueError("The repository has local changes or untracked files; refusing remote pull.")
            return GitPlan(operation, repo, origin, str(target), origin, head, False,
                           f"Clean branch at {head[:12]} is ready for fast-forward-only pull.")
        raise ValueError("Unsupported remote Git operation.")

    def execute_remote(self, plan: GitPlan, reporter: Reporter) -> OpResult:
        self._git_available()
        target = self._target(plan.name)
        hooks = self.base / ".labmanager-empty-hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        if plan.operation == "git.clone":
            reporter.log(f"Cloning {plan.name} into the endpoint Git workspace ...")
            result = run_streaming(["git", "-c", f"core.hooksPath={hooks}", "clone", "--progress", "--",
                                    str(plan.url), str(target)], reporter, timeout=1800, env=env)
        elif plan.operation == "git.pull":
            reporter.log(f"Updating {plan.name} with fast-forward-only pull ...")
            result = run_streaming(["git", "-c", f"core.hooksPath={hooks}", "-C", str(target),
                                    "pull", "--ff-only", "--no-edit"], reporter, timeout=900, env=env)
        else:
            return OpResult.failure("Unsupported remote Git operation.")
        if not result.ok:
            return OpResult.failure(f"Remote Git operation failed for {plan.name}.",
                                    name=plan.name, output=result.stdout[-2000:])
        head = self._capture(["git", "-C", str(target), "rev-parse", "HEAD"])
        return OpResult.success(f"Remote Git operation completed for {plan.name}.",
                                operation=plan.operation, name=plan.name, target=str(target),
                                head=head.stdout.strip() if head.ok else "")

    def clone(self, urls: list[str], reporter: Reporter) -> OpResult:
        if not shutil.which("git"):
            return OpResult.failure("Git was not found. Install Git and make sure it is on PATH.")
        self.base.mkdir(parents=True, exist_ok=True)
        done, failed = [], []
        for url in [u.strip() for u in urls if u.strip()]:
            if not URL_RE.match(url):
                failed.append({"url": url, "error": "not a recognised repository URL"})
                continue
            target = self.base / repo_name(url)
            if target.exists():
                failed.append({"url": url, "error": f"{target.name} already exists"})
                continue
            reporter.log(f"Cloning {url} into {target} ...")
            # '--' ends option parsing: a URL can never be mistaken for a git option
            r = run_streaming(["git", "clone", "--progress", "--", url, str(target)], reporter, timeout=1800)
            if r.ok:
                done.append(url)
                log.info("SUCCESS: cloned %s", url)
            else:
                failed.append({"url": url, "error": r.error or "git clone failed (see output)"})
        return OpResult(bool(done), f"Cloned {len(done)}, failed {len(failed)}.", {"cloned": done, "failed": failed})

    def list_repos(self) -> list[dict]:
        if not self.base.is_dir():
            return []
        return [{"name": d.name, "path": str(d)} for d in sorted(self.base.iterdir())
                if d.is_dir() and (d / ".git").exists()]

    def pull(self, name: str, reporter: Reporter) -> OpResult:
        repo = next((Path(r["path"]) for r in self.list_repos() if r["name"] == name), None)
        if not repo:
            return OpResult.failure(f"'{name}' is not a repository in {self.base}.")
        r = run_streaming(["git", "-C", str(repo), "pull"], reporter, timeout=600)
        return OpResult(r.ok, f"Updated {name}." if r.ok else f"Pull failed for {name}.")
