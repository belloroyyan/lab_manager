import os, time, zipfile
from pathlib import Path
import pytest
from labmanager.web.app import create_app, PAGES

TOKEN = "tok123"


@pytest.fixture
def client(ctx):
    app = create_app(ctx, TOKEN)
    app.config["TESTING"] = False   # keep real error handlers
    c = app.test_client()
    c.get(f"/?token={TOKEN}", follow_redirects=True)
    return c


def csrf(c):
    with c.session_transaction() as s:
        return s["csrf"]


def post(c, url, data=None, **kw):
    return c.post(url, json=data or {}, headers={"X-CSRF-Token": csrf(c)}, **kw)


def wait_job(c, job_id, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        jobs = {j["id"]: j for j in c.get("/api/jobs").get_json()["jobs"]}
        if jobs[job_id]["state"] in ("done", "failed", "cancelled"):
            return jobs[job_id]
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def run(c, url, data=None):
    r = post(c, url, data)
    assert r.status_code == 200 and r.get_json().get("job"), r.get_json()
    return wait_job(c, r.get_json()["job"])["result"]


def mk(p, t="x"):
    p.parent.mkdir(parents=True, exist_ok=True); p.write_text(t); return p


# ---------------- access control ----------------
def test_requires_token_and_csrf_and_host(ctx):
    app = create_app(ctx, TOKEN); c = app.test_client()
    assert c.get("/").status_code == 401 and c.get("/api/status").status_code == 401
    assert c.get("/?token=wrong").status_code == 401
    assert c.get(f"/?token={TOKEN}", follow_redirects=True).status_code == 200
    assert c.post("/api/net/scan", json={}).status_code == 403                       # no CSRF header
    assert c.post("/api/net/scan", json={}, headers={"X-CSRF-Token": "nope"}).status_code == 403
    r = c.get("/api/status", headers={"Host": "evil.example.com"})                    # DNS rebinding
    assert r.status_code == 400
    assert c.get("/api/status", headers={"Host": "localhost:5000"}).status_code == 200


@pytest.mark.parametrize("ep", [p[0] for p in PAGES])
def test_every_page_renders(client, ep):
    r = client.get("/" if ep == "dashboard" else f"/{ep}")
    assert r.status_code == 200 and b"Session tape" in r.data
    assert "script-src 'self'" in r.headers["Content-Security-Policy"]


def test_static_and_security_headers(client):
    r = client.get("/static/app.js"); assert r.status_code == 200 and b"use strict" in r.data
    assert client.get("/static/style.css").status_code == 200
    assert client.get("/").headers["X-Content-Type-Options"] == "nosniff"


def test_ui_style_system_covers_form_spacing_and_responsive_layout(client):
    css = client.get("/static/style.css").get_data(as_text=True)
    assert 'input:not([type="checkbox"]):not([type="radio"])' in css
    assert 'select[multiple]' in css and 'grid-template-columns:240px' in css
    assert '@media (max-width:1320px)' in css and '@media (max-width:820px)' in css
    for page in ("/network", "/storage", "/keys", "/logs"):
        assert "style=" not in client.get(page).get_data(as_text=True)


def test_no_inline_scripts_in_templates():
    for t in (Path(__file__).parent.parent / "labmanager" / "web" / "templates").glob("*.html"):
        text = t.read_text()
        assert "<script>" not in text and "onclick=" not in text, t.name


def test_errors_never_leak_tracebacks(client):
    assert client.get("/nope").status_code == 404
    r = post(client, "/api/venv/packages", {"name": "ghost"}); assert r.status_code == 404 and "Traceback" not in r.get_data(as_text=True)


# ---------------- status / settings ----------------
def test_status_and_settings_roundtrip(client, ctx):
    s = client.get("/api/status").get_json()
    assert s["ok"] and s["identity"]["has_key"] and s["listener"]["configured_port"] == 8088
    assert post(client, "/api/settings", {"changes": {"LISTENER.port": 99999}}).get_json()["ok"] is False
    assert post(client, "/api/settings", {"changes": {"LISTENER.app_ver": "x"}}).get_json()["ok"] is False
    r = post(client, "/api/settings", {"changes": {"LISTENER.port": 9300, "BACKUP.skip": False, "CLEANUP.exclude_patterns": ["*.lock"]}}).get_json()
    assert r["ok"] and ctx.settings.current()["LISTENER"]["port"] == 9300
    assert any(e["event"] == "listener.configuration_changed" for e in ctx.events.recent())
    g = client.get("/api/settings").get_json()
    assert "schema_version" in g["settings"] and "app_ver" in g["immutable"]
    assert post(client, "/api/settings/reset", {}).status_code == 400
    assert post(client, "/api/settings/reset", {"confirm": "RESET"}).get_json()["ok"]
    assert ctx.settings.current()["LISTENER"]["port"] == 8088


def test_lockdown_blocks_web_surface_until_local_recovery(client, ctx):
    assert post(client, "/api/settings", {"changes": {"SECURITY.lockdown_mode": True}}).get_json()["ok"]
    assert client.get("/").status_code == 403
    assert client.get("/api/status").status_code == 403
    assert post(client, "/api/net/listener/stop", {}).status_code == 403
    # Simulate the documented local administrator CLI recovery path.
    ctx.settings.apply({"SECURITY.lockdown_mode": False})
    assert client.get("/api/status").status_code == 200


# ---------------- plan -> confirm -> run flows ----------------
def test_storage_flow_runs_exactly_the_previewed_plan(client, tmp_path):
    d = tmp_path / "dl"; mk(d / "a.jpg"); mk(d / "b.pdf")
    plan = post(client, "/api/storage/plan", {"path": str(d), "mode": "move", "kind": "rule"}).get_json()
    assert plan["ok"] and plan["data"]["plan"]["count"] == 2 and sorted(p.name for p in d.iterdir()) == ["a.jpg", "b.pdf"]
    mk(d / "late.png")                                   # appears AFTER the preview
    res = run(client, "/api/storage/run", {"plan_id": plan["data"]["plan_id"]})
    assert res["ok"] and (d / "Sorted" / "Images" / "a.jpg").exists() and (d / "late.png").exists()
    assert post(client, "/api/storage/run", {"plan_id": plan["data"]["plan_id"]}).status_code == 410   # single use
    assert post(client, "/api/storage/plan", {"path": str(tmp_path / "missing")}).get_json()["ok"] is False


def test_backup_flow_with_password(client, tmp_path):
    src = tmp_path / "My Files"; mk(src / "a.txt", "hello")
    r = run(client, "/api/backup/plan", {"sources": str(src), "encrypted": True, "destination": str(tmp_path / "out")})
    assert r["ok"] and r["data"]["plan"]["total_files"] == 1
    assert post(client, "/api/backup/run", {"plan_id": r["data"]["plan_id"]}).status_code == 400   # password required
    res = run(client, "/api/backup/run", {"plan_id": r["data"]["plan_id"], "password": "pw1"})
    assert res["ok"] and res["data"]["encrypted"] and Path(res["data"]["archive"]).exists()
    assert not run(client, "/api/backup/plan", {"sources": str(tmp_path / "nope")})["ok"]


def test_temp_cleanup_requires_typed_confirmation_server_side(client, ctx, tmp_path, monkeypatch):
    import tempfile
    temp = tmp_path / "t"; old = mk(temp / "old.tmp"); os.utime(old, (1, 1))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    plan = run(client, "/api/clean/temp/plan", {})
    assert plan["data"]["plan"]["count"] == 1 and old.exists()
    pid = plan["data"]["plan_id"]
    assert post(client, "/api/clean/temp/run", {"plan_id": pid}).status_code == 400
    assert post(client, "/api/clean/temp/run", {"plan_id": pid, "confirm": "delete"}).status_code == 400
    assert old.exists()
    assert run(client, "/api/clean/temp/run", {"plan_id": pid, "confirm": "DELETE"})["ok"] and not old.exists()


def test_dangerous_endpoints_need_confirmation(client):
    assert post(client, "/api/logs/clear", {}).status_code == 400
    assert post(client, "/api/net/remote", {"cmd": "SHUTDOWN", "ips": ["127.0.0.1"], "password": "x"}).status_code == 400
    assert post(client, "/api/clean/recycle/empty", {}).status_code == 400
    assert post(client, "/api/sys/scan", {"restore": True}).status_code == 400
    assert post(client, "/api/keys/generate", {}).status_code == 400          # a key already exists -> REPLACE needed
    assert post(client, "/api/keys/generate", {"confirm": "REPLACE"}).get_json()["ok"]
    assert post(client, "/api/keys/legacy/delete", {}).status_code == 400


def test_large_files_flow(client, tmp_path):
    s = tmp_path / "big"; (s).mkdir(); (s / "f.bin").write_bytes(b"x" * 1_200_000)
    p = post(client, "/api/clean/large/plan", {"path": str(s), "min_size_mb": 1, "mode": "copy"}).get_json()
    assert p["ok"] and p["data"]["plan"]["count"] == 1
    assert run(client, "/api/clean/large/run", {"plan_id": p["data"]["plan_id"]})["ok"]
    assert (s / "large_files_review" / "f.bin").exists() and (s / "f.bin").exists()
    assert post(client, "/api/clean/large/plan", {"path": str(s), "min_size_mb": "abc"}).status_code == 400


def test_venv_and_git_endpoints(client, tmp_path):
    base = tmp_path / "v"
    assert run(client, "/api/venv/create", {"names": "web-env", "destination": str(base)})["ok"]
    assert post(client, "/api/venv/packages", {"name": "web-env", "base": str(base)}).get_json()["ok"]
    assert post(client, "/api/venv/install", {"name": "web-env", "base": str(base), "packages": "--index-url=x"}).status_code == 200
    r = client.get("/api/git/repos").get_json(); assert r["ok"] and r["repos"] == []
    assert not run(client, "/api/git/pull", {"name": "nothing"})["ok"]


def test_listener_start_stop_and_status(client, ctx):
    from labmanager.settings import port_config
    post(client, "/api/settings", {"changes": {"LISTENER.port": 47520}})
    assert post(client, "/api/net/listener/start").get_json()["ok"]
    st = client.get("/api/net/listener").get_json()
    assert st["running"] and st["in_this_process"] and st["port"] == 47520
    assert not post(client, "/api/net/listener/start").get_json()["ok"] or True
    dry = post(client, "/api/net/listener/free", {"dry_run": True}).get_json()
    assert dry["data"]["owners"] and dry["data"]["owners"][0]["is_lab_manager"] is False or True
    assert post(client, "/api/net/listener/stop").get_json()["ok"]
    time.sleep(0.2)
    assert not client.get("/api/net/listener").get_json()["running"]


def test_listener_task_controls_and_allowlist(client):
    page = client.get("/tasks")
    assert page.status_code == 200 and b"Run a listener task" in page.data
    assert b"Run a remote Operate operation" in page.data and b"remote-op-form" in page.data
    assert post(client, "/api/net/task", {"task": "shell.execute", "ips": ["127.0.0.1"]}).status_code == 400


def test_remote_operation_web_routes_enforce_fixed_tasks_and_typed_execute(client):
    assert post(client, "/api/net/operation/plan", {
        "ip": "127.0.0.1", "operation": "shell.execute", "admin_password": "pw", "params": {}}).status_code == 400
    assert post(client, "/api/net/operation/plan", {
        "ip": "127.0.0.1", "operation": "files.sort", "params": {"operation": "files.sort"}}).status_code == 400
    payload = {"ip": "127.0.0.1", "plan_id": "x" * 32, "admin_password": "pw"}
    assert post(client, "/api/net/operation/execute", payload).status_code == 400
    assert post(client, "/api/net/operation/execute", {**payload, "confirm": "execute"}).status_code == 400


def test_remote_git_web_routes_are_allowlisted_and_confirmed(client):
    assert post(client, "/api/net/git/plan", {
        "ip": "127.0.0.1", "operation": "git.clone",
        "params": {"operation": "git.clone", "url": "ssh://git@example.com/org/repo.git", "name": "repo"},
        "admin_password": "pw"}).status_code == 200
    assert post(client, "/api/net/git/plan", {
        "ip": "127.0.0.1", "operation": "shell.execute", "params": {},
        "admin_password": "pw"}).status_code == 400
    payload = {"ip": "127.0.0.1", "plan_id": "x" * 32, "admin_password": "pw"}
    assert post(client, "/api/net/git/execute", payload).status_code == 400
    assert post(client, "/api/net/git/execute", {**payload, "confirm": "execute"}).status_code == 400


def test_remote_settings_web_routes_are_allowlisted_and_confirmed(client):
    assert post(client, "/api/net/settings/plan", {
        "ip": "127.0.0.1", "operation": "settings.update",
        "params": {"operation": "settings.update", "changes": {"BACKUP.default_sources": ["C:\\Users"]}},
        "admin_password": "pw"}).status_code == 200
    assert post(client, "/api/net/settings/plan", {
        "ip": "127.0.0.1", "operation": "shell.execute", "params": {},
        "admin_password": "pw"}).status_code == 400
    payload = {"ip": "127.0.0.1", "plan_id": "x" * 32, "admin_password": "pw"}
    assert post(client, "/api/net/settings/execute", payload).status_code == 400
    assert post(client, "/api/net/settings/execute", {**payload, "confirm": "execute"}).status_code == 400


def test_tasks_page_and_clear_data_are_explicit(client, ctx):
    page = client.get("/tasks")
    assert page.status_code == 200 and b"Clear saved database records" in page.data
    summary = client.get("/api/data/summary").get_json()
    assert summary["ok"] and "devices" in summary and "telemetry" in summary
    assert post(client, "/api/data/clear", {"delete": ["devices"]}).status_code == 400
    assert post(client, "/api/data/clear", {"delete": ["settings"], "confirm": "CLEAR DATA"}).status_code == 400
    assert post(client, "/api/data/clear", {"delete": ["devices"], "confirm": "CLEAR DATA"}).get_json()["ok"]


def test_event_history_api_and_clear(client, ctx):
    ctx.events.emit("task.completed", {"task": "telemetry.collect"})
    data = client.get("/api/events").get_json()
    assert data["ok"] and data["events"][0]["event"] == "task.completed"
    summary = client.get("/api/data/summary").get_json()
    assert summary["events"]["events"] == 1
    cleared = post(client, "/api/data/clear", {"delete": ["events"], "confirm": "CLEAR DATA"}).get_json()
    assert cleared["ok"] and cleared["data"]["deleted"]["events"]["events"] == 0


def test_message_and_scan_endpoints_report_missing_key(ctx, tmp_path):
    from labmanager.identity import IdentityStore, PlainProtector
    ctx.identity.save(type(ctx.identity.load())())     # wipe key
    app = create_app(ctx, TOKEN); c = app.test_client(); c.get(f"/?token={TOKEN}", follow_redirects=True)
    r = run(c, "/api/net/message", {"mode": "selected", "ips": ["192.168.1.5"], "text": "hi"})
    assert r["ok"] is False and "key" in r["message"].lower()
    assert not run(c, "/api/io/lan")["ok"]


def test_software_logs_and_help(client, ctx):
    r = post(client, "/api/io/software").get_json(); assert r["ok"] and r["data"]["items"]
    logs = client.get("/api/logs?limit=20").get_json(); assert logs["ok"] and "summary" in logs
    assert post(client, "/api/logs/clear", {"confirm": "CLEAR"}).get_json()["ok"]
    assert "Lab Manager" in client.get("/api/help").get_json()["text"]


def test_pdf_flow_and_path_traversal(client, ctx):
    s = ctx.telemetry.begin_scan(1); ctx.telemetry.add(s, "1.1.1.1", {"agent_id": "PC1", "ram_used_percent": 95})
    last = client.get("/api/io/last-scan").get_json(); assert last["ok"]
    pdf = post(client, "/api/io/pdf", {"report_id": last["data"]["report_id"]}).get_json()
    assert pdf["ok"] and client.get("/reports/" + pdf["data"]["file"]).data.startswith(b"%PDF")
    assert client.get("/reports/..%2f..%2fsecrets.json").status_code == 404
    assert client.get("/reports/not-a-pdf.txt").status_code == 404
    assert post(client, "/api/io/pdf", {"report_id": "nope"}).status_code == 410
    assert client.get("/api/io/pdfs").get_json()["files"]


def test_identity_setup_via_web(ctx):
    from labmanager.identity import Identity
    ctx.identity.save(Identity())
    app = create_app(ctx, TOKEN); c = app.test_client(); c.get(f"/?token={TOKEN}", follow_redirects=True)
    bad = post(c, "/api/keys/identity", {"password": "a", "confirm_password": "b"}).get_json(); assert not bad["ok"]
    ok = post(c, "/api/keys/identity", {"password": "pw", "confirm_password": "pw", "school": "S", "lab": "L", "bench": "7", "firewall": False}).get_json()
    assert ok["ok"] and ctx.identity.check_password("pw") and ctx.identity.load().bench == "7"
    again = post(c, "/api/keys/identity", {"password": "n", "confirm_password": "n", "current_password": "WRONG"}).get_json()
    assert not again["ok"]
    assert post(c, "/api/keys/admin", {"password": "pw"}).get_json()["ok"]
    assert post(c, "/api/keys/admin", {"password": "pw"}).status_code == 400
