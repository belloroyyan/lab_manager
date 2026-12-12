"""Short command-line launcher for Lab Manager.

Installed builds place lb.exe beside LabManager.exe. The wrapper keeps the
main executable name stable for shortcuts, scheduled tasks, and upgrades while
providing concise operator commands such as `lb start web`.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

HELP = """Lab Manager command launcher

Usage:
  lb start web [options]
  lb start console
  lb start listener [options]
  lb setup listener
  lb status
  lb stop listener
  lb version
  lb help

The full executable remains available as LabManager.exe.
"""


def _target_command(argv: list[str]) -> list[str] | None:
    if not argv or argv[0] in {"help", "--help", "-h"}:
        return None
    command, rest = argv[0].lower(), argv[1:]
    if command == "start":
        if not rest or rest[0].lower() not in {"web", "console", "listener"}:
            return []
        return ["start", rest[0].lower(), *rest[1:]]
    if command == "setup":
        if not rest or rest[0].lower() != "listener":
            return []
        return ["start", "listener", "--setup", *rest[1:]]
    if command == "status":
        if rest:
            return []
        return ["start", "listener", "--status"]
    if command == "stop":
        if not rest or rest[0].lower() != "listener":
            return []
        return ["start", "listener", "--stop", *rest[1:]]
    if command == "version":
        if rest:
            return []
        return ["--version"]
    return []


def _executable() -> tuple[list[str], Path]:
    if getattr(sys, "frozen", False):
        directory = Path(sys.executable).resolve().parent
        return [str(directory / "LabManager.exe")], directory
    directory = Path(__file__).resolve().parent
    return [sys.executable, str(directory / "main.py")], directory


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = _target_command(args)
    if command is None:
        print(HELP.rstrip())
        return 0
    if not command:
        print(HELP.rstrip(), file=sys.stderr)
        return 2
    executable, cwd = _executable()
    try:
        return subprocess.call([*executable, *command], cwd=str(cwd))
    except OSError as exc:
        print(f"Could not start Lab Manager: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
