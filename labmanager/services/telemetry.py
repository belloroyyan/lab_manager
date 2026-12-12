"""Telemetry: collecting it (agent side), validating it, judging it, storing it.

FUNC-005  newline-delimited JSON (one complete record per line) replaces the
          hand-edited "strip the braces" text file.
FUNC-006  health is decided by explicit comparisons in a pure function.
FUNC-012  `normalize()` gives every field a typed default, so partial data can
          never crash a report halfway through.
SEC-007   hardware identifiers can be withheld (PRIVACY setting) and old scans
          are purged after a retention period.
"""
from __future__ import annotations

import getpass
import json
import os
import platform
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psutil

from .netutil import local_ip
from .procs import run_capture
from .. import sysutil
from ..logs import get_logger

log = get_logger("Telemetry")

RAM_WARN, RAM_CRIT = 70, 85
DISK_WARN, DISK_CRIT = 75, 90


# --------------------------------------------------------------------------
# Collection (runs on the agent)
# --------------------------------------------------------------------------
_HW_CACHE: dict = {"at": 0.0, "data": {}}


def _windows_hardware() -> dict:
    """One PowerShell call (wmic was removed from current Windows 11 builds).
    Hardware does not change minute to minute, so the answer is cached for 10 minutes."""
    if _HW_CACHE["data"] and time.time() - _HW_CACHE["at"] < 600:
        return _HW_CACHE["data"]
    script = ("$o=[ordered]@{serial=(Get-CimInstance Win32_BIOS).SerialNumber;"
              "board=(Get-CimInstance Win32_BaseBoard).Product;"
              "gpu=((Get-CimInstance Win32_VideoController|Select-Object -First 1).Name);"
              "disk=((Get-PhysicalDisk|Select-Object -First 1).MediaType)};$o|ConvertTo-Json -Compress")
    r = run_capture(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=25)
    if r.ok:
        try:
            _HW_CACHE.update(at=time.time(), data=json.loads(r.stdout))
            return _HW_CACHE["data"]
        except json.JSONDecodeError:
            pass
    return {}


def collect_agent_data(bench: str = "", collect_hardware_identifiers: bool = True) -> dict:
    storage = []
    for part in psutil.disk_partitions(all=False):
        if sysutil.IS_WINDOWS and "cdrom" in part.opts:
            continue
        try:
            u = psutil.disk_usage(part.mountpoint)
        except (PermissionError, OSError):
            log.warning("No permission to read disk %s", part.mountpoint)
            continue
        storage.append({"device": part.mountpoint, "total_gb": round(u.total / 1024 ** 3, 2),
                        "free_gb": round(u.free / 1024 ** 3, 2), "used_percent": u.percent})
    vm = psutil.virtual_memory()
    host = socket.gethostname()
    try:
        user = getpass.getuser()
    except Exception:
        user = "Unknown"
    try:
        ip_addr = socket.gethostbyname(host)
    except OSError:
        ip_addr = "N/A"
    node = uuid.getnode()
    mac = ":".join(f"{(node >> shift) & 0xff:02x}" for shift in range(40, -8, -8))
    data: dict[str, Any] = {
        "agent_id": host, "hostname": host, "current_user": user, "bench": bench,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "model": platform.processor(), "cores_physical": psutil.cpu_count(logical=False),
        "cores_logical": psutil.cpu_count(logical=True),
        "current_usage_percent": psutil.cpu_percent(interval=0.5),
        "ram_total_gb": round(vm.total / 1024 ** 3, 2), "ram_available_gb": round(vm.available / 1024 ** 3, 2),
        "ram_used_percent": vm.percent, "storage": storage, "platform": platform.system(),
        "release": platform.release(), "version": platform.version(),
        "uptime_seconds": round(time.time() - psutil.boot_time(), 2),
        "ip_on_lan": local_ip() or "N/A", "ip_address": ip_addr, "mac_address": mac,
        "cpu_name": platform.processor() or "Unknown", "serial_number": "Unknown",
        "motherboard": "Unknown", "gpu": "Integrated/Unknown", "drive_type": "Unknown",
    }
    if sysutil.IS_WINDOWS:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                data["cpu_name"] = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        except OSError:
            pass
        hw = _windows_hardware()
        data["serial_number"] = (hw.get("serial") or "Unknown").strip()
        data["motherboard"] = (hw.get("board") or "Unknown").strip()
        data["gpu"] = (hw.get("gpu") or "Integrated/Unknown").strip()
        data["drive_type"] = str(hw.get("disk") or "Unknown").strip()
    if not collect_hardware_identifiers:
        for k in ("serial_number", "mac_address", "motherboard"):
            data[k] = "(withheld)"
    return data


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------
def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _text(v: Any, default: str = "N/A") -> str:
    return default if v is None or v == "" else str(v)


def normalize(raw: Any) -> dict:
    """Return a record where every field exists and has the right type."""
    if not isinstance(raw, dict):
        raise ValueError("telemetry must be an object")
    storage = []
    for d in raw.get("storage") or []:
        if isinstance(d, dict):
            storage.append({"device": _text(d.get("device")), "total_gb": _num(d.get("total_gb")),
                            "free_gb": _num(d.get("free_gb")), "used_percent": _num(d.get("used_percent"))})
    rec = {k: _text(raw.get(k)) for k in (
        "agent_id", "hostname", "current_user", "bench", "timestamp", "model", "cpu_name", "platform",
        "release", "version", "ip_on_lan", "ip_address", "mac_address", "serial_number", "motherboard",
        "gpu", "drive_type")}
    if rec["agent_id"] == "N/A":
        rec["agent_id"] = rec["hostname"]
    for k in ("current_usage_percent", "ram_total_gb", "ram_available_gb", "ram_used_percent", "uptime_seconds"):
        rec[k] = _num(raw.get(k))
    rec["cores_physical"] = int(_num(raw.get("cores_physical")))
    rec["cores_logical"] = int(_num(raw.get("cores_logical")))
    rec["storage"] = storage
    rec["uptime"] = str(timedelta(seconds=int(rec["uptime_seconds"])))
    return rec


# --------------------------------------------------------------------------
# Judgement (pure function; easy to unit-test)
# --------------------------------------------------------------------------
@dataclass
class Health:
    status: str          # HEALTHY | WARNING | CRITICAL
    critical: int
    warning: int
    notes: list[str]


def evaluate(rec: dict) -> Health:
    host = rec.get("hostname") or rec.get("agent_id") or "this PC"
    critical = warning = 0
    notes: list[str] = []
    ram = _num(rec.get("ram_used_percent"))
    if ram >= RAM_CRIT:
        critical += 1
        notes.append(f"Memory use is {ram:.0f}% on {host}: close programs or restart.")
    elif ram >= RAM_WARN:
        warning += 1
        notes.append(f"Memory use is {ram:.0f}% on {host}.")
    for d in rec.get("storage") or []:
        used = _num(d.get("used_percent"))
        if used >= DISK_CRIT:
            critical += 1
            notes.append(f"Drive {d.get('device', '?')} is {used:.0f}% full on {host}: free up space.")
        elif used >= DISK_WARN:
            warning += 1
            notes.append(f"Drive {d.get('device', '?')} is {used:.0f}% full on {host}.")
    # FUNC-006: compare explicitly.  `not issues.values()` was ALWAYS False because a
    # dict_values view is truthy whenever the dict has any keys.
    if critical == 0 and warning == 0:
        return Health("HEALTHY", 0, 0, ["All systems operational"])
    return Health("CRITICAL" if critical else "WARNING", critical, warning, notes)


def build_lab_report(target_count: int, raw_records: list[dict]) -> dict:
    devices, crit, warn = [], 0, 0
    for raw in raw_records:
        try:
            rec = normalize(raw)
        except ValueError:
            continue
        h = evaluate(rec)
        rec.update(status=h.status, note=h.notes, critical_count=h.critical, warning_count=h.warning)
        crit += h.critical
        warn += h.warning
        devices.append(rec)
    return {"devices": devices, "scanned": target_count, "responded": len(devices),
            "no_response": max(0, target_count - len(devices)), "critical": crit, "warnings": warn,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


# --------------------------------------------------------------------------
# Storage (NDJSON)
# --------------------------------------------------------------------------
class TelemetryStore:
    """Append-only newline-delimited JSON.  A crash can damage at most the last
    line; readers skip lines that do not parse."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _append(self, obj: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def begin_scan(self, targets: int) -> str:
        scan_id = uuid.uuid4().hex[:12]
        self._append({"_meta": "scan", "scan_id": scan_id, "targets": targets,
                      "at": datetime.now(timezone.utc).isoformat()})
        return scan_id

    def add(self, scan_id: str, source_ip: str, record: dict) -> None:
        self._append({"_meta": "record", "scan_id": scan_id, "source_ip": source_ip,
                      "received_at": datetime.now(timezone.utc).isoformat(), "data": record})

    def _read_lines(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        with open(self.path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        out.append(obj)
                except json.JSONDecodeError:
                    log.warning("Skipped a damaged telemetry line")
        return out

    def last_scan(self) -> tuple[dict | None, list[dict]]:
        """(scan meta, records) of the newest scan; one record per agent_id (duplicates collapsed)."""
        lines = self._read_lines()
        metas = [m for m in lines if m.get("_meta") == "scan"]
        if not metas:
            return None, []
        meta = metas[-1]
        latest: dict[str, dict] = {}
        for ln in lines:
            if ln.get("_meta") == "record" and ln.get("scan_id") == meta["scan_id"] \
                    and isinstance(ln.get("data"), dict):
                latest[str(ln["data"].get("agent_id", ln.get("source_ip")))] = ln["data"]
        return meta, list(latest.values())

    def summary(self) -> dict:
        lines = self._read_lines()
        scans = {str(x.get("scan_id")) for x in lines
                 if x.get("_meta") == "scan" and x.get("scan_id")}
        records = sum(1 for x in lines if x.get("_meta") == "record")
        return {"scans": len(scans), "records": records}

    def clear(self) -> dict:
        with self._lock:
            if self.path.exists():
                self.path.unlink()
        log.warning("Cleared saved telemetry store")
        return {"scans": 0, "records": 0}

    def purge(self, retention_days: int) -> int:
        """Drop scans older than `retention_days` (0 = keep everything)."""
        if retention_days <= 0 or not self.path.exists():
            return 0
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        keep, dropped_scans = [], set()
        lines = self._read_lines()
        for ln in lines:
            if ln.get("_meta") == "scan":
                try:
                    if datetime.fromisoformat(ln["at"]) < cutoff:
                        dropped_scans.add(ln["scan_id"])
                except (KeyError, ValueError):
                    pass
        for ln in lines:
            if ln.get("scan_id") not in dropped_scans:
                keep.append(ln)
        if dropped_scans:
            with self._lock:
                tmp = self.path.with_name(self.path.name + ".tmp")
                tmp.write_text("".join(json.dumps(k, separators=(",", ":")) + "\n" for k in keep),
                               encoding="utf-8")
                os.replace(tmp, self.path)
        return len(dropped_scans)
