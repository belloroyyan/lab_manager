"""Background jobs for the web UI (ARCH-006: progress, cancellation, bounded history).

A long operation (backup, LAN scan, pip upgrade...) must not freeze the browser
request.  The route starts a Job in a worker thread and returns its id at once;
the page polls `/api/jobs` to draw progress.  The service receives a
`WebReporter` and reports through it exactly as it would to the console.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from ..logs import get_logger
from ..results import CancelToken, OpResult, Reporter

log = get_logger("Jobs")


class Job:
    def __init__(self, title: str):
        self.id = uuid.uuid4().hex[:10]
        self.title = title
        self.state = "queued"       # queued | running | done | failed | cancelled
        self.done = self.total = 0
        self.label = ""
        self.lines: list[dict] = []
        self.result: dict | None = None
        self.started = time.time()
        self.finished: float | None = None
        self.cancel = CancelToken()
        self._lock = threading.Lock()

    def add(self, msg: str, level: str = "info") -> None:
        with self._lock:
            self.lines.append({"t": time.strftime("%H:%M:%S"), "level": level, "msg": str(msg)[:600]})
            if len(self.lines) > 400:
                del self.lines[:100]

    def to_dict(self, since: int = 0) -> dict:
        with self._lock:
            return {"id": self.id, "title": self.title, "state": self.state, "done": self.done, "total": self.total,
                    "label": self.label, "lines": self.lines[since:], "line_count": len(self.lines),
                    "result": self.result, "started": self.started, "finished": self.finished}


class WebReporter(Reporter):
    def __init__(self, job: Job):
        super().__init__(job.cancel)
        self.job = job

    def log(self, message: str, level: str = "info") -> None:
        self.job.add(message, level)

    def progress(self, done: int, total: int, label: str = "") -> None:
        self.job.done, self.job.total, self.job.label = done, total, label


class JobManager:
    def __init__(self, workers: int = 4, keep: int = 40):
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="job")
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._keep = keep
        self._lock = threading.Lock()

    def submit(self, title: str, fn: Callable[[Reporter], Any]) -> Job:
        job = Job(title)
        with self._lock:
            self._jobs[job.id] = job
            while len(self._jobs) > self._keep:      # drop the oldest FINISHED job
                victim = next((k for k, j in self._jobs.items() if j.state in ("done", "failed", "cancelled")), None)
                if victim is None:
                    break
                del self._jobs[victim]
        self._pool.submit(self._run, job, fn)
        return job

    def _run(self, job: Job, fn: Callable[[Reporter], Any]) -> None:
        job.state = "running"
        rep = WebReporter(job)
        try:
            out = fn(rep)
            res = out.to_dict() if isinstance(out, OpResult) else (out if isinstance(out, dict) else {"ok": True})
            job.result = res
            job.state = "cancelled" if job.cancel.cancelled else ("done" if res.get("ok", True) else "failed")
        except Exception:  # noqa: BLE001 - never leak a traceback to the browser
            log.exception("Job %s (%s) crashed", job.id, job.title)
            job.result = {"ok": False, "message": "Unexpected error. The details are in the log.", "data": {}, "warnings": []}
            job.state = "failed"
        finally:
            job.finished = time.time()
            if job.result and job.result.get("message"):      # the outcome is the tape's last line
                job.add(job.result["message"], "error" if job.state == "failed" else "info")

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def all(self) -> list[Job]:
        return list(self._jobs.values())

    def active(self) -> int:
        return sum(1 for j in self._jobs.values() if j.state in ("queued", "running"))


class PlanStore:
    """Holds a previewed plan for a few minutes.  The browser only ever sends back an id, so the
    action that runs is exactly the one that was shown, not something re-typed or tampered with."""

    def __init__(self, ttl: float = 1200):
        self.ttl = ttl
        self._items: dict[str, tuple[str, Any, float]] = {}
        self._lock = threading.Lock()

    def put(self, kind: str, obj: Any) -> str:
        pid = uuid.uuid4().hex[:12]
        with self._lock:
            now = time.time()
            self._items = {k: v for k, v in self._items.items() if v[2] > now}
            self._items[pid] = (kind, obj, now + self.ttl)
        return pid

    def peek(self, pid: str, kind: str) -> Any | None:
        item = self._items.get(pid)
        return item[1] if item and item[0] == kind and item[2] > time.time() else None

    def take(self, pid: str, kind: str) -> Any | None:
        """Fetch AND remove: a plan can be executed once."""
        with self._lock:
            item = self._items.get(pid)
            if not item or item[0] != kind or item[2] <= time.time():
                return None
            del self._items[pid]
            return item[1]
