"""Software inventory (this PC) and LAN inventory (all agents).

FUNC-006/010/012 are fixed here and in telemetry.py.  Extra bug found during the
refactor: `check_software()` only returned a result when the program WAS
installed, so a missing program produced `None` and crashed `scan_software()`.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from ..context import AppContext
from ..logs import get_logger
from ..protocol import NoKeyError
from ..results import OpResult, Reporter
from ..settings import port_config
from . import telemetry
from .discovery import NetworkService
from .procs import run_capture

log = get_logger("Inventory")


def check_software(name: str, info: dict) -> dict:
    result = {"name": name, "installed": False, "path": None, "version": None}
    for cmd in info.get("command", []):
        found = shutil.which(cmd)
        if found:
            result.update(installed=True, path=str(found))      # always a str (FUNC-010)
            break
    if not result["installed"]:
        for raw in info.get("paths", []):
            p = Path(raw)
            if p.is_file():
                result.update(installed=True, path=str(p))
                break
    if result["installed"] and info.get("version_flag"):
        r = run_capture([result["path"], info["version_flag"]], timeout=10)
        text = (r.stdout or r.stderr).strip()
        result["version"] = text.splitlines()[0] if (r.ok and text) else "Unknown"
        if not r.ok:
            log.warning("Could not read version for %s: %s", name, r.error or r.stderr.strip())
    return result


def scan_software(settings: dict) -> list[dict]:
    return [check_software(n, i) for n, i in settings.get("SOFTWARE_CHECKS", {}).items()]


def compliance(results: list[dict]) -> dict:
    installed = sum(1 for s in results if s["installed"])
    missing = [s["name"] for s in results if not s["installed"]]
    total = len(results)
    return {"missing_count": len(missing), "total_checked": total, "installed": installed,
            "missing_software": missing, "comp_percentage": round(installed / total * 100, 2) if total else 0}


class InventoryService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    def software_report(self) -> OpResult:
        results = scan_software(self.ctx.settings.current())
        return OpResult.success("Software scan complete.", items=results, summary=compliance(results))

    def lan_report(self, reporter: Reporter) -> OpResult:
        net = NetworkService(self.ctx)
        if not self.ctx.identity.has_key():
            return OpResult.failure("No secret key configured. Generate or import one first (I/O > Keys).")
        scan = net.scan(reporter)
        if not scan.ok:
            return scan
        hosts = scan.data["hosts"]
        if not hosts:
            return OpResult.failure("No active devices were found on the LAN.")
        targets = [(h["ip"], h["port"]) for h in hosts if h["agent"]]
        store = self.ctx.telemetry
        scan_id = store.begin_scan(len(hosts))
        wait = float(self.ctx.settings.current()["LISTENER"]["listening_window"]) * 2
        reporter.log(f"Requesting telemetry from {len(targets)} agent(s) (waiting up to {wait:.0f}s)...")
        records = []
        if targets:
            try:
                replies = net.client().request_many(targets, "INFO", timeout=wait, retries=0)
            except NoKeyError:
                return OpResult.failure("No secret key configured.")
            for (ip, port), r in replies.items():
                tele = r.payload.get("telemetry")
                if r.ok and isinstance(tele, dict):
                    store.add(scan_id, ip, tele)
                    records.append(tele)
                    reporter.log(f"{ip}: telemetry received")
                else:
                    reporter.log(f"{ip}: {r.error or 'invalid reply'}", "warning")
        report = telemetry.build_lab_report(len(hosts), records)
        report["scanned_hosts"] = hosts
        return OpResult.success(f"{report['responded']} of {report['scanned']} device(s) responded.", report=report)

    def last_scan_report(self) -> OpResult:
        meta, records = self.ctx.telemetry.last_scan()
        if not meta:
            return OpResult.failure("No saved scan found. Run a LAN inventory first.")
        report = telemetry.build_lab_report(int(meta.get("targets", len(records))), records)
        report["from_saved_scan"] = meta.get("at")
        return OpResult.success("Report built from the last saved scan (may not reflect the current state).",
                                report=report)
