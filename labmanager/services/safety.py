"""Shared path-safety helpers used by every destructive feature."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def normalize_path(text: str | Path) -> Path:
    """Strip quotes/spaces, expand ~ and %VARS%, make absolute.  Paths with spaces are fine."""
    raw = str(text).strip().strip('"').strip("'")
    return Path(os.path.expandvars(os.path.expanduser(raw))).resolve()


def parse_path_list(text: str) -> list[str]:
    """One path per line (or separated by ';').  NEVER split on spaces (FUNC-009)."""
    out: list[str] = []
    for chunk in text.replace(";", "\n").splitlines():
        chunk = chunk.strip().strip('"').strip("'")
        if chunk:
            out.append(chunk)
    return out


def _protected_set() -> set[Path]:
    paths: set[Path] = set()
    if sys.platform == "win32":
        for var in ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            v = os.environ.get(var)
            if v:
                paths.add(Path(v).resolve())
        paths.add(Path(os.environ.get("SystemDrive", "C:") + "\\").resolve())
    else:
        for p in ("/", "/usr", "/etc", "/var", "/bin", "/sbin", "/lib", "/boot", "/proc", "/sys", "/dev"):
            paths.add(Path(p))
    return paths


def is_protected_path(path: Path) -> bool:
    """True for drive roots, the OS folder, Program Files, ProgramData ..."""
    p = Path(path).resolve()
    if p == Path(p.anchor):
        return True
    return p in _protected_set()


def is_within(child: Path, parent: Path) -> bool:
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def unique_path(target: Path, taken: set[str] | None = None) -> Path:
    """Return `target`, or 'name (1).ext', 'name (2).ext' ... so nothing is overwritten."""
    taken = taken if taken is not None else set()
    candidate, n = target, 1
    while candidate.exists() or str(candidate).lower() in taken:
        candidate = target.with_name(f"{target.stem} ({n}){target.suffix}")
        n += 1
    taken.add(str(candidate).lower())
    return candidate


def format_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def tree_stats(path: Path, cancel=None) -> tuple[int, float, int]:
    """(total bytes, newest modification time, file count) of a folder.
    Unreadable parts are skipped individually instead of aborting the whole walk."""
    total, newest, count = 0, 0.0, 0
    for root, dirs, files in os.walk(path, followlinks=False):
        if cancel is not None and cancel.cancelled:
            break
        for name in files:
            try:
                st = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            total += st.st_size
            newest = max(newest, st.st_mtime)
            count += 1
    return total, newest, count
