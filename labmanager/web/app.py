"""Flask front-end.  Routes only translate HTTP <-> service calls; no business logic here.

Security of the web UI itself (it can delete files and stop programs, so it is locked down):
  * binds to 127.0.0.1 only, unless you pass --allow-remote on purpose;
  * a random token printed at start-up logs the browser in (cookie is HttpOnly, SameSite=Strict);
  * every POST needs a CSRF header;
  * the Host header must be a local name (defeats DNS-rebinding attacks);
  * destructive routes re-check the typed confirmation on the SERVER, not only in JavaScript;
  * failures never return Python tracebacks.
"""
from __future__ import annotations

import re
import secrets
import os
import webbrowser
from functools import wraps
from pathlib import Path

from flask import Flask, Response, abort, jsonify, redirect, render_template, request, send_from_directory, session

from .. import __version__, logs, sysutil
from ..context import AppContext
from ..help_text import HELP
from ..identity import IdentityError
from ..logs import get_logger
from ..protocol import NoKeyError
from ..plem import core as plem_core
from ..results import OpResult
from ..services import processes
from ..services.backup import BackupService
from ..services.cleanup import CleanupService
from ..services.discovery import LISTENER_TASKS, NetworkService
from ..services.drives import get_drives
from ..services.file_sorter import FileSorter
from ..services.git_tools import GitService, find_git_bash
from ..services.health import HealthService
from ..services.inventory import InventoryService
from ..services.listener_service import ListenerService
from ..services.remote import send_remote_command
from ..services.reports import create_lab_report
from ..services import switcher
from ..services.safety import parse_path_list
from ..services.updater import check_for_update, download_and_schedule
from ..services.venvs import VenvService
from ..settings import SettingsValidationError, IMMUTABLE_KEYS, BOUNDS
from .jobs import JobManager, PlanStore

log = get_logger("Web")
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
PAGES = [  # (endpoint, label, group)
    ("dashboard", "Overview", "Operate"), ("storage", "Sort files", "Operate"), ("backup", "Backups", "Operate"),
    ("cleanup", "Cleanup", "Operate"), ("tasks", "Agent tasks", "Operate"),
    ("plem", "Provision PCs", "Operate"),
    ("venv", "Python environments", "Operate"), ("git", "Git", "Operate"),
    ("network", "Network & listener", "Lab PCs"), ("inventory", "Inventory & reports", "Lab PCs"),
    ("system", "System checks", "Lab PCs"), ("keys", "Keys & identity", "Configure"),
    ("settings", "Settings", "Configure"), ("logs", "Logs", "Configure"), ("help", "Help & updates", "Configure"),
]


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        self.message, self.status = message, status


def require_confirm(data: dict, word: str) -> None:
    if str(data.get("confirm", "")).strip() != word:
        raise ApiError(f"Confirmation word '{word}' was not typed.", 400)


def create_app(ctx: AppContext, token: str | None = None, allow_remote: bool = False) -> Flask:
    app = Flask(__name__, static_folder=str(Path(__file__).parent / "static"),
                template_folder=str(Path(__file__).parent / "templates"))
    app.secret_key = secrets.token_bytes(32)
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict", MAX_CONTENT_LENGTH=1_000_000)
    jobs, plans, listener = JobManager(), PlanStore(), ListenerService(ctx)
    plem_plans = PlanStore(ttl=15 * 60)
    reports_cache = PlanStore(ttl=3600)       # LAN reports kept so a PDF can be made from them
    app.extensions["labmanager"] = {"ctx": ctx, "jobs": jobs, "listener": listener, "token": token}

    # ------------------------------------------------------------------ guards
    @app.before_request
    def guard():
        host = (request.host or "").rsplit(":", 1)[0] if not request.host.startswith("[") else request.host.split("]")[0] + "]"
        if not allow_remote and host not in LOCAL_HOSTS:
            abort(400, "Unexpected Host header")
        if request.endpoint == "static":
            return None
        if token and request.args.get("token") == token and request.method == "GET":
            session["ok"] = True
            session["csrf"] = secrets.token_hex(16)
            return redirect(request.path)
        if not session.get("ok") and token is not None:
            if request.path.startswith("/api/"):
                return jsonify(ok=False, message="Not signed in. Open the link printed in the console."), 401
            return Response("Open the link printed in the Lab Manager console window to sign in.", 401)
        if token is None:
            session.setdefault("ok", True)
        session.setdefault("csrf", secrets.token_hex(16))
        # Locked agents have no web administration surface. This is deliberately
        # enforced here, before route handlers and regardless of JavaScript/UI
        # visibility. The local CLI remains the recovery path for an administrator.
        if ctx.settings.current().get("SECURITY", {}).get("lockdown_mode", False):
            if request.path.startswith("/api/"):
                return jsonify(ok=False, message="Web administration is disabled while this agent is locked.") , 403
            return Response("Web administration is disabled while this agent is locked. Use the local administrator CLI to unlock it.", 403)
        if request.method == "POST":
            sent = request.headers.get("X-CSRF-Token", "")
            if not secrets.compare_digest(sent, session["csrf"]):
                return jsonify(ok=False, message="Security check failed. Reload the page and try again."), 403
        return None

    @app.after_request
    def headers(resp):
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                   "script-src 'self'; frame-ancestors 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(ApiError)
    def api_error(e):
        return jsonify(ok=False, message=e.message), e.status

    @app.errorhandler(Exception)
    def unexpected(e):
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return (jsonify(ok=False, message=e.description), e.code) if request.path.startswith("/api/") else e
        log.exception("Unhandled error in %s", request.path)
        return jsonify(ok=False, message="Unexpected error. The details are in the log."), 500

    def api(fn):
        """Turn OpResult/dict returns into JSON; read the JSON body into `data`."""
        @wraps(fn)
        def wrapper(*a, **kw):
            data = request.get_json(silent=True) or {} if request.method == "POST" else {}
            out = fn(data, *a, **kw)
            if isinstance(out, OpResult):
                return jsonify(out.to_dict())
            return jsonify(out) if isinstance(out, (dict, list)) else out
        return wrapper

    def start(title: str, fn):
        return {"ok": True, "job": jobs.submit(title, fn).id}

    # ------------------------------------------------------------------ pages
    @app.context_processor
    def inject():
        ep = request.endpoint or ""
        return {"pages": PAGES, "version": __version__, "csrf": session.get("csrf", ""), "current": ep,
                "group": next((g for e, _, g in PAGES if e == ep), "")}

    def page(name, endpoint, title, **extra):
        @app.route("/" if name == "dashboard" else f"/{name}", endpoint=endpoint)
        def view():
            if endpoint == "plem":
                extra.setdefault("plem_root", str(ctx.paths.workspace))
            return render_template(f"{name}.html", title=title, page=name, **extra)

    for ep, label, _ in PAGES:
        page(ep, ep, label)

    # ------------------------------------------------------------------ status & jobs
    @app.get("/api/status")
    @api
    def status(_):
        st = listener.status()
        meta, _ = ctx.telemetry.last_scan()
        return {"ok": True, "version": __version__, "is_admin": sysutil.is_admin(), "windows": sysutil.IS_WINDOWS,
                "listener": st, "devices": ctx.devices.count(), "identity": ctx.identity.status(),
                "last_scan": meta, "settings_problems": ctx.settings.problems,
                "migration_notes": ctx.settings.migration_notes, "lab": ctx.settings.current()["GENERAL"]["lab_name"],
                "active_jobs": jobs.active(), "allow_remote": allow_remote,
                "console_open": bool(switcher.console_info(ctx))}

    @app.get("/api/jobs")
    @api
    def list_jobs(_):
        return {"ok": True, "jobs": [j.to_dict() for j in jobs.all()], "active": jobs.active()}

    @app.post("/api/jobs/<job_id>/cancel")
    @api
    def cancel_job(_, job_id):
        j = jobs.get(job_id)
        if not j:
            raise ApiError("Unknown job.", 404)
        j.cancel.cancel()
        j.add("Cancel requested: stopping after the current item...", "warning")
        return {"ok": True}

    # ------------------------------------------------------------------ storage
    @app.get("/api/drives")
    @api
    def drives(_):
        return {"ok": True, "drives": get_drives()}

    @app.post("/api/storage/plan")
    @api
    def storage_plan(d):
        sorter = FileSorter(ctx)
        mode = d.get("mode", "move")
        res = (sorter.plan_series_sort(d.get("path", ""), mode) if d.get("kind") == "series"
               else sorter.plan_rule_sort(d.get("path", ""), mode, bool(d.get("include_directories"))))
        if not res.ok:
            return res
        plan = res.data["plan"]
        return OpResult.success(res.message, plan_id=plans.put("sort", plan), plan=plan.to_dict())

    @app.post("/api/storage/run")
    @api
    def storage_run(d):
        plan = plans.take(d.get("plan_id", ""), "sort")
        if not plan:
            raise ApiError("This preview has expired. Preview again.", 410)
        return start("Sort files", lambda rep: FileSorter(ctx).execute(plan, rep))

    # ------------------------------------------------------------------ backup
    @app.post("/api/backup/plan")
    @api
    def backup_plan(d):
        sources = parse_path_list(d.get("sources", "")) or ctx.settings.current()["BACKUP"]["default_sources"]
        enc = bool(d.get("encrypted"))
        dest = (d.get("destination") or "").strip() or None

        def job(rep):
            plan = BackupService(ctx).plan(sources, dest, enc, reporter=rep)
            return OpResult(bool(plan.sources), "Preview ready." if plan.sources else "Nothing to back up.",
                            {"plan_id": plans.put("backup", plan), "plan": plan.to_dict()})
        return start("Backup preview", job)

    @app.post("/api/backup/run")
    @api
    def backup_run(d):
        plan = plans.peek(d.get("plan_id", ""), "backup")        # look first: a mistake must not use up the preview
        if not plan:
            raise ApiError("This preview has expired. Preview again.", 410)
        pw = d.get("password") or None
        if plan.encrypted and not pw:
            raise ApiError("This backup was previewed as encrypted: enter the password.")
        plans.take(d["plan_id"], "backup")
        return start("Backup", lambda rep: BackupService(ctx).run(plan, pw if plan.encrypted else None, rep))

    @app.get("/api/backup/list")
    @api
    def backup_list(_):
        return {"ok": True, "backups": BackupService(ctx).list_backups(), "folder": str(BackupService(ctx).default_destination())}

    # ------------------------------------------------------------------ git
    @app.post("/api/git/clone")
    @api
    def git_clone(d):
        urls = [u for u in re.split(r"[\n|]", d.get("urls", "")) if u.strip()]
        return start("Git clone", lambda rep: GitService(ctx).clone(urls, rep))

    @app.get("/api/git/repos")
    @api
    def git_repos(_):
        return {"ok": True, "repos": GitService(ctx).list_repos(), "folder": str(ctx.paths.git_dir)}

    @app.post("/api/git/pull")
    @api
    def git_pull(d):
        return start("Git pull", lambda rep: GitService(ctx).pull(d.get("name", ""), rep))

    @app.post("/api/git/bash")
    @api
    def git_bash(_):
        gb = find_git_bash()
        if not gb:
            return OpResult.failure("Git Bash was not found.")
        ok = sysutil.launch_external_terminal([gb, "--login", "-i"], ctx.paths.git_dir)
        return OpResult(ok, "Git Bash opened on this PC." if ok else "Could not open a window (Windows only).")

    # ------------------------------------------------------------------ venv
    @app.get("/api/venv/list")
    @api
    def venv_list(_):
        return {"ok": True, "venvs": VenvService(ctx).list_venvs(), "folder": str(ctx.paths.venv_dir)}

    @app.post("/api/venv/create")
    @api
    def venv_create(d):
        names = d.get("names", "").split()
        return start("Create environments", lambda rep: VenvService(ctx).create(names, d.get("destination") or None, rep))

    def _venv(d):
        v = VenvService(ctx).resolve(d.get("name", ""), d.get("base") or None)
        if not v:
            raise ApiError("That is not a virtual environment.", 404)
        return v

    @app.post("/api/venv/packages")
    @api
    def venv_packages(d):
        return VenvService(ctx).packages(_venv(d))

    @app.post("/api/venv/install")
    @api
    def venv_install(d):
        v, specs = _venv(d), d.get("packages", "").split()
        return start("Install packages", lambda rep: VenvService(ctx).install(v, specs, rep))

    @app.post("/api/venv/upgrade")
    @api
    def venv_upgrade(d):
        if d.get("name") == "__all__":
            return start("Upgrade all environments", lambda rep: VenvService(ctx).upgrade_all(rep))
        v = _venv(d)
        return start(f"Upgrade {v.name}", lambda rep: VenvService(ctx).upgrade(v, rep))

    # ------------------------------------------------------------------ network
    @app.post("/api/net/scan")
    @api
    def net_scan(_):
        return start("LAN scan", lambda rep: NetworkService(ctx).scan(rep))

    @app.get("/api/net/devices")
    @api
    def net_devices(_):
        return {"ok": True, "devices": ctx.devices.all()}

    @app.post("/api/net/message")
    @api
    def net_message(d):
        text = d.get("text", "")
        if d.get("mode") == "all":
            return start("Message all devices", lambda rep: NetworkService(ctx).broadcast_to_known_agents(text, rep))
        ips = d.get("ips") or []
        return start("Send message", lambda rep: NetworkService(ctx).send_message(ips, text, rep))

    @app.post("/api/net/task")
    @api
    def net_task(d):
        task = str(d.get("task", ""))
        if task not in LISTENER_TASKS:
            raise ApiError("That listener task is not available.")
        return start(f"Listener task: {task}",
                     lambda rep: NetworkService(ctx).run_listener_task(d.get("ips") or [], task, rep))

    @app.post("/api/net/task/capabilities")
    @api
    def net_task_capabilities(d):
        ips = d.get("ips") or ([d.get("ip")] if d.get("ip") else [])
        targets, rejected = NetworkService(ctx)._targets_for(ips)
        if not targets:
            return OpResult.failure("No valid LAN address was selected.")
        try:
            replies = NetworkService(ctx).client().request_many(targets, "CAPABILITIES", timeout=5, retries=0)
        except NoKeyError:
            return OpResult.failure("No secret key configured. Generate or import one (I/O > Keys).")
        results = {ip: (r.payload.get("capabilities", []) if r.ok else {"error": r.error})
                   for (ip, _), r in replies.items()}
        return OpResult.success("Capabilities received.", capabilities=results, skipped=rejected)

    @app.post("/api/net/operation/plan")
    @api
    def net_operation_plan(d):
        ip, operation = d.get("ip"), d.get("operation")
        password, params = d.get("admin_password"), d.get("params")
        if not isinstance(ip, str) or not isinstance(operation, str) or not isinstance(params, dict):
            raise ApiError("Choose an agent and provide a valid operation preview request.")
        if operation not in {"files.sort", "backup.create", "cleanup.temp", "cleanup.large_files"}:
            raise ApiError("That remote file operation is not available.")
        if not isinstance(password, str) or not password or len(password) > 256:
            raise ApiError("Enter the administrator signing-key password.")
        if params.get("operation") != operation:
            raise ApiError("The operation parameters do not match the selected operation.")
        return start(f"Remote preview: {operation}",
                     lambda rep: NetworkService(ctx).run_remote_operation(
                         ip, "remote.operation.plan", params, password, rep))

    @app.post("/api/net/operation/execute")
    @api
    def net_operation_execute(d):
        require_confirm(d, "EXECUTE")
        ip, password, plan_id = d.get("ip"), d.get("admin_password"), d.get("plan_id")
        if not isinstance(ip, str) or not isinstance(password, str) or not password or len(password) > 256:
            raise ApiError("Choose the same agent and enter the administrator signing-key password.")
        if not isinstance(plan_id, str) or not 16 <= len(plan_id) <= 64:
            raise ApiError("That endpoint preview is invalid or has expired.")
        params = {"plan_id": plan_id}
        backup_password = d.get("backup_password")
        if backup_password is not None:
            if not isinstance(backup_password, str) or not 1 <= len(backup_password) <= 256:
                raise ApiError("Archive password must be between 1 and 256 characters.")
            params["backup_password"] = backup_password
        return start("Remote operation execution",
                     lambda rep: NetworkService(ctx).run_remote_operation(
                         ip, "remote.operation.execute", params, password, rep))

    @app.post("/api/net/git/plan")
    @api
    def net_git_plan(d):
        ip, operation, params = d.get("ip"), d.get("operation"), d.get("params")
        password = d.get("admin_password")
        if not isinstance(ip, str) or not isinstance(operation, str) or not isinstance(params, dict):
            raise ApiError("Choose an agent and provide a valid Git preview request.")
        if operation not in {"git.clone", "git.pull"} or params.get("operation") != operation:
            raise ApiError("That remote Git operation is not available.")
        if not isinstance(password, str) or not password or len(password) > 256:
            raise ApiError("Enter the administrator signing-key password.")
        return start(f"Remote Git preview: {operation}",
                     lambda rep: NetworkService(ctx).run_remote_operation(
                         ip, "remote.git.plan", params, password, rep))

    @app.post("/api/net/git/execute")
    @api
    def net_git_execute(d):
        require_confirm(d, "EXECUTE")
        ip, password, plan_id = d.get("ip"), d.get("admin_password"), d.get("plan_id")
        if not isinstance(ip, str) or not isinstance(password, str) or not password or len(password) > 256:
            raise ApiError("Choose the same agent and enter the administrator signing-key password.")
        if not isinstance(plan_id, str) or not 16 <= len(plan_id) <= 64:
            raise ApiError("That endpoint Git preview is invalid or has expired.")
        return start("Remote Git execution",
                     lambda rep: NetworkService(ctx).run_remote_operation(
                         ip, "remote.git.execute", {"plan_id": plan_id}, password, rep))

    @app.post("/api/net/settings/plan")
    @api
    def net_settings_plan(d):
        ip, operation, params = d.get("ip"), d.get("operation"), d.get("params")
        password = d.get("admin_password")
        if not isinstance(ip, str) or operation != "settings.update" or not isinstance(params, dict):
            raise ApiError("Choose an agent and provide valid settings changes.")
        if params.get("operation") != operation or not isinstance(params.get("changes"), dict):
            raise ApiError("The settings parameters do not match the selected operation.")
        if not isinstance(password, str) or not password or len(password) > 256:
            raise ApiError("Enter the administrator signing-key password.")
        return start("Remote Agent settings preview",
                     lambda rep: NetworkService(ctx).run_remote_operation(
                         ip, "remote.settings.plan", params, password, rep))

    @app.post("/api/net/settings/execute")
    @api
    def net_settings_execute(d):
        require_confirm(d, "EXECUTE")
        ip, password, plan_id = d.get("ip"), d.get("admin_password"), d.get("plan_id")
        if not isinstance(ip, str) or not isinstance(password, str) or not password or len(password) > 256:
            raise ApiError("Choose the same agent and enter the administrator signing-key password.")
        if not isinstance(plan_id, str) or not 16 <= len(plan_id) <= 64:
            raise ApiError("That endpoint settings preview is invalid or has expired.")
        return start("Remote Agent settings execution",
                     lambda rep: NetworkService(ctx).run_remote_operation(
                         ip, "remote.settings.execute", {"plan_id": plan_id}, password, rep))

    # ------------------------------------------------------------------ PLEM fleet coordinator
    @app.get("/api/plem/fleet")
    @api
    def plem_fleet_list(_):
        return {"ok": True, "deployments": ctx.fleet.list()}

    @app.get("/api/plem/fleet/<deployment_id>")
    @api
    def plem_fleet_get(_, deployment_id):
        try:
            return {"ok": True, "deployment": ctx.fleet.get(deployment_id)}
        except ValueError as exc:
            raise ApiError(str(exc))

    @app.post("/api/plem/fleet/create")
    @api
    def plem_fleet_create(d):
        # Profile text is validated using the same parser as local PLEM.
        raw = d.get("profile_yaml")
        if not isinstance(raw, str):
            raise ApiError("Provide a PLEM YAML profile.")
        try:
            meta = plem_core.validate_profile_text(raw)
        except Exception as exc:
            raise ApiError(f"Invalid PLEM profile: {exc}")
        import hashlib
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        agents = d.get("agents")
        try:
            deployment = ctx.fleet.create(
                profile_name=str(meta["name"]), profile_version=str(meta["version"]),
                profile_yaml=raw, profile_sha256=digest,
                target_root=d.get("target_root", ""),
                agents=agents, strategy=d.get("strategy", "canary"),
                canary_count=int(d.get("canary_count", 1) or 1))
            return {"ok": True, "deployment": deployment}
        except (ValueError, TypeError) as exc:
            raise ApiError(str(exc))

    @app.post("/api/plem/fleet/<deployment_id>/start")
    @api
    def plem_fleet_start(d, deployment_id):
        require_confirm(d, "START")
        try:
            deployment = ctx.fleet.start(deployment_id)
            return {"ok": True, "deployment": deployment,
                    "notice": "Rollout record queued. Endpoint dispatch is not enabled in this build."}
        except ValueError as exc:
            raise ApiError(str(exc))

    @app.post("/api/plem/fleet/<deployment_id>/cancel")
    @api
    def plem_fleet_cancel(d, deployment_id):
        require_confirm(d, "CANCEL")
        try:
            return {"ok": True, "deployment": ctx.fleet.cancel(deployment_id)}
        except ValueError as exc:
            raise ApiError(str(exc))

    # ------------------------------------------------------------------ PLEM (this Lab Manager host only)
    def _plem_profile_rows():
        builtin_dir = Path(__file__).resolve().parents[1] / "plem" / "profiles"
        local_dir = ctx.paths.plem_profiles_dir
        local_dir.mkdir(parents=True, exist_ok=True)
        rows = []
        for prefix, source, directory in (("builtin", "Built-in", builtin_dir),
                                           ("local", "Imported", local_dir)):
            for path in sorted(directory.glob("*.yaml")):
                try:
                    meta = plem_core.profile_metadata(path)
                except plem_core.ProfileError as exc:
                    log.warning("Ignoring invalid PLEM profile %s: %s", path.name, exc)
                    continue
                rows.append({"id": f"{prefix}:{meta['name']}@{meta['version']}",
                             "name": meta["name"], "version": meta["version"],
                             "description": meta["description"], "step_count": meta["step_count"],
                             "source": source, "_path": path})
        rows.sort(key=lambda row: (row["name"], row["version"], row["source"]))
        return rows

    def _plem_profile_by_id(profile_id):
        if not isinstance(profile_id, str) or len(profile_id) > 160:
            return None
        return next((row for row in _plem_profile_rows() if row["id"] == profile_id), None)

    @app.get("/api/plem/profiles")
    @api
    def plem_profiles(_):
        rows = _plem_profile_rows()
        return {"ok": True, "profiles": [{k: v for k, v in row.items() if k != "_path"}
                                          for row in rows],
                "supported_here": os.name == "nt", "target": "This PC running Lab Manager"}

    @app.post("/api/plem/profiles/import")
    @api
    def plem_profile_import(d):
        profile_text = d.get("profile_yaml")
        if not isinstance(profile_text, str) or not profile_text.strip():
            raise ApiError("Paste a PLEM YAML profile to import.")
        try:
            meta = plem_core.validate_profile_text(profile_text)
        except plem_core.ProfileError as exc:
            raise ApiError(str(exc)) from exc
        version = str(meta["version"]).replace("+", "-")
        filename = f"{meta['name']}__{version}.yaml"
        folder = ctx.paths.plem_profiles_dir
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / filename
        try:
            with target.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(profile_text)
                stream.flush()
                os.fsync(stream.fileno())
            if os.name != "nt":
                target.chmod(0o600)
        except FileExistsError as exc:
            raise ApiError("That profile version is already imported. Increment its version to add a new one.", 409) from exc
        except OSError as exc:
            raise ApiError(f"Could not save the profile: {exc}", 500) from exc
        ctx.events.emit("plem.profile_imported", {"profile": meta["name"], "version": meta["version"]})
        return OpResult.success("Validated profile imported.", profile={
            "id": f"local:{meta['name']}@{meta['version']}", "name": meta["name"],
            "version": meta["version"], "description": meta["description"],
            "step_count": meta["step_count"], "source": "Imported"})

    @app.post("/api/plem/profiles/delete")
    @api
    def plem_profile_delete(d):
        profile_id = d.get("profile_id")
        row = _plem_profile_by_id(profile_id)
        if not row:
            raise ApiError("That profile is unavailable or invalid.", 404)
        if row["source"] != "Imported":
            raise ApiError("Built-in profiles cannot be deleted.", 403)
        require_confirm(d, f"DELETE PROFILE {row['name']} {row['version']}")
        try:
            row["_path"].unlink()
        except OSError as exc:
            raise ApiError(f"Could not remove the profile: {exc}", 500) from exc
        ctx.events.emit("plem.profile_deleted", {"profile": row["name"], "version": row["version"]})
        return OpResult.success("Imported profile deleted.")

    @app.post("/api/plem/preview")
    @api
    def plem_preview(d):
        row = _plem_profile_by_id(d.get("profile_id"))
        root = d.get("root")
        if not row:
            raise ApiError("Choose an available PLEM profile.")
        if not isinstance(root, str) or not root.strip() or len(root) > 1024:
            raise ApiError("Enter the existing target root folder on this PC.")
        try:
            plan = plem_core.preview(row["_path"], root.strip())
        except plem_core.ProfileError as exc:
            raise ApiError(str(exc)) from exc
        plan_id = plem_plans.put("plem", {"profile_id": row["id"], "profile_path": str(row["_path"]),
                                           "plan": plan})
        ctx.events.emit("plem.plan_created", {"profile": plan.profile_name,
                                                "version": plan.profile_version,
                                                "plan_digest": plan.digest[:16]})
        return {"ok": True, "plan_id": plan_id, "expires_in_seconds": 900,
                "plan": plan.as_dict(), "target": "This PC running Lab Manager"}

    @app.post("/api/plem/apply")
    @api
    def plem_apply(d):
        plan_id = d.get("plan_id")
        stored = plem_plans.peek(plan_id, "plem") if isinstance(plan_id, str) else None
        if not stored:
            raise ApiError("This PLEM plan has expired or is unavailable. Preview again.", 410)
        plan = stored["plan"]
        if d.get("confirm") != plan.confirmation:
            raise ApiError(f"Type the exact confirmation: {plan.confirmation}")
        stored = plem_plans.take(plan_id, "plem")
        if not stored:
            raise ApiError("This PLEM plan has already been used or expired. Preview again.", 410)

        def run_plem(rep):
            rep.log(f"Applying {plan.profile_name} {plan.profile_version} on this PC.")
            ctx.events.emit("plem.apply_started", {"profile": plan.profile_name,
                                                    "version": plan.profile_version,
                                                    "plan_digest": plan.digest[:16]})
            try:
                result = plem_core.apply(stored["profile_path"], plan.root,
                                         expected_digest=plan.digest,
                                         confirmation=plan.confirmation,
                                         on_event=rep.log)
            except (plem_core.ProfileError, plem_core.PlanError) as exc:
                result = plem_core.ApplyResult(False, plan.digest, (), error=str(exc))
            ctx.events.emit("plem.apply_completed" if result.ok else "plem.apply_failed",
                            {"profile": plan.profile_name, "version": plan.profile_version,
                             "completed_steps": list(result.completed),
                             "failed_step": result.failed_step})
            return {"ok": result.ok,
                    "message": "Provisioning completed." if result.ok else "Provisioning stopped at the first failure.",
                    "data": {"plan_digest": result.plan_digest, "completed_steps": list(result.completed),
                             "failed_step": result.failed_step, "error": result.error}}

        return start(f"PLEM: {plan.profile_name} {plan.profile_version}", run_plem)

    @app.get("/api/data/summary")
    @api
    def data_summary(_):
        return {"ok": True, "devices": ctx.devices.summary(), "telemetry": ctx.telemetry.summary(),
                "events": ctx.events.summary()}

    @app.get("/api/events")
    @api
    def tracked_events(_):
        q = ctx.events.query(page=request.args.get("page", 1), per_page=request.args.get("per_page", 20),
                             search=request.args.get("q", ""), event=request.args.get("event", ""),
                             agent=request.args.get("agent", ""), source=request.args.get("source", ""))
        return {"ok": True, **q, "summary": ctx.events.summary()}

    @app.post("/api/net/events/collect")
    @api
    def collect_agent_events(_):
        return start("Collect agent events", lambda rep: NetworkService(ctx).collect_events(rep))

    @app.post("/api/data/clear")
    @api
    def data_clear(d):
        require_confirm(d, "CLEAR DATA")
        choices = d.get("delete") or []
        if not isinstance(choices, list) or not choices or any(x not in {"devices", "telemetry", "events"} for x in choices):
            raise ApiError("Choose Devices, Telemetry, Events, or a combination before confirming.")
        deleted = {}
        if "devices" in choices:
            deleted["devices"] = ctx.devices.clear()
        if "telemetry" in choices:
            deleted["telemetry"] = ctx.telemetry.clear()
        if "events" in choices:
            deleted["events"] = ctx.events.clear()
        return OpResult.success("Selected local records deleted.", deleted=deleted)

    @app.post("/api/net/port")
    @api
    def net_port(d):
        return NetworkService(ctx).change_port(d.get("port", ""))

    @app.get("/api/net/listener")
    @api
    def listener_status(_):
        return {"ok": True, **listener.status()}

    @app.post("/api/net/listener/start")
    @api
    def listener_start(_):
        return listener.start_background()

    @app.post("/api/net/listener/stop")
    @api
    def listener_stop(_):
        return listener.stop()

    @app.post("/api/net/listener/free")
    @api
    def listener_free(d):
        if d.get("dry_run", True):
            return listener.stop_other(dry_run=True)
        owners = listener.stop_other(dry_run=True).data.get("owners", [])
        foreign = any(not o["is_lab_manager"] for o in owners)
        require_confirm(d, "KILL" if foreign else "STOP")
        return listener.stop_other(allow_foreign=foreign)

    @app.post("/api/net/remote")
    @api
    def net_remote(d):
        cmd = str(d.get("cmd", "")).upper()
        require_confirm(d, cmd)
        return send_remote_command(ctx, d.get("ips") or [], cmd, d.get("password", ""), int(d.get("minutes", 10) or 10))

    # ------------------------------------------------------------------ inventory
    @app.post("/api/io/software")
    @api
    def io_software(_):
        return InventoryService(ctx).software_report()

    @app.post("/api/io/lan")
    @api
    def io_lan(_):
        def job(rep):
            res = InventoryService(ctx).lan_report(rep)
            if res.ok:
                res.data["report_id"] = reports_cache.put("report", res.data["report"])
            return res
        return start("LAN inventory", job)

    @app.get("/api/io/last-scan")
    @api
    def io_last(_):
        res = InventoryService(ctx).last_scan_report()
        if res.ok:
            res.data["report_id"] = reports_cache.put("report", res.data["report"])
        return res

    @app.post("/api/io/pdf")
    @api
    def io_pdf(d):
        report = reports_cache.peek(d.get("report_id", ""), "report")
        if not report:
            raise ApiError("That report is no longer available. Run the inventory again.", 410)
        path = create_lab_report(report, ctx.paths.report_dir, ctx.settings.current()["GENERAL"]["lab_name"])
        return OpResult.success("PDF created.", file=path.name, folder=str(ctx.paths.report_dir))

    @app.get("/api/io/pdfs")
    @api
    def io_pdfs(_):
        files = sorted(ctx.paths.report_dir.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
        return {"ok": True, "files": [{"name": f.name, "size": f.stat().st_size} for f in files[:20]]}

    @app.get("/reports/<path:name>")
    def download_report(name):
        if not re.fullmatch(r"[\w\- .]+\.pdf", name):
            abort(404)
        return send_from_directory(ctx.paths.report_dir, name, as_attachment=True)

    @app.post("/api/io/shell")
    @api
    def io_shell(_):
        ok = sysutil.launch_external_terminal()
        return OpResult(ok, "A command window opened on this PC." if ok else "Shell access opens cmd.exe and is only available on Windows.")

    # ------------------------------------------------------------------ system
    @app.post("/api/sys/env")
    @api
    def sys_env(d):
        dirs = parse_path_list(d.get("dirs", ""))
        return start("Environment status", lambda rep: HealthService(ctx).environment_status(dirs, rep))

    @app.get("/api/sys/env/last")
    @api
    def sys_env_last(_):
        return {"ok": True, "status": HealthService(ctx).last_status()}

    @app.post("/api/sys/scan")
    @api
    def sys_scan(d):
        if d.get("restore"):
            require_confirm(d, "REPAIR")
        return start("System scans", lambda rep: HealthService(ctx).system_scan(rep, bool(d.get("restore"))))

    # ------------------------------------------------------------------ cleanup
    @app.post("/api/clean/top")
    @api
    def clean_top(d):
        return start("Disk usage", lambda rep: CleanupService(ctx).top_space_consumers(d.get("path") or None, 10, rep))

    @app.post("/api/clean/temp/plan")
    @api
    def temp_plan(d):
        age = d.get("min_age_hours")

        def job(rep):
            plan = CleanupService(ctx).plan_temp_cleanup(float(age) if str(age or "").strip() else None, rep)
            return OpResult.success("Preview ready.", plan_id=plans.put("temp", plan), plan=plan.to_dict())
        return start("Temp cleanup preview", job)

    @app.post("/api/clean/temp/run")
    @api
    def temp_run(d):
        require_confirm(d, "DELETE")
        plan = plans.take(d.get("plan_id", ""), "temp")
        if not plan:
            raise ApiError("This preview has expired. Preview again.", 410)
        return start("Delete temporary files", lambda rep: CleanupService(ctx).execute_cleanup(plan, rep))

    @app.get("/api/clean/recycle")
    @api
    def recycle_info(_):
        return CleanupService(ctx).recycle_bin_info()

    @app.post("/api/clean/recycle/empty")
    @api
    def recycle_empty(d):
        require_confirm(d, "EMPTY")
        return CleanupService(ctx).empty_recycle_bin()

    @app.post("/api/clean/large/plan")
    @api
    def large_plan(d):
        try:
            size = float(d.get("min_size_mb") or 100)
        except ValueError:
            raise ApiError("Minimum size must be a number.")
        res = CleanupService(ctx).plan_large_files(d.get("path", ""), size, d.get("mode", "move"))
        if not res.ok:
            return res
        plan = res.data["plan"]
        return OpResult.success(res.message, plan_id=plans.put("large", plan), plan=plan.to_dict())

    @app.post("/api/clean/large/run")
    @api
    def large_run(d):
        plan = plans.take(d.get("plan_id", ""), "large")
        if not plan:
            raise ApiError("This preview has expired. Preview again.", 410)
        return start("Large files", lambda rep: CleanupService(ctx).execute_large_files(plan, rep))

    # ------------------------------------------------------------------ keys & identity
    @app.get("/api/keys/status")
    @api
    def keys_status(_):
        return {"ok": True, **ctx.identity.status()}

    def _identity(fn):
        try:
            return fn()
        except IdentityError as e:
            return OpResult.failure(str(e))

    @app.post("/api/keys/generate")
    @api
    def keys_generate(d):
        if ctx.identity.has_key():
            require_confirm(d, "REPLACE")
        return _identity(lambda: (ctx.identity.generate_key(), OpResult.success("New secret key generated and stored (encrypted)."))[1])

    @app.post("/api/keys/import")
    @api
    def keys_import(d):
        return _identity(lambda: (ctx.identity.import_key(d.get("path", "")), OpResult.success("Key imported."))[1])

    @app.post("/api/keys/export")
    @api
    def keys_export(d):
        return _identity(lambda: OpResult.success("Key bundle exported. It contains the key in readable form: "
                                                  "copy it to the lab PCs, then delete it.",
                                                  file=str(ctx.identity.export_key_bundle(d.get("dest", "")))))

    @app.post("/api/keys/admin")
    @api
    def keys_admin(d):
        if ctx.identity.load().admin_private_key:
            require_confirm(d, "REPLACE")
        return _identity(lambda: (ctx.identity.create_admin_keys(d.get("password", "")),
                                  OpResult.success("Signing key created. Export a key bundle so endpoints get the public key."))[1])

    @app.post("/api/keys/identity")
    @api
    def keys_identity(d):
        if not ctx.identity.is_first_run() and not ctx.identity.check_password(d.get("current_password", "")):
            return OpResult.failure("Incorrect current password.")
        if not d.get("password") or d.get("password") != d.get("confirm_password"):
            return OpResult.failure("Passwords do not match or are empty.")
        return _identity(lambda: listener.setup(
            d["password"], d.get("school") or "UNIOSUN", d.get("lab") or "FOCIT Lab", d.get("bench", ""),
            d.get("log_path") or None, d.get("key_path") or None, firewall=bool(d.get("firewall")),
            startup_task=bool(d.get("startup_task"))))

    @app.post("/api/keys/legacy/delete")
    @api
    def keys_legacy(d):
        require_confirm(d, "DELETE")
        return OpResult(ctx.identity.delete_legacy_backup(), "Legacy plain-text backup deleted.")

    # ------------------------------------------------------------------ logs
    @app.get("/api/logs")
    @api
    def logs_get(_):
        limit = request.args.get("limit", "100", type=str)
        lines = logs.tail(ctx.paths.log_file, int(limit) if limit.isdigit() else 100)
        return {"ok": True, "summary": logs.summary(ctx.paths.log_file),
                "lines": [{"text": ln, "level": logs.classify(ln)} for ln in lines]}

    @app.post("/api/logs/clear")
    @api
    def logs_clear(d):
        require_confirm(d, "CLEAR")
        logs.clear(ctx.paths.log_file)
        return OpResult.success("Logs cleared.")

    # ------------------------------------------------------------------ settings
    @app.get("/api/settings")
    @api
    def settings_get(_):
        return {"ok": True, "settings": ctx.settings.current(), "immutable": sorted(IMMUTABLE_KEYS),
                "bounds": BOUNDS, "problems": ctx.settings.problems}

    @app.post("/api/settings")
    @api
    def settings_save(d):
        try:
            ctx.settings.apply(d.get("changes") or {})
        except SettingsValidationError as e:
            return {"ok": False, "message": "Settings were NOT saved.", "problems": e.problems}
        return OpResult.success("Settings saved. Components read them on their next use.")

    @app.post("/api/settings/reset")
    @api
    def settings_reset(d):
        require_confirm(d, "RESET")
        ctx.settings.reset()
        return OpResult.success("Defaults restored.")

    # ------------------------------------------------------------------ switch to the console
    @app.post("/api/switch/console")
    @api
    def switch_console(_):
        # Launching programs on this PC is only offered when the UI is local-only AND the request is local.
        if allow_remote or request.remote_addr not in ("127.0.0.1", "::1"):
            raise ApiError("Opening the console is only available when the web UI runs locally.", 403)
        return switcher.open_console(ctx)

    # ------------------------------------------------------------------ help
    @app.post("/api/update/check")
    @api
    def update_check(_):
        return check_for_update()

    @app.post("/api/update/apply")
    @api
    def update_apply(d):
        require_confirm(d, "UPDATE")
        return download_and_schedule(ctx, str(d.get("version", "")) or None)

    @app.get("/api/help")
    @api
    def help_text(_):
        return {"ok": True, "text": HELP}

    return app


def run_web(ctx: AppContext, host: str, port: int, open_browser: bool, allow_remote: bool,
            hide_console: bool = False) -> int:
    if host not in ("127.0.0.1", "localhost", "::1") and not allow_remote:
        print(f"Refusing to listen on {host}: the web UI can delete files and stop programs.\n"
              f"Use --host 127.0.0.1, or add --allow-remote if you really mean it.")
        return 2
    existing = switcher.web_info(ctx)          # single instance: re-use a running web UI
    if existing:
        url = switcher.web_url(existing)
        print(f"\n  The web interface is already running (process {existing['pid']}).\n\n    {url}\n")
        if open_browser:
            webbrowser.open(url)
        return 0
    if switcher.find_free_port(port, 1, host if host != "localhost" else "127.0.0.1") != port:
        print(f"Port {port} is already in use. Try: python main.py web --port {switcher.find_free_port(port + 1) or 5001}")
        return 2
    token = secrets.token_urlsafe(24)
    app = create_app(ctx, token, allow_remote)
    url = f"http://{host}:{port}/?token={token}"
    processes.write_pidfile(ctx.paths.web_file, port, mode="web", extra={"host": host, "token": token})
    print(f"\n  Lab Manager web UI\n  Open this link in your browser (it signs you in):\n\n    {url}\n\n  Press Ctrl+C to stop.\n")
    if open_browser:
        webbrowser.open(url)
    if hide_console:
        # Presentation only: this hides the host terminal on Windows without
        # stopping Flask, the listener, or the normal Ctrl+C shutdown path.
        sysutil.hide_console_window()
    try:
        app.run(host=host, port=port, threaded=True, debug=False, use_reloader=False)
    finally:
        processes.remove_pidfile(ctx.paths.web_file, only_if_mine=True)   # the token must not outlive the server
        ls = app.extensions["labmanager"]["listener"]
        if ls.status()["in_this_process"]:
            ls.stop()
    return 0
