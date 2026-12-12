"""Environment status and system scans (FUNC-011, UX-001).

Environment status no longer demands Administrator rights; it only READS folders
and runs `pip freeze`.  Only sfc/DISM genuinely need elevation, and for those the
service reports `needs_admin` and lets the front-end offer the single, argument-
preserving relaunch helper (sysutil.relaunch_as_admin).
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from .. import sysutil
from ..context import AppContext
from ..logs import get_logger
from ..results import OpResult, Reporter
from .procs import run_capture, run_streaming
from .safety import normalize_path
from .venvs import VenvService, is_venv, parse_freeze, venv_python

log = get_logger("HealthWrapper")


class HealthService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    def environment_status(self, extra_dirs: list[str], reporter: Reporter) -> OpResult:
        s = self.ctx.settings.current()["HEALTH"]
        dirs = [normalize_path(d) for d in extra_dirs] + [normalize_path(d) for d in s["dirs_to_check"]]
        seen, scan_dirs = set(), []
        for d in dirs:                      # de-duplicate, keep order
            if str(d).lower() not in seen:
                seen.add(str(d).lower())
                scan_dirs.append(d)
        py = run_capture(["python", "--version"], timeout=10)
        git = run_capture(["git", "--version"], timeout=10)
        data = {"python_version": py.stdout.strip() or py.stderr.strip() or f"Python {sys.version.split()[0]} (this app)",
                "git_version": git.stdout.strip() or "Not installed", "is_admin": sysutil.is_admin(),
                "folders": [], "venvs": []}
        list_pkgs = bool(s["list_packages"])
        found: list[Path] = []
        for d in scan_dirs:                # one status per folder; a bad folder no longer aborts the scan
            if not d.exists():
                data["folders"].append({"path": str(d), "status": "missing"})
                reporter.log(f"{d}: folder does not exist", "warning")
                continue
            try:
                children = [c for c in d.iterdir() if c.is_dir()]
            except PermissionError:
                data["folders"].append({"path": str(d), "status": "permission denied"})
                reporter.log(f"{d}: permission denied", "warning")
                continue
            hits = [c for c in children if is_venv(c)]
            data["folders"].append({"path": str(d), "status": "ok", "venvs": len(hits)})
            found += hits
        for i, v in enumerate(found, 1):
            if reporter.cancelled:
                break
            reporter.log(f"Inspecting {v.name} ...")
            pk = VenvService(self.ctx).packages(v)
            entry = {"name": v.name, "path": str(v), "pip_version": pk.data.get("pip_version", "N/A"),
                     "package_count": len(pk.data.get("packages", [])) if pk.ok else 0,
                     "packages": [p["raw"] for p in pk.data.get("packages", [])] if (pk.ok and list_pkgs) else [],
                     "error": "" if pk.ok else pk.message}
            data["venvs"].append(entry)
            reporter.progress(i, len(found), v.name)
        data["venvs_found"] = len(found)
        data["timestamp"] = datetime.now(timezone.utc).isoformat()
        if s["save_reports"]:
            self.save_status(data)
        return OpResult.success(f"{len(found)} virtual environment(s) found.", status=data)

    def save_status(self, data: dict) -> None:
        f = self.ctx.paths.env_status_file
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(data, indent=4), encoding="utf-8")

    def last_status(self) -> dict | None:
        try:
            return json.loads(self.ctx.paths.env_status_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def system_scan(self, reporter: Reporter, restore_health: bool = False) -> OpResult:
        """sfc /scannow + DISM CheckHealth (+ RestoreHealth if requested)."""
        if not sysutil.IS_WINDOWS:
            return OpResult.failure("System scans (sfc/DISM) are only available on Windows.")
        if not sysutil.is_admin():
            return OpResult.failure("Administrator rights are required for system scans.", needs_admin=True)
        steps = [("System File Checker", ["sfc", "/scannow"]),
                 ("DISM CheckHealth", ["DISM", "/Online", "/Cleanup-Image", "/CheckHealth"])]
        if restore_health:
            steps.append(("DISM RestoreHealth", ["DISM", "/Online", "/Cleanup-Image", "/RestoreHealth"]))
        self.ctx.events.emit("system_scan.plan_created", {"steps": [name for name, _ in steps],
                                                           "restore_health": bool(restore_health)})
        self.ctx.events.emit("system_scan.executed", {"steps": [name for name, _ in steps],
                                                       "restore_health": bool(restore_health)})
        results = {}
        for i, (title, cmd) in enumerate(steps, 1):
            if reporter.cancelled:
                break
            reporter.log(f">>> {title}")
            r = run_streaming(cmd, reporter, timeout=7200)
            results[title] = "ok" if r.ok else (r.error or f"exit code {r.returncode}")
            reporter.progress(i, len(steps), title)
        log.info("SUCCESS: system scans finished: %s", results)
        self.ctx.events.emit("system_scan.completed", {"steps": results,
                                                        "cancelled": bool(reporter.cancelled)})
        return OpResult(all(v == "ok" for v in results.values()), "System scans finished.", {"steps": results})
