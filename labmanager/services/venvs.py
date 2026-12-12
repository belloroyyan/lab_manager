"""Virtual environment management (FUNC-009, SEC-008, ARCH-003).

* commands are argument lists, never shell strings;
* the venv is created directly in its destination (the old code created it in
  the current folder and then moved it, leaving strays if the move failed);
* one failing package no longer aborts the whole upgrade;
* works with Scripts\\ (Windows) and bin/ (Linux/macOS).
"""
from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

from ..context import AppContext
from ..logs import get_logger
from ..results import OpResult, Reporter
from .procs import run_capture, run_streaming
from .safety import normalize_path

log = get_logger("VenvHandler")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def venv_python(venv: Path) -> Path:
    for rel in (("Scripts", "python.exe"), ("bin", "python")):
        p = venv.joinpath(*rel)
        if p.exists():
            return p
    return venv / "Scripts" / "python.exe"


def is_venv(path: Path) -> bool:
    return (path / "pyvenv.cfg").exists() and venv_python(path).exists()


def find_system_python() -> str | None:
    """A Python that can create venvs.  From source that is the running interpreter;
    in a frozen exe `sys.executable` is LabManager.exe, so look on PATH."""
    if not getattr(sys, "frozen", False):
        return sys.executable
    for name in ("python", "python3", "py"):
        found = shutil.which(name)
        if found:
            return found
    return None


def parse_freeze(text: str) -> list[dict]:
    """'name==1.0' -> {name, version}.  Lines like '-e git+...' or 'pkg @ file://' do not crash."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, ver = line.partition("==")
        out.append({"name": name.strip(), "version": ver.strip() if sep else "", "raw": line})
    return out


def validate_package_spec(spec: str) -> str | None:
    """Return an error message or None.  A spec that starts with '-' would be read by pip
    as an OPTION (e.g. --index-url), so it is refused."""
    if not spec or spec.startswith("-"):
        return f"'{spec}' is not a valid package name"
    if re.search(r"[\s\x00-\x1f]", spec):
        return f"'{spec}' contains spaces or control characters"
    return None


class VenvService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    @property
    def default_dir(self) -> Path:
        return self.ctx.paths.venv_dir

    def resolve(self, name_or_path: str, base: str | None = None) -> Path | None:
        """Accepts a full path, or a name inside `base` / the default venv folder."""
        p = Path(name_or_path)
        if p.is_absolute() or len(p.parts) > 1:
            cand = normalize_path(name_or_path)
        else:
            cand = (normalize_path(base) if base else self.default_dir) / name_or_path
        return cand if is_venv(cand) else None

    def list_venvs(self, base: str | None = None) -> list[dict]:
        root = normalize_path(base) if base else self.default_dir
        if not root.is_dir():
            return []
        out = []
        try:
            for d in sorted(root.iterdir()):
                if d.is_dir() and is_venv(d):
                    out.append({"name": d.name, "path": str(d)})
        except PermissionError:
            pass
        return out

    def create(self, names: list[str], destination: str | None, reporter: Reporter) -> OpResult:
        py = find_system_python()
        if not py:
            return OpResult.failure("Python is not installed on this device. Cannot create virtual environments.")
        dest = normalize_path(destination) if destination else self.default_dir
        dest.mkdir(parents=True, exist_ok=True)
        created, skipped, failed = [], [], []
        for name in names:
            if not NAME_RE.match(name):
                failed.append({"name": name, "error": "use letters, digits, '.', '_' or '-' only"})
                continue
            target = dest / name
            if target.exists():
                skipped.append(name)
                reporter.log(f"'{name}' already exists; skipped.", "warning")
                continue
            reporter.log(f"Creating '{name}' with {py} ...")
            r = run_streaming([py, "-m", "venv", str(target)], reporter, timeout=300)
            if r.ok:
                created.append(name)
                log.info("Created venv %s", target)
            else:
                failed.append({"name": name, "error": r.error or r.stdout[-300:]})
        return OpResult(bool(created), f"Created {len(created)}, skipped {len(skipped)}, failed {len(failed)}.",
                        {"created": created, "skipped": skipped, "failed": failed, "destination": str(dest)})

    def packages(self, venv: Path) -> OpResult:
        r = run_capture([str(venv_python(venv)), "-m", "pip", "freeze"], timeout=60)
        if not r.ok:
            return OpResult.failure("pip freeze failed: " + (r.error or r.stderr.strip()[:300]))
        pkgs = parse_freeze(r.stdout)
        pip = run_capture([str(venv_python(venv)), "-m", "pip", "--version"], timeout=30)
        return OpResult.success(f"{len(pkgs)} package(s).", packages=pkgs, pip_version=pip.stdout.strip())

    def install(self, venv: Path, specs: list[str], reporter: Reporter) -> OpResult:
        for s in specs:
            bad = validate_package_spec(s)
            if bad:
                return OpResult.failure(bad)
        if not specs:
            return OpResult.failure("No package names given.")
        reporter.log(f"Installing {len(specs)} package(s) into {venv.name} ...")
        r = run_streaming([str(venv_python(venv)), "-m", "pip", "install", *specs], reporter, timeout=1800)
        return OpResult(r.ok, "Installed." if r.ok else "pip reported an error: " + (r.error or "see output"))

    def upgrade(self, venv: Path, reporter: Reporter) -> OpResult:
        py = str(venv_python(venv))
        reporter.log(f"Upgrading pip in {venv.name} ...")
        run_streaming([py, "-m", "pip", "install", "--upgrade", "pip"], reporter, timeout=600)
        frozen = self.packages(venv)
        if not frozen.ok:
            return frozen
        names = [p["name"] for p in frozen.data["packages"] if p["version"]]
        ok, bad = [], []
        for i, name in enumerate(names, 1):
            if reporter.cancelled:
                break
            reporter.log(f"Upgrading {name} ...")
            r = run_streaming([py, "-m", "pip", "install", "-U", name], reporter, timeout=900)
            (ok if r.ok else bad).append(name)       # keep going after a failure
            reporter.progress(i, len(names), name)
        return OpResult(not bad, f"{venv.name}: {len(ok)} upgraded, {len(bad)} failed.",
                        {"upgraded": ok, "failed": bad})

    def upgrade_all(self, reporter: Reporter) -> OpResult:
        venvs = self.list_venvs()
        if not venvs:
            return OpResult.failure("No virtual environments found in the default folder.")
        results = {}
        for v in venvs:
            if reporter.cancelled:
                break
            results[v["name"]] = self.upgrade(Path(v["path"]), reporter).to_dict()
        return OpResult.success(f"Processed {len(results)} environment(s).", results=results)
