"""One place that answers "where does Lab Manager keep things?" (PKG-004).

Nothing here touches the disk when imported.  Directories are only created
when `AppPaths.ensure_dirs()` is called from the application bootstrap.

Why a dataclass instead of module-level constants?  Constants are computed
once at import time and cannot be changed by a test.  An object can be built
with a temporary folder, so tests never touch your real Desktop.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path


def is_frozen() -> bool:
    """True when running from a PyInstaller executable."""
    return bool(getattr(sys, "frozen", False))


def project_root() -> Path:
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class AppPaths:
    project_root: Path
    workspace: Path      # user-visible work area (Desktop/Lab Manager)
    appdata: Path        # per-user private data: settings, logs, database
    identity_dir: Path   # machine-wide: keys + listener pid file

    # -- derived locations -------------------------------------------------
    @property
    def identity_file(self) -> Path:
        return self.identity_dir / "lab_secret.json"

    @property
    def pid_file(self) -> Path:
        return self.identity_dir / "listener.pid"

    @property
    def web_file(self) -> Path:        # present while a web UI is running (per user)
        return self.appdata / "web.json"

    @property
    def console_file(self) -> Path:    # present while a console menu is open (per user)
        return self.appdata / "console.json"

    @property
    def venv_dir(self) -> Path:
        return self.workspace / "venvs"

    @property
    def git_dir(self) -> Path:
        return self.workspace / "git_repos"

    @property
    def backup_dir(self) -> Path:
        return self.workspace / "lab_manager_backups"

    @property
    def report_dir(self) -> Path:
        return self.workspace / "reports"

    @property
    def env_status_file(self) -> Path:
        return self.report_dir / "last_env_status.json"

    @property
    def telemetry_file(self) -> Path:
        return self.report_dir / "inventory.ndjson"

    @property
    def events_file(self) -> Path:
        return self.appdata / "agent_events.ndjson"

    @property
    def plem_profiles_dir(self) -> Path:
        return self.appdata / "plem_profiles"

    @property
    def log_dir(self) -> Path:
        return self.appdata / "logs"

    @property
    def log_file(self) -> Path:
        return self.log_dir / "lab.log"

    @property
    def settings_file(self) -> Path:
        return self.appdata / "settings.json"

    @property
    def db_file(self) -> Path:
        return self.appdata / "lab_manager.db"

    def ensure_dirs(self) -> None:
        for d in (self.workspace, self.appdata, self.log_dir, self.venv_dir, self.plem_profiles_dir,
                  self.git_dir, self.backup_dir, self.report_dir):
            d.mkdir(parents=True, exist_ok=True)


def default_paths(env: dict | None = None) -> AppPaths:
    env = os.environ if env is None else env
    root = project_root()
    override = env.get("LABMANAGER_HOME")
    if override:  # used by tests and portable installs
        base = Path(override)
        return AppPaths(root, base / "workspace", base / "appdata", base / "identity")
    home = Path.home()
    if sys.platform == "win32":
        appdata = Path(env.get("APPDATA") or home / "AppData" / "Roaming") / "Lab Manager"
        programdata = Path(env.get("PROGRAMDATA") or "C:/ProgramData")
        return AppPaths(root, home / "Desktop" / "Lab Manager", appdata, programdata / "LabManager")
    data = home / ".local" / "share" / "lab-manager"
    return AppPaths(root, home / "Lab Manager", data, data / "identity")
