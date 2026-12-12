"""Bounded typed tasks exposed by a listener agent.

Read-only inventory tasks may use the shared authenticated channel. Remote file
operations use the fixed registry below, require an administrator signature,
produce a local preview, and execute only a one-time expiring stored plan.
This is not a remote shell and does not accept executable commands.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from ..context import AppContext
from ..results import OpResult, Reporter
from .backup import BackupPlan, BackupService
from .cleanup import CleanupPlan, CleanupService, LargeFilePlan
from .file_sorter import FileSorter, SortPlan
from .git_tools import GitPlan, GitService
from .agent_settings import AgentSettingsService, SettingsPlan
from .inventory import InventoryService
from .safety import is_protected_path

TASK_SCHEMA_VERSION = 1
MAX_TASK_RUNTIME = 3600.0
MAX_OUTPUT_BYTES = 8_000
REMOTE_PLAN_TTL = 15 * 60
READ_TASK_RUNTIME = 30.0
REMOTE_PLAN_RUNTIME = 900.0
REMOTE_EXECUTE_RUNTIME = 3600.0


@dataclass(frozen=True)
class TaskSpec:
    name: str
    description: str
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    max_runtime: float = READ_TASK_RUNTIME
    max_output_bytes: int = MAX_OUTPUT_BYTES
    read_only: bool = True
    requires_admin: bool = False
    validate_params: Callable[[Any], bool] | None = None


@dataclass
class _StoredPlan:
    operation: str
    params: dict[str, Any]
    plan: Any
    fingerprint: str
    expires_at: float


class TaskDispatcher:
    """Dispatch only registered tasks with fixed implementations and schemas."""

    def __init__(self, ctx: AppContext, telemetry_fn: Callable[[], dict],
                 *, max_runtime: float = MAX_TASK_RUNTIME,
                 max_output_bytes: int = MAX_OUTPUT_BYTES,
                 event_fn: Callable[[str, dict], Any] | None = None):
        self.ctx = ctx
        self.telemetry_fn = telemetry_fn
        self.max_runtime = min(float(max_runtime), MAX_TASK_RUNTIME)
        self.max_output_bytes = min(int(max_output_bytes), MAX_OUTPUT_BYTES)
        self.event_fn = event_fn or (lambda event, details: None)
        self._active = threading.Lock()
        self._plans_lock = threading.RLock()
        self._plans: dict[str, _StoredPlan] = {}
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="listener-task")
        self._async_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="listener-job")
        self._jobs_lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._future = None
        self._active_name = "unknown"
        self._tasks = {
            "telemetry.collect": TaskSpec(
                "telemetry.collect", "Collect the endpoint telemetry record.",
                lambda params: {"telemetry": self.telemetry_fn()}),
            "inventory.software": TaskSpec(
                "inventory.software", "Report configured software checks.",
                lambda params: InventoryService(self.ctx).software_report().to_dict()),
            "remote.operation.plan": TaskSpec(
                "remote.operation.plan", "Preview an approved fixed file operation on this endpoint.",
                self._remote_plan, max_runtime=REMOTE_PLAN_RUNTIME, read_only=False,
                requires_admin=True, validate_params=self._valid_plan_params),
            "remote.operation.execute": TaskSpec(
                "remote.operation.execute", "Execute a fresh, reviewed, one-time endpoint plan.",
                self._remote_execute, max_runtime=REMOTE_EXECUTE_RUNTIME, read_only=False,
                requires_admin=True, validate_params=self._valid_execute_params),
            "remote.git.plan": TaskSpec(
                "remote.git.plan", "Preview a fixed HTTPS Git clone or fast-forward-only pull.",
                self._remote_plan, max_runtime=REMOTE_PLAN_RUNTIME, read_only=False,
                requires_admin=True, validate_params=self._valid_plan_params),
            "remote.git.execute": TaskSpec(
                "remote.git.execute", "Execute a reviewed, one-time Git clone or fast-forward-only pull.",
                self._remote_execute, max_runtime=REMOTE_EXECUTE_RUNTIME, read_only=False,
                requires_admin=True, validate_params=self._valid_execute_params),
            "remote.settings.plan": TaskSpec(
                "remote.settings.plan", "Preview an allowlisted agent settings change.",
                self._remote_plan, max_runtime=REMOTE_PLAN_RUNTIME, read_only=False,
                requires_admin=True, validate_params=self._valid_plan_params),
            "remote.settings.execute": TaskSpec(
                "remote.settings.execute", "Execute a reviewed, one-time agent settings change.",
                self._remote_execute, max_runtime=REMOTE_EXECUTE_RUNTIME, read_only=False,
                requires_admin=True, validate_params=self._valid_execute_params),
        }

    def _event(self, event: str, task: str, **details) -> None:
        try:
            self.event_fn(event, {"task": task, **details})
        except Exception:
            pass

    @staticmethod
    def requires_admin(payload: Any) -> bool:
        """True only for registered task types that can mutate endpoint data."""
        if not isinstance(payload, dict):
            return False
        name = payload.get("task")
        return isinstance(name, str) and name in {"remote.operation.plan", "remote.operation.execute",
                                                   "remote.git.plan", "remote.git.execute",
                                                   "remote.settings.plan", "remote.settings.execute"}

    def close(self) -> None:
        future = self._future
        if future is not None and future.cancel():
            self._event("task.cancelled", self._active_name, reason="agent_stopped")
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._async_executor.shutdown(wait=False, cancel_futures=True)

    def start(self, payload: Any) -> str:
        """Queue a registered remote task and return immediately to the UDP loop."""
        job_id = secrets.token_urlsafe(18)
        with self._jobs_lock:
            self._purge_jobs()
            if sum(job["state"] == "running" for job in self._jobs.values()) >= 4:
                return ""
            self._jobs[job_id] = {"state": "running", "result": None,
                                  "created": time.monotonic(),
                                  "task": str(payload.get("task", "unknown"))[:64]}

        def run() -> None:
            result = self.dispatch(payload)
            with self._jobs_lock:
                job = self._jobs.get(job_id)
                if job is not None:
                    job["state"], job["result"] = "done", result

        self._async_executor.submit(run)
        return job_id

    def _purge_jobs(self) -> None:
        now = time.monotonic()
        self._jobs = {key: job for key, job in self._jobs.items()
                      if job["state"] == "running" or now - job["created"] <= 3600}
        while len(self._jobs) > 64:
            oldest = next((key for key, job in self._jobs.items() if job["state"] != "running"), None)
            if oldest is None:
                break
            self._jobs.pop(oldest, None)

    def status(self, job_id: Any) -> dict[str, Any]:
        if not isinstance(job_id, str) or not 16 <= len(job_id) <= 64:
            return {"task_status": "missing"}
        with self._jobs_lock:
            self._purge_jobs()
            job = self._jobs.get(job_id)
            if not job:
                return {"task_status": "missing"}
            return {"task_status": job["state"], "task": job["task"],
                    **({"task_result": job["result"]} if job["state"] == "done" else {})}

    def capabilities(self) -> list[dict[str, Any]]:
        settings = self.ctx.settings.current()
        security = settings.get("SECURITY", {})
        agent_only = security.get("agent_only_mode", False)
        allowed = set(security.get("allowed_capabilities", []))
        visible = (s for s in self._tasks.values() if s.name in allowed) if agent_only else self._tasks.values()
        return [{"task": s.name, "description": s.description,
                 "schema_version": TASK_SCHEMA_VERSION, "read_only": s.read_only,
                 "requires_admin_signature": s.requires_admin,
                 "max_runtime": min(s.max_runtime, self.max_runtime),
                 "max_output_bytes": min(s.max_output_bytes, self.max_output_bytes)}
                for s in visible]

    def _capability_allowed(self, name: str) -> bool:
        security = self.ctx.settings.current().get("SECURITY", {})
        return (not security.get("agent_only_mode", False)
                or name in set(security.get("allowed_capabilities", [])))

    @staticmethod
    def _valid_params(params: Any) -> bool:
        return isinstance(params, dict) and not params

    @staticmethod
    def _valid_plan_params(params: Any) -> bool:
        if not isinstance(params, dict) or not isinstance(params.get("operation"), str):
            return False
        op = params["operation"]
        if op == "files.sort":
            return (set(params) == {"operation", "root", "kind", "mode", "include_directories"}
                    and isinstance(params["root"], str) and 0 < len(params["root"].strip()) <= 1024
                    and isinstance(params["kind"], str) and params["kind"] in {"rule", "series"}
                    and isinstance(params["mode"], str) and params["mode"] in {"move", "copy"}
                    and isinstance(params["include_directories"], bool)
                    and (params["kind"] == "rule" or not params["include_directories"]))
        if op == "backup.create":
            sources = params.get("sources")
            destination = params.get("destination")
            return (set(params) == {"operation", "sources", "destination", "encrypted"}
                    and isinstance(sources, list) and 1 <= len(sources) <= 10
                    and all(isinstance(p, str) and 0 < len(p.strip()) <= 1024 for p in sources)
                    and (destination is None or isinstance(destination, str) and len(destination) <= 1024)
                    and isinstance(params["encrypted"], bool))
        if op == "cleanup.temp":
            age = params.get("min_age_hours")
            return (set(params) == {"operation", "min_age_hours"}
                    and isinstance(age, (int, float)) and not isinstance(age, bool) and 0 <= age <= 8760)
        if op == "cleanup.large_files":
            size = params.get("min_size_mb")
            return (set(params) == {"operation", "source", "min_size_mb", "mode"}
                    and isinstance(params["source"], str) and 0 < len(params["source"].strip()) <= 1024
                    and isinstance(size, (int, float)) and not isinstance(size, bool) and 1 <= size <= 100_000
                    and isinstance(params["mode"], str) and params["mode"] in {"move", "copy"})
        if op == "git.clone":
            return (set(params) == {"operation", "url", "name"}
                    and isinstance(params["url"], str) and 1 <= len(params["url"].strip()) <= 1024
                    and isinstance(params["name"], str) and 1 <= len(params["name"].strip()) <= 64)
        if op == "git.pull":
            return (set(params) == {"operation", "name"}
                    and isinstance(params["name"], str) and 1 <= len(params["name"].strip()) <= 64)
        if op == "settings.update":
            changes = params.get("changes")
            return set(params) == {"operation", "changes"} and isinstance(changes, dict)
        return False

    @staticmethod
    def _valid_execute_params(params: Any) -> bool:
        if not isinstance(params, dict) or not set(params).issubset({"plan_id", "backup_password"}):
            return False
        if not isinstance(params.get("plan_id"), str) or not 16 <= len(params["plan_id"]) <= 64:
            return False
        password = params.get("backup_password")
        return password is None or isinstance(password, str) and 1 <= len(password) <= 256

    @staticmethod
    def _json_size(value: Any) -> int:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def _build_plan(self, params: dict[str, Any], *, audit: bool) -> tuple[Any | None, str]:
        op = params["operation"]
        if op in {"git.clone", "git.pull"}:
            try:
                return GitService(self.ctx).plan_remote(op, url=params.get("url"), name=params.get("name")), ""
            except (OSError, ValueError) as exc:
                return None, str(exc)
        if op == "settings.update":
            try:
                return AgentSettingsService(self.ctx).plan(params.get("changes")), ""
            except (OSError, ValueError) as exc:
                return None, str(exc)
        if op == "files.sort":
            service = FileSorter(self.ctx)
            result = (service.plan_rule_sort(params["root"], params["mode"], params["include_directories"])
                      if params["kind"] == "rule" else
                      service.plan_series_sort(params["root"], params["mode"]))
            return (result.data.get("plan"), "") if result.ok else (None, result.message)
        if op == "backup.create":
            plan = BackupService(self.ctx).plan(params["sources"], params["destination"],
                                                params["encrypted"], reporter=Reporter(), audit=audit)
            if is_protected_path(Path(plan.destination)):
                return None, "The backup destination is a protected system location. Choose another folder."
            if plan.errors or not plan.sources:
                return None, "; ".join(plan.errors) or "No valid backup sources were found."
            if plan.truncated:
                return None, "Remote backup plans larger than the supported preview limit are refused."
            if plan.total_files > 100_000 or plan.total_bytes > 20 * 1024 ** 3:
                return None, "Remote backup is limited to 100,000 files and 20 GiB per operation."
            return plan, ""
        if op == "cleanup.temp":
            plan = CleanupService(self.ctx).plan_temp_cleanup(params["min_age_hours"], audit=audit)
            if len(plan.items) > 50_000:
                return None, "Remote cleanup is limited to 50,000 items per operation."
            return plan, ""
        if op == "cleanup.large_files":
            result = CleanupService(self.ctx).plan_large_files(
                params["source"], params["min_size_mb"], params["mode"], audit=audit)
            if not result.ok:
                return None, result.message
            plan = result.data["plan"]
            if len(plan.items) > 50_000:
                return None, "Remote large-file cleanup is limited to 50,000 items per operation."
            return plan, ""
        return None, "Unsupported remote operation."

    def _fingerprint(self, plan: Any) -> str:
        def stamp(raw: str) -> tuple:
            try:
                st = Path(raw).lstat()
                return (raw, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
            except OSError:
                return (raw, None)

        def tree_stamp(raw: str) -> list[tuple]:
            out = [stamp(raw)]
            base = Path(raw)
            if base.is_dir() and not base.is_symlink():
                for root, dirs, names in os.walk(base, followlinks=False):
                    dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
                    out.extend(stamp(str(Path(root) / name)) for name in dirs + names)
            return out

        if isinstance(plan, SortPlan):
            data = {"type": "sort", "kind": plan.kind, "root": plan.root, "mode": plan.mode,
                    "destination": plan.destination, "moves": plan.moves, "skipped": plan.skipped,
                    "source_state": [tree_stamp(m["src"]) for m in plan.moves]}
        elif isinstance(plan, BackupPlan):
            source_state = []
            backup = BackupService(self.ctx)
            for source in plan.sources:
                for entry in backup._walk(Path(source.path), [Path(plan.destination)]):
                    if entry.status in {"file", "empty"}:
                        source_state.append(stamp(str(entry.path)))
            data = {"type": "backup", "sources": [asdict(x) for x in plan.sources],
                    "destination": plan.destination, "encrypted": plan.encrypted,
                    "files": plan.total_files, "bytes": plan.total_bytes, "errors": plan.errors,
                    "source_state": source_state}
        elif isinstance(plan, CleanupPlan):
            data = {"type": "temp", "targets": plan.targets,
                    "items": [(x.path, x.bytes, x.is_dir) for x in plan.items],
                    "excluded": plan.skipped_excluded, "unreadable": plan.unreadable,
                    "source_state": [tree_stamp(x.path) for x in plan.items]}
        elif isinstance(plan, LargeFilePlan):
            data = {"type": "large", "source": plan.source, "review_folder": plan.review_folder,
                    "mode": plan.mode, "min_size_mb": plan.min_size_mb, "items": plan.items,
                    "source_state": [stamp(x["src"]) for x in plan.items]}
        elif isinstance(plan, GitPlan):
            data = {"type": "git", "operation": plan.operation, "name": plan.name,
                    "url": plan.url, "target": plan.target, "remote": plan.remote,
                    "head": plan.head, "dirty": plan.dirty, "status": plan.status,
                    "target_state": stamp(plan.target)}
        elif isinstance(plan, SettingsPlan):
            data = {"type": "settings", "changes": plan.changes, "before": plan.before,
                    "after": plan.after, "changed_sections": plan.changed_sections}
        else:
            raise TypeError("Unsupported plan type")
        serialized = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    @staticmethod
    def _preview(plan: Any, max_items: int = 25) -> dict[str, Any]:
        if isinstance(plan, SortPlan):
            return plan.to_dict(max_items=max_items)
        if isinstance(plan, BackupPlan):
            return plan.to_dict()
        if isinstance(plan, CleanupPlan):
            return plan.to_dict(max_items=max_items)
        if isinstance(plan, LargeFilePlan):
            return plan.to_dict(max_items=max_items)
        if isinstance(plan, GitPlan):
            return plan.to_dict()
        if isinstance(plan, SettingsPlan):
            return plan.to_dict()
        return {}

    def _remote_plan(self, params: dict[str, Any]) -> dict[str, Any]:
        plan, error = self._build_plan(params, audit=True)
        if plan is None:
            return {"valid": False, "message": error}
        preview = self._preview(plan)
        size = lambda p: self._json_size({"valid": True, "operation": params["operation"], "preview": p})
        if size(preview) > 6_500:
            for limit in range(24, -1, -1):
                preview = self._preview(plan, limit)
                if size(preview) <= 6_500:
                    break
            else:
                return {"valid": False, "message": "The full endpoint preview exceeds the safe response limit. Narrow the operation and preview again."}
        token = secrets.token_urlsafe(24)
        stored = _StoredPlan(params["operation"], dict(params), plan, self._fingerprint(plan),
                             time.monotonic() + REMOTE_PLAN_TTL)
        with self._plans_lock:
            now = time.monotonic()
            self._plans = {k: v for k, v in self._plans.items() if v.expires_at > now}
            self._plans[token] = stored
            while len(self._plans) > 64:
                self._plans.pop(next(iter(self._plans)))
        return {"valid": True, "plan_id": token, "operation": stored.operation,
                "expires_in_seconds": REMOTE_PLAN_TTL, "preview": preview}

    def _remote_execute(self, params: dict[str, Any]) -> dict[str, Any]:
        token = params["plan_id"]
        with self._plans_lock:
            stored = self._plans.get(token)
            if stored and stored.expires_at > time.monotonic():
                backup_password = params.get("backup_password")
                if stored.operation == "backup.create" and stored.plan.encrypted and not backup_password:
                    return {"operation_ok": False, "message": "This preview requires an archive password."}
                if stored.operation == "backup.create" and not stored.plan.encrypted and backup_password is not None:
                    return {"operation_ok": False, "message": "This preview is not encrypted and does not accept an archive password."}
                if stored.operation != "backup.create" and backup_password is not None:
                    return {"operation_ok": False, "message": "An archive password is only accepted for backup."}
                self._plans.pop(token, None)  # consume before revalidation or any execution attempt
            else:
                stored = self._plans.pop(token, None)
        if not stored or stored.expires_at <= time.monotonic():
            return {"operation_ok": False, "message": "This endpoint plan is missing or expired. Preview again."}
        current, error = self._build_plan(stored.params, audit=False)
        if current is None or self._fingerprint(current) != stored.fingerprint:
            return {"operation_ok": False,
                    "message": "Endpoint files changed after preview. Review a new preview before executing."}
        backup_password = params.get("backup_password")
        if stored.operation.startswith("git."):
            result = GitService(self.ctx).execute_remote(stored.plan, Reporter())
        elif stored.operation == "settings.update":
            result = AgentSettingsService(self.ctx).execute(stored.plan)
        elif stored.operation == "backup.create":
            result = BackupService(self.ctx).run(stored.plan, backup_password, Reporter())
        elif stored.operation == "files.sort":
            result = FileSorter(self.ctx).execute(stored.plan, Reporter())
        elif stored.operation == "cleanup.temp":
            result = CleanupService(self.ctx).execute_cleanup(stored.plan, Reporter())
        elif stored.operation == "cleanup.large_files":
            result = CleanupService(self.ctx).execute_large_files(stored.plan, Reporter())
        else:
            return {"operation_ok": False, "message": "Unsupported endpoint operation."}
        data = dict(result.data)
        if stored.operation == "backup.create":
            if isinstance(data.get("errors"), list):
                data["errors"] = [str(x)[:240] for x in data["errors"][:3]]
        elif "failed" in data and isinstance(data["failed"], list):
            failed = data["failed"]
            data["failed_count"] = len(failed)
            data["failed"] = [{k: str(v)[:240] if isinstance(v, str) else v
                               for k, v in row.items()} for row in failed[:3] if isinstance(row, dict)]
        response = {"operation_ok": result.ok, "message": result.message[:500],
                    "result_data": data, "warnings": [str(x)[:240] for x in result.warnings[:5]]}
        if self._json_size(response) > 6_500:
            response["result_data"] = {k: v for k, v in data.items()
                                       if not isinstance(v, (list, dict)) and len(str(v)) < 1000}
        return response

    def dispatch(self, payload: Any) -> dict[str, Any]:
        task_name = str(payload.get("task", "unknown"))[:64] if isinstance(payload, dict) else "unknown"

        def reject(reason: str) -> dict[str, Any]:
            self._event("task.rejected", task_name, reason=reason)
            return {"ok": False, "error": reason}

        if not isinstance(payload, dict):
            return reject("invalid_task_payload")
        allowed = {"schema_version", "task", "params", "max_runtime", "max_output_bytes"}
        if set(payload) - allowed:
            return reject("unknown_task_fields")
        if payload.get("schema_version") != TASK_SCHEMA_VERSION:
            return reject("unsupported_task_schema")
        name = payload.get("task")
        spec = self._tasks.get(name) if isinstance(name, str) else None
        if spec is None:
            return reject("unknown_task")
        if not self._capability_allowed(name):
            return reject("capability_disabled_by_administrator")
        valid_params = spec.validate_params or self._valid_params
        if not valid_params(payload.get("params", {})):
            return reject("invalid_task_parameters")
        requested_runtime = payload.get("max_runtime", spec.max_runtime)
        requested_output = payload.get("max_output_bytes", spec.max_output_bytes)
        if (isinstance(requested_runtime, bool) or not isinstance(requested_runtime, (int, float))
                or not math.isfinite(requested_runtime) or requested_runtime <= 0):
            return reject("invalid_runtime_limit")
        if (isinstance(requested_output, bool) or not isinstance(requested_output, int)
                or requested_output <= 0):
            return reject("invalid_output_limit")
        runtime = min(float(requested_runtime), spec.max_runtime, self.max_runtime)
        output_limit = min(requested_output, spec.max_output_bytes, self.max_output_bytes)
        if not self._active.acquire(blocking=False):
            return reject("task_busy")
        self._event("task.accepted", name)
        future = self._executor.submit(spec.handler, payload.get("params", {}))
        self._future, self._active_name = future, name
        self._event("task.started", name)
        release_active = True
        try:
            try:
                result = future.result(timeout=runtime)
            except TimeoutError:
                if future.cancel():
                    self._event("task.cancelled", name, reason="timeout")
                else:
                    future.add_done_callback(lambda _: self._active.release())
                    release_active = False
                self._event("task.timed_out", name)
                return {"ok": False, "error": "task_timeout"}
            except Exception:
                self._event("task.failed", name, reason="handler_exception")
                return {"ok": False, "error": "task_failed"}
            if not isinstance(result, dict):
                self._event("task.failed", name, reason="invalid_result")
                return {"ok": False, "error": "invalid_task_result"}
            if result.get("ok") is False:
                self._event("task.failed", name, reason=str(result.get("error", "handler_reported_failure"))[:120])
                return {"ok": False, "error": "task_failed"}
            if self._json_size(result) > output_limit:
                self._event("task.failed", name, reason="output_limit")
                return {"ok": False, "error": "task_output_too_large"}
            self._event("task.completed", name)
            return {"ok": True, "task": name, "data": result}
        finally:
            self._future = None
            self._active_name = "unknown"
            if release_active:
                self._active.release()
