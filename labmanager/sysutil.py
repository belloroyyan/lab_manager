"""Thin adapters around the operating system (Windows APIs, subprocess, ACLs).

Everything platform-specific is isolated here so the rest of the code can be
tested on any machine.  Functions return values; they never print.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .logs import get_logger

log = get_logger("SysUtil")
IS_WINDOWS = sys.platform == "win32"

FILE_ATTRIBUTE_NORMAL = 0x80
FILE_ATTRIBUTE_HIDDEN = 0x02
FILE_ATTRIBUTE_SYSTEM = 0x04
CREATE_NEW_CONSOLE = 0x00000010


def is_admin() -> bool:
    if not IS_WINDOWS:
        return hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def hide_file(path: Path | str) -> bool:
    """Mark a file hidden+system.  This is obscurity, NOT protection (SEC-003)."""
    if not IS_WINDOWS or not Path(path).exists():
        return False
    try:
        import ctypes
        return ctypes.windll.kernel32.SetFileAttributesW(
            str(path), FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM) != 0
    except Exception:
        return False


def unhide_file(path: Path | str) -> bool:
    if not IS_WINDOWS or not Path(path).exists():
        return False
    try:
        import ctypes
        return ctypes.windll.kernel32.SetFileAttributesW(str(path), FILE_ATTRIBUTE_NORMAL) != 0
    except Exception:
        return False


def restrict_to_admins(path: Path) -> bool:
    """Best effort: only Administrators/SYSTEM (Windows) or the owner (POSIX) may read."""
    try:
        if IS_WINDOWS:
            grant = ["/grant:r", "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F"]  # Administrators, SYSTEM
            r = subprocess.run(["icacls", str(path), "/inheritance:r", *grant],
                               capture_output=True, text=True, timeout=20)
            return r.returncode == 0
        os.chmod(path, 0o700 if Path(path).is_dir() else 0o600)
        return True
    except Exception as exc:
        log.warning("Could not restrict permissions on %s: %s", path, exc)
        return False


def relaunch_as_admin(argv: list[str] | None = None) -> bool:
    """Single elevation helper that PRESERVES all command-line arguments (UX-001).

    Returns True if the elevated process was started.  The caller should then
    exit.  A `--elevated` marker prevents an endless relaunch loop.
    """
    if not IS_WINDOWS:
        return False
    import ctypes
    args = list(sys.argv[1:] if argv is None else argv)
    if "--elevated" in args:
        return False  # we were already relaunched once and are still not admin
    args.append("--elevated")
    frozen = bool(getattr(sys, "frozen", False))
    exe = sys.executable
    params = subprocess.list2cmdline(args if frozen else [sys.argv[0], *args])
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
    return rc > 32


def launch_external_terminal(command: list[str] | None = None, cwd: str | Path | None = None) -> bool:
    """Open a separate console window on THIS machine (used by the web UI)."""
    try:
        if IS_WINDOWS:
            cmd = command or ["cmd.exe", "/K", "prompt", "LAB-SHELL:", "$P$G"]
            subprocess.Popen(cmd, cwd=str(cwd) if cwd else None, creationflags=CREATE_NEW_CONSOLE)
            return True
        return False
    except OSError as exc:
        log.error("Could not open terminal: %s", exc)
        return False


def hide_console_window() -> None:
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:
        pass
