"""Console helpers: colours, prompts, progress.  The ONLY place that calls print()/input() for UX."""
from __future__ import annotations

import getpass
import os
import sys
import threading
import time

from ..results import CancelToken, OpResult, Reporter

try:  # colours on Windows consoles
    import colorama
    colorama.just_fix_windows_console()
except Exception:  # pragma: no cover
    pass

CYAN, GREEN, YELLOW, GRAY, RED, BOLD, RESET = ("\033[96m", "\033[92m", "\033[93m", "\033[90m",
                                               "\033[91m", "\033[1m", "\033[0m")


def clear() -> None:
    os.system("cls" if os.name == "nt" else "clear")


def pause() -> None:
    input(f"\n{GRAY}Press ENTER to continue...{RESET}")


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    return input(f"{GREEN}{prompt}{suffix}: {RESET}").strip() or default


def ask_secret(prompt: str) -> str:
    return getpass.getpass(f"{GREEN}{prompt}: {RESET}")


def confirm(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    ans = input(f"{YELLOW}{prompt} ({hint}): {RESET}").strip().lower()
    return default if not ans else ans in ("y", "yes")


def confirm_typed(summary: str, word: str = "DELETE") -> bool:
    """For irreversible actions: show the consequences, then require a typed word."""
    print(f"\n{YELLOW}{summary}{RESET}")
    return input(f"{RED}Type {word} to continue (anything else cancels): {RESET}").strip() == word


def ask_paths(prompt: str) -> list[str]:
    """One path per line; a blank line ends the list.  Spaces inside paths are fine."""
    print(f"{GREEN}{prompt}{RESET} {GRAY}(one per line, blank line to finish){RESET}")
    out = []
    while True:
        line = input("  > ").strip().strip('"')
        if not line:
            return out
        out.append(line)


def show(result: OpResult) -> None:
    colour = GREEN if result.ok else RED
    print(f"\n{colour}{result.message}{RESET}")
    for w in result.warnings:
        print(f"{YELLOW}  ! {w}{RESET}")


def header(title: str) -> None:
    print("=" * 70 + f"\n{title.center(70)}\n" + "=" * 70)


class ConsoleReporter(Reporter):
    def __init__(self) -> None:
        super().__init__(CancelToken())
        self._last = 0.0

    def log(self, message: str, level: str = "info") -> None:
        colour = {"warning": YELLOW, "error": RED}.get(level, "")
        sys.stdout.write("\r" + " " * 78 + "\r")
        print(f"{colour}{message}{RESET if colour else ''}")

    def progress(self, done: int, total: int, label: str = "") -> None:
        if time.monotonic() - self._last < 0.1 and done != total:
            return
        self._last = time.monotonic()
        pct = done / total if total else 1
        bar = "#" * int(30 * pct) + "-" * (30 - int(30 * pct))
        sys.stdout.write(f"\r[{bar}] {pct * 100:5.1f}% {label[:30]:<30}")
        sys.stdout.flush()
        if done >= total:
            print()


def run_job(fn, reporter: ConsoleReporter | None = None):
    """Run fn(reporter) in a worker thread so Ctrl+C can ask it to stop cleanly."""
    reporter = reporter or ConsoleReporter()
    box: dict = {}

    def target() -> None:
        try:
            box["result"] = fn(reporter)
        except Exception as exc:  # noqa: BLE001 - shown to the operator, logged by caller
            box["error"] = exc

    t = threading.Thread(target=target, daemon=True)
    t.start()
    try:
        while t.is_alive():
            t.join(0.2)
    except KeyboardInterrupt:
        print(f"\n{YELLOW}Cancelling after the current item... (Ctrl+C again to force){RESET}")
        reporter.cancel_token.cancel()
        t.join()
    if "error" in box:
        print(f"\n{RED}Unexpected error: {box['error']}{RESET}")
        raise box["error"]
    return box.get("result")
