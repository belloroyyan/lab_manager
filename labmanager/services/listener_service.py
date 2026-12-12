"""Listener lifecycle: status, start, stop, first-time setup (UX-002, FUNC-001, UX-001).

The agent itself lives in agent.py.  This module is the "operations" side:
  * is a listener already running?  (pid file + process start time)
  * run it in the foreground (CLI / `listener` mode) or in a background thread (web UI)
  * firewall rule + scheduled task creation, with the CONFIGURED port
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path
from xml.sax.saxutils import escape

from .. import sysutil
from ..context import AppContext
from ..logs import get_logger
from ..results import OpResult
from ..settings import port_config
from . import processes
from .agent import Agent, bind_udp
from .procs import run_capture
from .telemetry import collect_agent_data
from .listener_tasks import TaskDispatcher

log = get_logger("ListenerService")
TASK_NAME = "LabManagerListener"


def firewall_rule_name(port: int) -> str:
    return f"LabManager Listener UDP {port}"   # includes the port: a stale rule is not "good enough"


def firewall_rule_exists(port: int) -> bool:
    if not sysutil.IS_WINDOWS:
        return False
    r = run_capture(["netsh", "advfirewall", "firewall", "show", "rule", f"name={firewall_rule_name(port)}"])
    return r.ok and firewall_rule_name(port).lower() in r.stdout.lower()


def ensure_firewall_rule(port: int) -> OpResult:
    if not sysutil.IS_WINDOWS:
        return OpResult.failure("Firewall rules are only managed on Windows.")
    if firewall_rule_exists(port):
        return OpResult.success(f"Firewall rule already exists for UDP port {port}.")
    if not sysutil.is_admin():
        return OpResult.failure("Administrator rights are needed to create the firewall rule.", needs_admin=True)
    r = run_capture(["netsh", "advfirewall", "firewall", "add", "rule", f"name={firewall_rule_name(port)}",
                     "dir=in", "action=allow", "protocol=UDP", f"localport={port}", "enable=yes",
                     "profile=any"])
    if r.ok:
        log.info("Firewall rule created for UDP %s", port)
        return OpResult.success(f"Firewall rule created for UDP port {port}.")
    return OpResult.failure(f"Could not create firewall rule: {(r.stderr or r.error).strip()}")


def task_exists(name: str = TASK_NAME) -> bool:
    return sysutil.IS_WINDOWS and run_capture(["schtasks", "/Query", "/TN", name]).ok


def build_task_xml(command: str, arguments: str, working_dir: str) -> str:
    """Pure function (testable).  The task must run an EXECUTABLE; the old code
    pointed it at a .py file, which Task Scheduler cannot run."""
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Lab Manager Listener - starts at logon, restarts on failure</Description></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled><Hidden>false</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit><Priority>7</Priority>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{escape(command)}</Command><Arguments>{escape(arguments)}</Arguments>
    <WorkingDirectory>{escape(working_dir)}</WorkingDirectory>
  </Exec></Actions>
</Task>
'''


def listener_command() -> tuple[str, str, str]:
    """(executable, arguments, working directory) that starts the listener."""
    if getattr(sys, "frozen", False):
        return sys.executable, "listener", str(Path(sys.executable).parent)
    root = Path(__file__).resolve().parent.parent.parent
    return sys.executable, f'"{root / "main.py"}" listener', str(root)


def create_startup_task() -> OpResult:
    if not sysutil.IS_WINDOWS:
        return OpResult.failure("Scheduled tasks are only supported on Windows.")
    cmd, args, cwd = listener_command()
    with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-16") as f:
        f.write(build_task_xml(cmd, args, cwd))
        xml_path = f.name
    try:
        r = run_capture(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F"])
    finally:
        Path(xml_path).unlink(missing_ok=True)
    if r.ok:
        return OpResult.success("Startup task created (starts at logon, restarts on failure).")
    return OpResult.failure(f"Could not create the task: {(r.stderr or r.error).strip()}")


class ListenerService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._sock = None

    # -- status ------------------------------------------------------------
    def status(self) -> dict:
        port = port_config(self.ctx.settings.current()).listener_port
        in_process = bool(self._thread and self._thread.is_alive())
        rec = processes.pidfile_process_alive(self.ctx.paths.pid_file)
        return {"running": in_process or bool(rec), "port": rec["port"] if rec else port,
                "pid": os.getpid() if in_process else (rec or {}).get("pid"),
                "in_this_process": in_process, "configured_port": port,
                "has_key": self.ctx.identity.has_key(),
                "firewall_rule": firewall_rule_exists(port), "startup_task": task_exists()}

    # -- building the agent ----------------------------------------------
    def _make_agent(self, stop: threading.Event) -> Agent:
        s = self.ctx.settings.current()
        ident = self.ctx.identity.load()
        privacy = bool(s["PRIVACY"]["collect_hardware_identifiers"])
        def telemetry_fn():
            record = collect_agent_data(ident.bench, privacy)
            self.ctx.events.track_health(record)
            return record
        tasks = TaskDispatcher(self.ctx, telemetry_fn,
                               event_fn=lambda name, details: self.ctx.events.emit(name, details))
        self.ctx.events.observe("local.capabilities", [x["task"] for x in tasks.capabilities()],
                                "local.capabilities_changed", {"capabilities": [x["task"] for x in tasks.capabilities()]})
        return Agent(self.ctx.identity, telemetry_fn, task_dispatcher=tasks,
                     max_skew=float(s["SECURITY"]["max_clock_skew_seconds"]), stop_event=stop,
                     event_store=self.ctx.events)

    def _claim(self, port: int) -> OpResult | None:
        """Single-instance guard: replaces 'kill whatever is on the port at startup'."""
        rec = processes.pidfile_process_alive(self.ctx.paths.pid_file)
        if rec and rec["pid"] != os.getpid():
            return OpResult.failure(f"A Lab Manager listener is already running (PID {rec['pid']}, "
                                    f"port {rec['port']}).", already_running=True)
        return None

    # -- run -----------------------------------------------------------------
    def run_foreground(self, stop: threading.Event | None = None) -> OpResult:
        port = port_config(self.ctx.settings.current()).listener_port
        busy = self._claim(port)
        if busy:
            return busy
        if not self.ctx.identity.has_key():
            return OpResult.failure("No secret key is configured. Generate or import one first.")
        stop = stop or threading.Event()
        try:
            sock = bind_udp(port)
        except OSError as exc:
            owners = processes.find_port_owners(port, self.ctx.paths.pid_file)
            return OpResult.failure(str(exc), owners=[o.to_dict() for o in owners])
        processes.write_pidfile(self.ctx.paths.pid_file, port)
        agent = self._make_agent(stop)
        self._sock = sock
        try:
            agent.serve(sock)
        finally:
            sock.close()
            processes.remove_pidfile(self.ctx.paths.pid_file)
        return OpResult.success("Listener stopped.")

    def start_background(self) -> OpResult:
        if self._thread and self._thread.is_alive():
            return OpResult.success("Listener is already running in this session.")
        port = port_config(self.ctx.settings.current()).listener_port
        busy = self._claim(port)
        if busy:
            return busy
        if not self.ctx.identity.has_key():
            return OpResult.failure("No secret key is configured. Generate or import one first.")
        try:
            sock = bind_udp(port)
        except OSError as exc:
            return OpResult.failure(str(exc))
        self._stop = threading.Event()
        processes.write_pidfile(self.ctx.paths.pid_file, port, mode="web")
        agent = self._make_agent(self._stop)

        def _run() -> None:
            try:
                agent.serve(sock)
            finally:
                sock.close()
                processes.remove_pidfile(self.ctx.paths.pid_file)

        self._thread = threading.Thread(target=_run, daemon=True, name="listener")
        self._thread.start()
        return OpResult.success(f"Listener started on UDP port {port}.")

    def stop(self) -> OpResult:
        if self._thread and self._thread.is_alive():
            self._stop.set()
            self._thread.join(timeout=3)
            return OpResult.success("Listener stopped.")
        return OpResult.failure("No listener is running in this session. "
                                "Use 'Free the port' to stop a separate listener process.")

    def stop_other(self, *, allow_foreign: bool = False, dry_run: bool = False) -> OpResult:
        port = port_config(self.ctx.settings.current()).listener_port
        return processes.stop_port_owners(port, self.ctx.paths.pid_file, allow_foreign=allow_foreign,
                                          dry_run=dry_run)

    # -- first-time setup (non-interactive core; the CLI wizard only asks questions) ---
    def setup(self, password: str, school: str, lab: str, bench: str = "", log_path: str | None = None,
              key_path: str | None = None, firewall: bool = True, startup_task: bool = False,
              create_admin_keys: bool = False) -> OpResult:
        notes: list[str] = []
        self.ctx.identity.create(password, school, lab, bench, log_path)
        if key_path:
            self.ctx.identity.import_key(key_path)
            notes.append("Secret key imported.")
        if create_admin_keys:
            self.ctx.identity.create_admin_keys(password)
            notes.append("Admin signing key created (distribute the key bundle to endpoints).")
        port = port_config(self.ctx.settings.current()).listener_port
        if firewall:
            r = ensure_firewall_rule(port)
            notes.append(r.message)
        if startup_task:
            notes.append(create_startup_task().message if not task_exists() else "Startup task already exists.")
        return OpResult.success("Identity created.", notes=notes)
