"""Switching between the console menu and the web interface.

Both are separate programs that share settings, keys and the device database
on disk, so "switching" means *launching the other one* (or re-using it if it
is already running) and handing over what it needs.

How it avoids three classic traps
  * Starting duplicates: each side leaves a small record file (pid + process
    start time).  If a live record exists we re-use that instance.
  * Losing the web sign-in: the web UI's one-time token is kept in its record
    file (owner-only permissions, deleted on exit), so the console can open a
    browser that is already signed in.
  * Hanging forever: after launching the web server we wait a bounded time for
    its record and report a clear failure instead.
"""
from __future__ import annotations

import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Callable

from .. import sysutil
from ..context import AppContext
from ..logs import get_logger
from ..paths import is_frozen
from ..results import OpResult
from . import processes

log = get_logger("Switcher")
DEFAULT_WEB_PORT = 5000


def find_free_port(start: int = DEFAULT_WEB_PORT, tries: int = 20, host: str = "127.0.0.1") -> int | None:
    for port in range(start, start + tries):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind((host, port))
            return port
        except OSError:
            continue
        finally:
            s.close()
    return None


def app_argv(ctx: AppContext, *args: str) -> list[str]:
    """Command line that starts Lab Manager again, from source or from the frozen exe."""
    if is_frozen():
        return [sys.executable, *args]
    return [sys.executable, str(ctx.paths.project_root / "main.py"), *args]


def web_url(rec: dict) -> str:
    return f"http://{rec['host']}:{rec['port']}/?token={rec['token']}"


def web_info(ctx: AppContext) -> dict | None:
    rec = processes.pidfile_process_alive(ctx.paths.web_file)
    return rec if rec and rec.get("token") and rec.get("host") else None


def console_info(ctx: AppContext) -> dict | None:
    return processes.pidfile_process_alive(ctx.paths.console_file)


def register_console(ctx: AppContext) -> None:
    processes.write_pidfile(ctx.paths.console_file, 0, mode="console")


def unregister_console(ctx: AppContext) -> None:
    processes.remove_pidfile(ctx.paths.console_file, only_if_mine=True)


# ---- launching (replaceable in tests) -----------------------------------------------------
def _spawn_web(argv: list[str], cwd: str, log_file: Path) -> None:
    if sysutil.IS_WINDOWS:   # own window: it shows the link and Ctrl+C stops the server
        subprocess.Popen(argv, cwd=cwd, creationflags=sysutil.CREATE_NEW_CONSOLE)
        return
    log_file.parent.mkdir(parents=True, exist_ok=True)
    out = open(log_file, "ab")
    subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)


def _spawn_console(argv: list[str], cwd: str) -> bool:
    if not sysutil.IS_WINDOWS:
        return False
    subprocess.Popen(argv, cwd=cwd, creationflags=sysutil.CREATE_NEW_CONSOLE)
    return True


# ---- console -> web -----------------------------------------------------------------------------
def open_web(ctx: AppContext, *, spawn: Callable = _spawn_web, opener: Callable = webbrowser.open,
             wait: float = 15.0, start_port: int = DEFAULT_WEB_PORT) -> OpResult:
    rec = web_info(ctx)
    started = False
    if not rec:
        port = find_free_port(start_port)
        if port is None:
            return OpResult.failure(f"No free port found between {start_port} and {start_port + 19}.")
        try:
            spawn(app_argv(ctx, "web", "--port", str(port)), str(ctx.paths.project_root),
                  ctx.paths.log_dir / "web.out")
        except OSError as exc:
            return OpResult.failure(f"Could not start the web interface: {exc}")
        started = True
        end = time.monotonic() + wait
        while time.monotonic() < end and not rec:
            time.sleep(0.15)
            rec = web_info(ctx)
        if not rec:
            return OpResult.failure("The web interface did not start in time. Run 'python main.py web' to see why.")
    url = web_url(rec)
    try:
        opened = bool(opener(url))
    except Exception:  # noqa: BLE001 - a missing browser must not look like a failure to start
        opened = False
    log.info("Web UI %s at port %s (browser %s)", "started" if started else "already running", rec["port"],
             "opened" if opened else "not opened")
    msg = ("Web interface started" if started else "Web interface was already running") + \
          (" and opened in your browser." if opened else ". Open the link below in your browser.")
    return OpResult.success(msg, url=url, port=rec["port"], started=started, browser_opened=opened)


# ---- web -> console -------------------------------------------------------------------------------
def open_console(ctx: AppContext, *, spawn: Callable = _spawn_console) -> OpResult:
    rec = console_info(ctx)
    if rec:
        return OpResult.failure(f"A console is already open on this PC (process {rec['pid']}). "
                                "Switch to its window instead of opening a second one.", already_open=True)
    try:
        ok = spawn(app_argv(ctx), str(ctx.paths.project_root))
    except OSError as exc:
        return OpResult.failure(f"Could not open the console: {exc}")
    if not ok:
        return OpResult.failure("Opening a console window is only supported on Windows. "
                                "Run 'python main.py' in a terminal instead.")
    log.info("Console opened from the web interface")
    return OpResult.success("A console window opened on this PC.")
