import json, os, signal, socket, subprocess, sys, time, urllib.request
from pathlib import Path
import pytest
from labmanager import __version__, sysutil
from labmanager.services import processes, switcher
from labmanager.web.app import create_app


def fake_web_record(ctx, port=5055):
    processes.write_pidfile(ctx.paths.web_file, port, mode="web", extra={"host": "127.0.0.1", "token": "TKN"})


def test_version_is_3_2_0():
    assert __version__ == "3.2.1"


def test_record_has_token_and_owner_only_permissions(ctx):
    fake_web_record(ctx)
    info = switcher.web_info(ctx)
    assert info["token"] == "TKN" and switcher.web_url(info) == "http://127.0.0.1:5055/?token=TKN"
    if os.name == "posix":
        assert oct(ctx.paths.web_file.stat().st_mode & 0o777) == "0o600"


def test_stale_record_is_ignored(ctx):
    fake_web_record(ctx)
    rec = json.loads(ctx.paths.web_file.read_text()); rec["create_time"] -= 999
    ctx.paths.web_file.write_text(json.dumps(rec))
    assert switcher.web_info(ctx) is None


def test_remove_only_if_mine(ctx):
    ctx.paths.web_file.write_text(json.dumps({"pid": 1, "create_time": 0}))
    processes.remove_pidfile(ctx.paths.web_file, only_if_mine=True)
    assert ctx.paths.web_file.exists()                       # someone else's record is not deleted
    processes.write_pidfile(ctx.paths.web_file, 1)
    processes.remove_pidfile(ctx.paths.web_file, only_if_mine=True)
    assert not ctx.paths.web_file.exists()


def test_find_free_port_skips_busy_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); busy = s.getsockname()[1]
    try:
        assert switcher.find_free_port(busy, 5) != busy
    finally:
        s.close()


def test_open_web_reuses_running_instance_without_spawning(ctx):
    fake_web_record(ctx)
    calls, opened = [], []
    res = switcher.open_web(ctx, spawn=lambda *a: calls.append(a), opener=lambda u: opened.append(u) or True)
    assert res.ok and not calls and opened == ["http://127.0.0.1:5055/?token=TKN"] and res.data["started"] is False


def test_open_web_spawns_waits_then_opens_signed_in_url(ctx):
    seen = {}
    def spawn(argv, cwd, log_file):                           # stands in for the real server: writes its record
        seen["argv"] = argv; fake_web_record(ctx, int(argv[-1]))
    opened = []
    res = switcher.open_web(ctx, spawn=spawn, opener=lambda u: opened.append(u) or True, wait=3)
    assert res.ok and res.data["started"] and "web" in seen["argv"] and "--port" in seen["argv"]
    assert opened[0].endswith("?token=TKN")


def test_open_web_times_out_with_clear_message_and_survives_no_browser(ctx):
    res = switcher.open_web(ctx, spawn=lambda *a: None, opener=lambda u: True, wait=0.3)
    assert not res.ok and "did not start in time" in res.message
    fake_web_record(ctx)
    def boom(u): raise RuntimeError("no browser")
    ok = switcher.open_web(ctx, spawn=lambda *a: None, opener=boom)
    assert ok.ok and ok.data["browser_opened"] is False and "Open the link" in ok.message


def test_open_web_spawn_failure(ctx):
    def bad(*a): raise OSError("denied")
    assert not switcher.open_web(ctx, spawn=bad, wait=0.2).ok


def test_open_console_guards_against_duplicates_and_non_windows(ctx):
    calls = []
    assert not switcher.open_console(ctx, spawn=lambda *a: calls.append(a) or False).ok     # unsupported platform message
    processes.write_pidfile(ctx.paths.console_file, 0, mode="console")
    res = switcher.open_console(ctx, spawn=lambda *a: calls.append(a) or True)
    assert not res.ok and res.data["already_open"] and len(calls) == 1                         # no second console
    switcher.unregister_console(ctx)
    assert switcher.open_console(ctx, spawn=lambda argv, cwd: calls.append(argv) or True).ok
    assert calls[-1][-1].endswith("main.py")


def test_frozen_command_line(ctx, monkeypatch):
    monkeypatch.setattr(switcher, "is_frozen", lambda: True)
    assert switcher.app_argv(ctx, "web", "--port", "5001") == [sys.executable, "web", "--port", "5001"]


def test_register_unregister_console(ctx):
    switcher.register_console(ctx); assert switcher.console_info(ctx)
    switcher.unregister_console(ctx); assert switcher.console_info(ctx) is None


# ---- the web endpoint ----
def client_for(ctx, allow_remote=False):
    app = create_app(ctx, "t", allow_remote=allow_remote); c = app.test_client(); c.get("/?token=t", follow_redirects=True)
    return c


def post(c, url):
    with c.session_transaction() as s: tok = s["csrf"]
    return c.post(url, json={}, headers={"X-CSRF-Token": tok})


def test_console_endpoint(ctx, monkeypatch):
    c = client_for(ctx)
    monkeypatch.setattr(switcher, "_spawn_console", lambda argv, cwd: True)
    monkeypatch.setattr(sysutil, "IS_WINDOWS", True)
    from labmanager.results import OpResult
    monkeypatch.setattr(switcher, "open_console", lambda ctx: OpResult.success("A console window opened on this PC."))
    r = post(c, "/api/switch/console"); assert r.status_code == 200 and r.get_json()["ok"]
    assert c.post("/api/switch/console", json={}).status_code == 403                          # CSRF still required
    st = c.get("/api/status").get_json(); assert st["allow_remote"] is False and st["console_open"] is False


def test_console_endpoint_refused_when_remote_allowed(ctx):
    c = client_for(ctx, allow_remote=True)
    assert post(c, "/api/switch/console").status_code == 403
    assert c.get("/api/status").get_json()["allow_remote"] is True


def test_console_menu_has_web_option_and_registers(ctx, monkeypatch):
    from labmanager.cli import menu
    monkeypatch.setattr(menu, "clear", lambda: None)
    answers = iter(["w", "", "0"]); seen = {}
    monkeypatch.setattr("builtins.input", lambda *a: next(answers))
    from labmanager.results import OpResult
    def fake_open(c): seen["registered"] = bool(switcher.console_info(c)); return OpResult.success("ok", url="http://x")
    monkeypatch.setattr(switcher, "open_web", fake_open)
    menu.run_menu(ctx)
    assert seen["registered"] and switcher.console_info(ctx) is None                           # registered while open, cleaned on exit


# ---- real processes: the server writes/removes its record, a second launch re-uses it ----
def test_real_web_server_lifecycle(tmp_path):
    root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "LABMANAGER_HOME": str(tmp_path / "home")}
    port = switcher.find_free_port(5400)
    srv = subprocess.Popen([sys.executable, "main.py", "web", "--port", str(port)], cwd=root, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        record = tmp_path / "home" / "appdata" / "web.json"
        for _ in range(100):
            if record.exists(): break
            time.sleep(0.1)
        rec = json.loads(record.read_text()); assert rec["port"] == port and rec["token"]
        time.sleep(0.5)
        import http.cookiejar
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        page = opener.open(f"http://127.0.0.1:{port}/?token={rec['token']}")       # the console's hand-over link works
        assert page.status == 200 and b"Lab Manager" in page.read()
        assert json.load(opener.open(f"http://127.0.0.1:{port}/api/status"))["version"] == __version__
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status")           # no cookie: refused
            raise AssertionError("unauthenticated request was accepted")
        except urllib.error.HTTPError as e:
            assert e.code == 401
        again = subprocess.run([sys.executable, "main.py", "web", "--port", str(port + 1)], cwd=root, env=env, capture_output=True, text=True, timeout=30)
        assert "already running" in again.stdout and f"token={rec['token']}" in again.stdout
        srv.send_signal(signal.SIGINT); srv.wait(10)
        assert not record.exists()                            # the token does not outlive the server
    finally:
        if srv.poll() is None: srv.kill()
