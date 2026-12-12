"""Finding and stopping processes safely (FS-002, FS-003).

Old `kill_port(port)` ignored its argument and always checked port 8088, then
killed whatever owned it.  Now:
  * the port argument is used;
  * every owner is described (pid, name, exe, user);
  * the process is only terminated if it is verifiably Lab Manager's listener
    (pid file + process start time), unless the caller explicitly allows foreign
    processes (the UI asks for a typed confirmation first).
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, asdict
from pathlib import Path

import psutil

from ..logs import get_logger
from ..results import OpResult

log = get_logger("Processes")


@dataclass
class ProcInfo:
    pid: int
    name: str
    exe: str
    cmdline: str
    user: str
    is_lab_manager: bool

    def to_dict(self) -> dict:
        return asdict(self)


# ---- pid file: a process proves its identity by pid + creation time ----------
def write_pidfile(path: Path, port: int, mode: str = "listener", extra: dict | None = None) -> None:
    """Record 'this process is running' (pid + start time).  `extra` carries mode-specific facts,
    e.g. the web UI's host and sign-in token.  The file is owner-readable only."""
    me = psutil.Process(os.getpid())
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {**(extra or {}), "pid": me.pid, "create_time": me.create_time(), "port": port,
              "mode": mode, "started_at": time.time()}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(record))


def read_pidfile(path: Path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def remove_pidfile(path: Path, only_if_mine: bool = False) -> None:
    """Delete a pid file.  With only_if_mine, leave it alone if another process has since written it."""
    try:
        if only_if_mine:
            rec = read_pidfile(path)
            if rec and rec.get("pid") != os.getpid():
                return
        Path(path).unlink()
    except FileNotFoundError:
        pass


def pidfile_process_alive(path: Path) -> dict | None:
    """Return the pid-file record if it points at a LIVE process that really is
    the one that wrote it (guards against pid reuse after a reboot)."""
    rec = read_pidfile(path)
    if not rec:
        return None
    try:
        p = psutil.Process(int(rec["pid"]))
        if abs(p.create_time() - float(rec["create_time"])) < 2.0 and p.is_running():
            return rec
    except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError, ValueError, TypeError):
        pass
    return None


def _describe(pid: int, pidfile: Path | None) -> ProcInfo:
    try:
        p = psutil.Process(pid)
        with p.oneshot():
            name = p.name()
            try:
                exe = p.exe()
            except (psutil.AccessDenied, psutil.ZombieProcess):
                exe = ""
            try:
                cmd = " ".join(p.cmdline())
            except (psutil.AccessDenied, psutil.ZombieProcess):
                cmd = ""
            try:
                user = p.username()
            except (psutil.AccessDenied, psutil.ZombieProcess):
                user = ""
        rec = pidfile_process_alive(pidfile) if pidfile else None
        ours = bool(rec and rec["pid"] == pid)
        return ProcInfo(pid, name, exe, cmd, user, ours)
    except psutil.NoSuchProcess:
        return ProcInfo(pid, "(exited)", "", "", "", False)


def find_port_owners(port: int, pidfile: Path | None = None) -> list[ProcInfo]:
    """Processes holding UDP/TCP `port` locally."""
    pids: set[int] = set()
    try:
        conns = psutil.net_connections(kind="inet")
    except (psutil.AccessDenied, PermissionError):
        log.warning("Not allowed to list network connections (run as administrator)")
        conns = []
    for c in conns:
        # `laddr` is an empty tuple for unbound sockets; the old code crashed on that.
        if c.laddr and c.laddr.port == port and c.pid:
            pids.add(c.pid)
    return [_describe(pid, pidfile) for pid in sorted(pids)]


def stop_port_owners(port: int, pidfile: Path | None = None, *, allow_foreign: bool = False,
                     dry_run: bool = False) -> OpResult:
    owners = find_port_owners(port, pidfile)
    if not owners:
        return OpResult.success(f"Port {port} is free.", owners=[], stopped=[])
    stopped, refused = [], []
    for o in owners:
        if o.pid == os.getpid():
            refused.append({**o.to_dict(), "reason": "this is the running Lab Manager process"})
            continue
        if not o.is_lab_manager and not allow_foreign:
            refused.append({**o.to_dict(), "reason": "not verified as the Lab Manager listener"})
            continue
        if dry_run:
            continue
        try:
            p = psutil.Process(o.pid)
            p.terminate()
            try:
                p.wait(3)
            except psutil.TimeoutExpired:
                p.kill()
            stopped.append(o.to_dict())
            log.warning("Stopped PID %s (%s) holding port %s", o.pid, o.name, port)
        except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
            refused.append({**o.to_dict(), "reason": f"could not stop: {exc.__class__.__name__}"})
    msg = (f"Stopped {len(stopped)} process(es) on port {port}." if stopped
           else f"Nothing was stopped on port {port}.")
    return OpResult(bool(stopped) or dry_run, msg, {"owners": [o.to_dict() for o in owners],
                                                    "stopped": stopped, "refused": refused})


def find_processes_by_name(name: str, exact: bool = True) -> list[dict]:
    out = []
    needle = name.lower()
    for p in psutil.process_iter(["pid", "name"]):
        try:
            pname = (p.info["name"] or "").lower()
            if (pname == needle) if exact else (needle in pname):
                out.append({"pid": p.info["pid"], "name": p.info["name"]})
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return out


def terminate_pids(pids: list[int]) -> OpResult:
    """Terminate specific PIDs the operator has already reviewed."""
    done, failed = [], []
    for pid in pids:
        if pid == os.getpid():
            failed.append(pid)
            continue
        try:
            psutil.Process(pid).terminate()
            done.append(pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            failed.append(pid)
    return OpResult(bool(done), f"Terminated {len(done)} process(es).", {"done": done, "failed": failed})
