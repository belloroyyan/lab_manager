"""Settings: defaults, validation, migration and a small store object.

Fixes in this module
  FUNC-002  one validated port setting (LISTENER.port) used by every component
  PKG-003   defaults are generated from the *current* user's home folder
  ARCH-002  `SettingsStore.current()` re-reads the file when it changes, so no
            module keeps a stale copy of the configuration
  ARCH-005  `validate()` checks types, ranges and cross-field relationships
  ARCH-008  `schema_version` + `migrate()` + backup-before-migrate
  UX-004    the whole object is validated before it is saved
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__
from .logs import get_logger

log = get_logger("Settings")
SCHEMA_VERSION = 2
DEFAULT_PORT = 8088

# keys the UI must never let a user edit (internal bookkeeping)
IMMUTABLE_KEYS = {"app_ver", "role", "schema_version", "first_run"}

BOUNDS = {  # key -> (min, max)
    "port": (1024, 65535),
    "max_port_attempts": (1, 25),
    "ping_timeout": (100, 5000),
    "listening_window": (1, 30),
    "max_clock_skew_seconds": (30, 3600),
    "report_retention_days": (0, 3650),
    "event_retention_count": (100, 100000),
    "min_age_hours": (0, 24 * 365),
}


def default_settings(home: Path | None = None) -> dict:
    home = Path(home) if home else Path.home()
    la = home / "AppData" / "Local" / "Programs"
    py_paths: list[str] = []
    for ver in ("312", "311", "313", "314"):
        py_paths += [f"C:/Python{ver}/python.exe", f"C:/Program Files/Python{ver}/python.exe",
                     str(la / f"Python{ver}" / "python.exe")]
    return {
        "schema_version": SCHEMA_VERSION,
        "GENERAL": {"app_ver": __version__, "role": "Admin", "first_run": True,
                    "school_name": "UNIOSUN", "lab_name": "UNIOSUN FOCIT Lab"},
        "NETWORK": {"max_port_attempts": 5, "auto_scan_on_startup": True, "ping_timeout": 500},
        "LISTENER": {"port": DEFAULT_PORT, "listening_window": 5},
        "BACKUP": {
            "skip": True,  # FUNC-008: safe exclusions ON, matching the README
            "default_destination": "lab_manager_backups",
            "extensions": {
                "Images": [".jpg", ".png", ".jpeg", ".jfif", ".jp2", ".heic", ".ico"],
                "Audio": [".mp3", ".wav", ".aac"],
                "Videos": [".mp4", ".mkv"],
                "Documents": [".pdf", ".docx", ".txt", ".pptx", ".xlsx", ".epub"],
                "Code": [".py", ".cpp", ".js", ".css", ".json", ".ipynb", ".ini"],
                "Archives": [".zip", ".rar"],
                "Subtitles": [".srt", ".ass"],
                "Executables": [".exe", ".apk", ".msi"],
                "Others": [],
            },
            "forbidden_extensions": [".exe", ".msi", ".bat", ".cmd", ".sys", ".dll", ".lnk", ".spec"],
            "ignored_folders": ["venv", ".git", "__pycache__", "node_modules",
                                "backup_staging", "lab_manager_backups"],
            "default_sources": [],
            "default_venv_destination": str(home / "Desktop"),
        },
        "CLEANUP": {"min_age_hours": 24, "extra_paths": [], "exclude_patterns": []},
        "SOFTWARE_CHECKS": {
            "Python": {"command": ["py", "python", "python3"], "paths": py_paths,
                       "version_flag": "--version"},
            "VS Code": {"command": ["code"],
                        "paths": [str(la / "Microsoft VS Code" / "Code.exe")],
                        "version_flag": "--version"},
            "Git": {"command": ["git"], "paths": ["C:/Program Files/Git/cmd/git.exe"],
                    "version_flag": "--version"},
        },
        "SECURITY": {"manage_firewall_rules": True, "require_admin_privileges": False,
                     "max_clock_skew_seconds": 300, "lockdown_mode": False,
                     "agent_only_mode": False,
                     "allowed_capabilities": []},
        "PRIVACY": {"collect_hardware_identifiers": True, "report_retention_days": 90, "event_retention_count": 2000},
        "HEALTH": {"dirs_to_check": [str(home / "Desktop" / "Lab Manager" / "venvs")],
                   "list_packages": False, "save_reports": True},
    }


# --------------------------------------------------------------------------
# Ports: ONE object that every component receives (FUNC-002)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class PortConfig:
    listener_port: int = DEFAULT_PORT
    max_attempts: int = 5

    def candidates(self) -> list[int]:
        """Ports an agent may be using: the configured one, then the next few."""
        return [self.listener_port + i for i in range(self.max_attempts)
                if self.listener_port + i <= 65535]


def port_config(settings: dict) -> PortConfig:
    """Never raises: a damaged value falls back to the default."""
    lo, hi = BOUNDS["port"]
    port = settings.get("LISTENER", {}).get("port", DEFAULT_PORT)
    if not isinstance(port, int) or isinstance(port, bool) or not lo <= port <= hi:
        port = DEFAULT_PORT
    a_lo, a_hi = BOUNDS["max_port_attempts"]
    attempts = settings.get("NETWORK", {}).get("max_port_attempts", 5)
    if not isinstance(attempts, int) or isinstance(attempts, bool) or not a_lo <= attempts <= a_hi:
        attempts = 5
    return PortConfig(port, attempts)


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------
def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _str_list(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(i, str) for i in v)


def validate(s: dict) -> list[str]:
    """Return a list of human-readable problems (empty list = valid)."""
    errs: list[str] = []
    for section in ("GENERAL", "NETWORK", "LISTENER", "BACKUP", "CLEANUP", "SOFTWARE_CHECKS",
                    "SECURITY", "PRIVACY", "HEALTH"):
        if not isinstance(s.get(section), dict):
            errs.append(f"{section} section is missing or not an object")
    if errs:
        return errs

    def ranged(section: str, key: str) -> None:
        v = s[section].get(key)
        lo, hi = BOUNDS[key]
        if not _is_int(v) or not lo <= v <= hi:
            errs.append(f"{section}.{key} must be a whole number between {lo} and {hi}")

    ranged("LISTENER", "port")
    ranged("LISTENER", "listening_window")
    ranged("NETWORK", "max_port_attempts")
    ranged("NETWORK", "ping_timeout")
    ranged("SECURITY", "max_clock_skew_seconds")
    ranged("PRIVACY", "report_retention_days")
    ranged("PRIVACY", "event_retention_count")
    ranged("CLEANUP", "min_age_hours")

    # cross-field relationship (UX-004): the scanned port range must fit
    port, attempts = s["LISTENER"].get("port"), s["NETWORK"].get("max_port_attempts")
    if _is_int(port) and _is_int(attempts) and port + attempts - 1 > 65535:
        errs.append("LISTENER.port + NETWORK.max_port_attempts goes past port 65535")

    for sec, key in (("NETWORK", "auto_scan_on_startup"), ("BACKUP", "skip"),
                     ("SECURITY", "manage_firewall_rules"), ("SECURITY", "require_admin_privileges"),
                     ("SECURITY", "lockdown_mode"), ("SECURITY", "agent_only_mode"),
                     ("PRIVACY", "collect_hardware_identifiers"), ("HEALTH", "list_packages"),
                     ("HEALTH", "save_reports")):
        if not isinstance(s[sec].get(key), bool):
            errs.append(f"{sec}.{key} must be true or false")

    allowed = s["SECURITY"].get("allowed_capabilities")
    if (not isinstance(allowed, list) or len(allowed) > 32
            or not all(isinstance(item, str) and item.strip() and len(item) <= 80 for item in allowed)):
        errs.append("SECURITY.allowed_capabilities must be a list of up to 32 non-empty task names")

    for key in ("school_name", "lab_name"):
        v = s["GENERAL"].get(key)
        if not isinstance(v, str) or not v.strip() or len(v) > 80:
            errs.append(f"GENERAL.{key} must be 1-80 characters")

    b = s["BACKUP"]
    if not isinstance(b.get("default_destination"), str) or not b["default_destination"].strip():
        errs.append("BACKUP.default_destination must not be empty")
    exts = b.get("extensions")
    if not isinstance(exts, dict) or not all(_str_list(v) for v in exts.values()):
        errs.append("BACKUP.extensions must map category names to lists of extensions")
    else:
        for cat, lst in exts.items():
            errs += [f"BACKUP.extensions.{cat}: '{e}' must start with '.'" for e in lst
                     if not e.startswith(".")]
    for key in ("forbidden_extensions", "ignored_folders", "default_sources", "default_venv_destination"):
        if key == "default_venv_destination":
            if not isinstance(b.get(key), str):
                errs.append("BACKUP.default_venv_destination must be text")
        elif not _str_list(b.get(key)):
            errs.append(f"BACKUP.{key} must be a list of text values")
    errs += [f"BACKUP.forbidden_extensions: '{e}' must start with '.'"
             for e in b.get("forbidden_extensions", []) if isinstance(e, str) and not e.startswith(".")]
    errs += [f"BACKUP.ignored_folders: '{f}' must be a folder name, not a path"
             for f in b.get("ignored_folders", []) if isinstance(f, str) and re.search(r"[\\/]", f)]

    for key in ("extra_paths", "exclude_patterns"):
        if not _str_list(s["CLEANUP"].get(key)):
            errs.append(f"CLEANUP.{key} must be a list of text values")
    if not _str_list(s["HEALTH"].get("dirs_to_check")):
        errs.append("HEALTH.dirs_to_check must be a list of text values")

    for name, info in s["SOFTWARE_CHECKS"].items():
        if (not isinstance(info, dict) or not _str_list(info.get("command"))
                or not _str_list(info.get("paths")) or not isinstance(info.get("version_flag"), str)):
            errs.append(f"SOFTWARE_CHECKS.{name} needs command[], paths[] and version_flag")
    return errs


# --------------------------------------------------------------------------
# Migration
# --------------------------------------------------------------------------
_USER_DIR = re.compile(r"^([A-Za-z]:[\\/]+Users[\\/]+)([^\\/]+)", re.IGNORECASE)


def _rehome(obj: Any, home: Path, changes: list[str]) -> Any:
    """Replace another user's profile folder with the current user's (PKG-003)."""
    if isinstance(obj, str):
        m = _USER_DIR.match(obj)
        if m and m.group(2).lower() != home.name.lower():
            changes.append(f"re-homed path {obj!r}")
            return str(home) + obj[m.end():]
        return obj
    if isinstance(obj, list):
        return [_rehome(i, home, changes) for i in obj]
    if isinstance(obj, dict):
        return {k: _rehome(v, home, changes) for k, v in obj.items()}
    return obj


def migrate(raw: dict, home: Path | None = None) -> tuple[dict, list[str]]:
    """Bring an old settings dict up to SCHEMA_VERSION.  Returns (settings, changes)."""
    home = Path(home) if home else Path.home()
    s = copy.deepcopy(raw)
    changes: list[str] = []
    version = s.get("schema_version", 1)
    if not isinstance(version, int):
        version = 1
    if version < 2:
        listener = s.setdefault("LISTENER", {})
        if listener.pop("secret_key", None) is not None:
            changes.append("removed legacy LISTENER.secret_key placeholder")
        net = s.get("NETWORK", {})
        old_port = net.pop("default_port", None)
        if old_port is not None:
            changes.append(f"NETWORK.default_port ({old_port}) folded into LISTENER.port "
                           f"({listener.get('port', DEFAULT_PORT)})")
        s = _rehome(s, home, changes)
        backup = s.get("BACKUP", {})
        if backup.get("skip") is False:
            backup["skip"] = True
            changes.append("BACKUP.skip switched to true (safe exclusions, as the README says)")
        for name, flags in (("VS Code", {"--v": "--version"}), ("Git", {"-v": "--version"})):
            info = s.get("SOFTWARE_CHECKS", {}).get(name)
            if info and info.get("version_flag") in flags:
                info["version_flag"] = flags[info["version_flag"]]
                changes.append(f"SOFTWARE_CHECKS.{name}.version_flag corrected")
        git = s.get("SOFTWARE_CHECKS", {}).get("Git")
        if git:
            git["paths"] = [p + "/cmd/git.exe" if re.search(r"Git/?$", p.replace("\\", "/")) else p
                            for p in git.get("paths", [])]
        s["schema_version"] = 2
    return s, changes


def _deep_merge(defaults: dict, user: dict) -> dict:
    """Defaults fill any gaps; the user's values win."""
    out = copy.deepcopy(defaults)
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in ("extensions", "SOFTWARE_CHECKS"):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------
class SettingsValidationError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class SettingsStore:
    def __init__(self, path: Path, home: Path | None = None, event_store=None):
        self.path = Path(path)
        self.home = Path(home) if home else Path.home()
        self.event_store = event_store
        self._lock = threading.RLock()
        self._cache: dict | None = None
        self._mtime: float | None = None
        self.problems: list[str] = []      # validation problems found at load time
        self.migration_notes: list[str] = []

    # -- reading ---------------------------------------------------------
    def load(self) -> dict:
        with self._lock:
            settings = self._read_and_migrate()
            self._cache = settings
            self._mtime = self._stat_mtime()
            return copy.deepcopy(settings)

    def current(self) -> dict:
        """Cached copy, refreshed automatically when the file changes on disk."""
        with self._lock:
            if self._cache is None or self._stat_mtime() != self._mtime:
                return self.load()
            return copy.deepcopy(self._cache)

    def _stat_mtime(self) -> float | None:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return None

    def _read_and_migrate(self) -> dict:
        defaults = default_settings(self.home)
        if not self.path.exists():
            log.info("settings.json not found; creating defaults at %s", self.path)
            self._write(defaults)
            return defaults
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("top level is not an object")
        except (json.JSONDecodeError, ValueError, OSError) as exc:
            quarantine = self.path.with_name(f"{self.path.name}.corrupt-{int(time.time())}")
            try:
                os.replace(self.path, quarantine)
            except OSError:
                pass
            log.warning("settings.json unreadable (%s); moved to %s and restored defaults", exc, quarantine)
            self.migration_notes = [f"settings file was unreadable and was moved to {quarantine.name}"]
            self._write(defaults)
            return defaults

        migrated, changes = migrate(raw, self.home)
        merged = _deep_merge(defaults, migrated)
        merged["GENERAL"]["app_ver"] = __version__
        self.problems = validate(merged)
        if self.problems:
            log.warning("settings problems: %s", "; ".join(self.problems))
        if changes or merged != raw:
            if changes:  # backup-before-migrate (ARCH-008)
                bak = self.path.with_name(f"{self.path.name}.v{raw.get('schema_version', 1)}.bak")
                try:
                    bak.write_text(json.dumps(raw, indent=4), encoding="utf-8")
                except OSError:
                    pass
                self.migration_notes = changes
                log.info("settings migrated: %s", "; ".join(changes))
            self._write(merged)
        return merged

    # -- writing ---------------------------------------------------------
    def _write(self, settings: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=4)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)  # atomic: readers never see a half-written file

    def save(self, settings: dict) -> None:
        problems = validate(settings)
        if problems:
            raise SettingsValidationError(problems)
        previous = self.current()
        changed_sections = sorted(k for k in set(previous) | set(settings)
                                  if previous.get(k) != settings.get(k))
        with self._lock:
            self._write(settings)
            self._cache = copy.deepcopy(settings)
            self._mtime = self._stat_mtime()
            self.problems = []
        log.info("Settings saved.")
        if self.event_store and changed_sections:
            self.event_store.emit("local.settings_changed", {"sections": changed_sections})
            if "LISTENER" in changed_sections:
                self.event_store.emit("listener.configuration_changed", {"sections": ["LISTENER"]})
            if set(changed_sections) & {"SECURITY", "PRIVACY"}:
                self.event_store.emit("local.policy_changed", {
                    "sections": sorted(set(changed_sections) & {"SECURITY", "PRIVACY"})})

    def reset(self) -> dict:
        d = default_settings(self.home)
        d["GENERAL"]["first_run"] = False
        self.save(d)
        return d

    def apply(self, changes: dict[str, Any]) -> dict:
        """Apply several dotted-path changes, validate the WHOLE result once, then save (UX-004)."""
        settings = self.current()
        for dotted, value in changes.items():
            parts = dotted.split(".")
            if parts[-1] in IMMUTABLE_KEYS:
                raise SettingsValidationError([f"{dotted} cannot be changed"])
            node = settings
            for part in parts[:-1]:
                if not isinstance(node, dict) or part not in node:
                    raise SettingsValidationError([f"unknown setting {dotted}"])
                node = node[part]
            if not isinstance(node, dict) or parts[-1] not in node:
                raise SettingsValidationError([f"unknown setting {dotted}"])
            node[parts[-1]] = coerce_like(node[parts[-1]], value)
        self.save(settings)
        return settings

    def set_path(self, dotted: str, value: Any) -> dict:
        """Set e.g. 'BACKUP.skip' or 'BACKUP.extensions.Images'; validates whole object."""
        parts = dotted.split(".")
        if parts[-1] in IMMUTABLE_KEYS:
            raise SettingsValidationError([f"{dotted} cannot be changed"])
        settings = self.current()
        node = settings
        for p in parts[:-1]:
            if not isinstance(node, dict) or p not in node:
                raise SettingsValidationError([f"unknown setting {dotted}"])
            node = node[p]
        if not isinstance(node, dict) or parts[-1] not in node:
            raise SettingsValidationError([f"unknown setting {dotted}"])
        node[parts[-1]] = coerce_like(node[parts[-1]], value)
        self.save(settings)
        return settings


def coerce_like(old: Any, new: Any) -> Any:
    """Convert text typed in a form to the type of the existing value."""
    if isinstance(old, bool):
        if isinstance(new, bool):
            return new
        text = str(new).strip().lower()
        if text in ("1", "true", "yes", "y", "on"):
            return True
        if text in ("0", "false", "no", "n", "off"):
            return False
        raise SettingsValidationError([f"'{new}' is not a valid yes/no value"])
    if isinstance(old, int):
        try:
            return int(str(new).strip())
        except ValueError:
            raise SettingsValidationError([f"'{new}' is not a whole number"]) from None
    if isinstance(old, list):
        if isinstance(new, list):
            return [str(i).strip() for i in new if str(i).strip()]
        return [ln.strip() for ln in str(new).splitlines() if ln.strip()]
    return str(new).strip()
