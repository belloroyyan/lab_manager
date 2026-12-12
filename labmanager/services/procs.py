"""Safe subprocess helpers (SEC-008).

Rules used everywhere in this project:
  * commands are lists of arguments and `shell=False`, so user text can never
    be re-interpreted as shell syntax (no command injection);
  * a timeout is always set for "quick" commands;
  * failures come back as data (`CommandResult`), not as scattered try/except.
"""
from __future__ import annotations

import subprocess
import sys
import threading
from dataclasses import dataclass

from ..results import Reporter

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


@dataclass
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.error


def run_capture(cmd: list[str], timeout: float = 30, cwd=None, env=None) -> CommandResult:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
                           env=env, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
        return CommandResult(p.returncode, p.stdout or "", p.stderr or "")
    except FileNotFoundError:
        return CommandResult(-1, error=f"command not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        return CommandResult(-1, error=f"timed out after {timeout}s: {cmd[0]}")
    except OSError as exc:
        return CommandResult(-1, error=f"could not run {cmd[0]}: {exc}")


def run_streaming(cmd: list[str], reporter: Reporter, timeout: float | None = None, cwd=None,
                  prefix: str = "", env=None) -> CommandResult:
    """Run a long command, sending each output line to `reporter` as it appears.

    stderr is merged into stdout: reading two pipes one after the other can
    deadlock when the second fills up, which the old execute_task could do.
    """
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", cwd=cwd, env=env,
                                creationflags=_NO_WINDOW)
    except FileNotFoundError:
        return CommandResult(-1, error=f"command not found: {cmd[0]}")
    except OSError as exc:
        return CommandResult(-1, error=f"could not start {cmd[0]}: {exc}")
    timer = threading.Timer(timeout, proc.kill) if timeout else None
    if timer:
        timer.start()
    lines: list[str] = []
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                lines.append(line)
                reporter.log(prefix + line)
            if reporter.cancelled:
                proc.terminate()
                return CommandResult(-1, "\n".join(lines), error="cancelled")
        rc = proc.wait()
    finally:
        if timer:
            timer.cancel()
        if proc.poll() is None:
            proc.kill()
    return CommandResult(rc, "\n".join(lines))
