"""Logging: rotation, secret redaction, and the log-viewer helpers.

UX-005: logs rotate (no unbounded growth) and Fernet tokens / password=...
fragments are masked before they are written.

Importing this module has no side effects.  `setup_logging()` is called once
by the application bootstrap.
"""
from __future__ import annotations

import logging
import re
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT_NAME = "labmanager"
_FERNET = re.compile(r"gAAAA[A-Za-z0-9_\-=]{20,}")
_SECRET = re.compile(r"(?i)(password|secret_key|secret|token|private_key)\s*[=:]\s*\S+")


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            text = record.getMessage()
        except Exception:  # malformed format args
            return True
        clean = _SECRET.sub(lambda m: m.group(1) + "=<redacted>", _FERNET.sub("<token>", text))
        if clean != text:
            record.msg, record.args = clean, ()
        return True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"{ROOT_NAME}.{name}")


def setup_logging(log_file: Path, level: int = logging.INFO, console: bool = False) -> None:
    """Idempotent: calling twice does not duplicate handlers."""
    root = logging.getLogger(ROOT_NAME)
    root.setLevel(level)
    for h in list(root.handlers):
        if getattr(h, "_lab_managed", False):
            root.removeHandler(h)
            h.close()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    handlers: list[logging.Handler] = [RotatingFileHandler(log_file, maxBytes=1_000_000,
                                                           backupCount=5, encoding="utf-8")]
    if console:
        handlers.append(logging.StreamHandler())
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(RedactFilter())
        h._lab_managed = True  # type: ignore[attr-defined]
        root.addHandler(h)


# ---- log viewer helpers (previously LogHandler methods that printed) -------
def tail(log_file: Path, limit: int = 50) -> list[str]:
    if not log_file.exists():
        return []
    limit = max(1, min(int(limit), 5000))
    with open(log_file, "r", encoding="utf-8", errors="replace") as f:
        return [ln.rstrip("\n") for ln in f.readlines()[-limit:]]


def classify(line: str) -> str:
    if "CRITICAL" in line:
        return "critical"
    if "ERROR" in line:
        return "error"
    if "WARNING" in line:
        return "warning"
    if "SUCCESS" in line:
        return "success"
    return "info"


def summary(log_file: Path) -> dict:
    counts = {"critical": 0, "error": 0, "warning": 0, "success": 0, "info": 0}
    total = 0
    if log_file.exists():
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip() or line.startswith("---"):
                    continue
                total += 1
                counts[classify(line)] += 1
    return {"total": total, **counts}


def clear(log_file: Path, who: str = "operator") -> None:
    """Truncate the active log (rotated backups are left alone)."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    for h in logging.getLogger(ROOT_NAME).handlers:
        if isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == log_file:
            h.acquire()
            try:
                h.flush()
                h.stream.close()
                with open(log_file, "w", encoding="utf-8") as f:
                    f.write(f"--- Log cleared by {who} at {time.ctime()} ---\n")
                h.stream = h._open()
            finally:
                h.release()
            return
    log_file.write_text(f"--- Log cleared by {who} at {time.ctime()} ---\n", encoding="utf-8")
