"""Small shared types that let services talk to any front-end.

ARCH-007: a service must not print or prompt.  Instead it
  * returns an `OpResult` (what happened), and
  * reports progress through a `Reporter` (what is happening right now).
The console implements Reporter by printing; the web UI implements it by
storing lines in a job record that the browser polls.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any


@dataclass
class OpResult:
    ok: bool
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @classmethod
    def success(cls, message: str = "", **data) -> "OpResult":
        return cls(True, message, data)

    @classmethod
    def failure(cls, message: str, **data) -> "OpResult":
        return cls(False, message, data)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "message": self.message, "data": self.data,
                "warnings": self.warnings}


class CancelToken:
    """Cooperative cancellation: long loops check `.cancelled` between items."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


class Reporter:
    """Receives progress/log events.  The base class ignores everything."""

    def __init__(self, cancel: CancelToken | None = None) -> None:
        self.cancel_token = cancel or CancelToken()

    @property
    def cancelled(self) -> bool:
        return self.cancel_token.cancelled

    def log(self, message: str, level: str = "info") -> None:  # pragma: no cover - trivial
        pass

    def progress(self, done: int, total: int, label: str = "") -> None:  # pragma: no cover
        pass


class ListReporter(Reporter):
    """Collects events in memory (used by tests and by the web job runner)."""

    def __init__(self, cancel: CancelToken | None = None) -> None:
        super().__init__(cancel)
        self.lines: list[tuple[str, str]] = []
        self.done = 0
        self.total = 0
        self.label = ""
        self._lock = threading.Lock()

    def log(self, message: str, level: str = "info") -> None:
        with self._lock:
            self.lines.append((level, message))
            if len(self.lines) > 2000:  # keep memory bounded
                del self.lines[:500]

    def progress(self, done: int, total: int, label: str = "") -> None:
        self.done, self.total, self.label = done, total, label
