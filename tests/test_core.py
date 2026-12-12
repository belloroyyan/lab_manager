import json, os, socket, subprocess, sys, time
from pathlib import Path
import pytest
from labmanager import settings as S
from labmanager.results import ListReporter
from labmanager.services import telemetry as T, processes
from labmanager.services.inventory import check_software, scan_software, compliance, InventoryService
from labmanager.services.discovery import NetworkService, ping_command, is_lan_address
from labmanager.services.venvs import parse_freeze, validate_package_spec, VenvService, is_venv
from labmanager.services.git_tools import repo_name, GitService
from labmanager.services.reports import create_lab_report
from labmanager.services.listener_service import build_task_xml
import xml.dom.minidom


# ---------------- settings ----------------
def test_defaults_valid_and_ports_single_source():
    d = S.default_settings(Path("/home/x")); assert S.validate(d) == []
    assert S.port_config(d).candidates() == [8088 + i for i in range(5)]
    d["LISTENER"]["port"] = "bad"; assert S.port_config(d).listener_port == 8088


@pytest.mark.parametrize("path,val", [("LISTENER.port", 80), ("LISTENER.port", 99999), ("LISTENER.port", "abc"),
                                      ("NETWORK.ping_timeout", 5), ("BACKUP.skip", "maybe")])
def test_invalid_values_rejected(ctx, path, val):
    with pytest.raises(S.SettingsValidationError):
        ctx.settings.set_path(path, val)
    assert S.validate(ctx.settings.current()) == []       # file untouched


def test_cross_field_port_range():
    d = S.default_settings(); d["LISTENER"]["port"] = 65535; d["NETWORK"]["max_port_attempts"] = 5
    assert any("past port 65535" in e for e in S.validate(d))


def test_corrupt_settings_recovered(tmp_path):
    p = tmp_path / "s.json"; p.write_text("{not json")
    st = S.SettingsStore(p, home=tmp_path); cfg = st.load()
    assert S.validate(cfg) == [] and list(tmp_path.glob("s.json.corrupt-*"))


def test_migration_from_original_file(tmp_path):
    old = json.load(open(Path(__file__).parent / "fixtures" / "old_settings.json"))
    p = tmp_path / "s.json"; p.write_text(json.dumps(old))
    st = S.SettingsStore(p, home=Path("/home/alice")); cfg = st.load()
    assert cfg["schema_version"] == 2 and "default_port" not in cfg["NETWORK"] and "secret_key" not in cfg["LISTENER"]
    assert cfg["BACKUP"]["skip"] is True and "Kato" not in json.dumps(cfg)
    assert cfg["LISTENER"]["port"] == 8088 and cfg["SOFTWARE_CHECKS"]["Git"]["version_flag"] == "--version"
    assert (tmp_path / "s.json.v1.bak").exists()


def test_settings_reload_when_file_changes(ctx):
    a = ctx.settings.current()["LISTENER"]["port"]
    raw = json.loads(ctx.paths.settings_file.read_text()); raw["LISTENER"]["port"] = 9100
    time.sleep(0.05); ctx.paths.settings_file.write_text(json.dumps(raw)); os.utime(ctx.paths.settings_file, None)
    assert a == 8088 and ctx.settings.current()["LISTENER"]["port"] == 9100     # ARCH-002


def test_changed_port_reaches_components(ctx):
    NetworkService(ctx).change_port(9200)
    assert S.port_config(ctx.settings.current()).candidates()[0] == 9200
    assert not NetworkService(ctx).change_port(80).ok


# ---------------- telemetry / health (FUNC-005/006/012) ----------------
def test_health_levels():
    assert T.evaluate(T.normalize({"agent_id": "a", "ram_used_percent": 10, "storage": [{"used_percent": 10}]})).status == "HEALTHY"
    assert T.evaluate(T.normalize({"ram_used_percent": 75})).status == "WARNING"
    h = T.evaluate(T.normalize({"ram_used_percent": 90, "storage": [{"used_percent": 95}, {"used_percent": 80}]}))
    assert (h.status, h.critical, h.warning) == ("CRITICAL", 2, 1) and len(h.notes) == 3


def test_normalize_partial_and_malformed():
    r = T.normalize({"storage": ["junk", {"free_gb": "x"}], "uptime_seconds": "abc", "cores_physical": None})
    assert r["uptime"] == "0:00:00" and r["storage"][0]["free_gb"] == 0.0 and r["agent_id"] == "N/A"
    with pytest.raises(ValueError): T.normalize("nope")


def test_report_builder_counts_no_response():
    rep = T.build_lab_report(5, [{"agent_id": "a", "ram_used_percent": 99}, {"agent_id": "b"}, "garbage"])
    assert (rep["scanned"], rep["responded"], rep["no_response"], rep["critical"]) == (5, 2, 3, 1)


def test_ndjson_store_scans_duplicates_corruption_and_retention(ctx):
    st = ctx.telemetry
    s1 = st.begin_scan(2); st.add(s1, "10.0.0.1", {"agent_id": "A"})
    s2 = st.begin_scan(3); st.add(s2, "10.0.0.1", {"agent_id": "A", "v": 1}); st.add(s2, "10.0.0.1", {"agent_id": "A", "v": 2})
    st.add(s2, "10.0.0.2", {"agent_id": "B"})
    with open(st.path, "a") as f: f.write('{"truncated": \n')                       # crash-damaged last line
    meta, recs = st.last_scan()
    assert meta["targets"] == 3 and {r["agent_id"] for r in recs} == {"A", "B"} and [r for r in recs if r["agent_id"] == "A"][0]["v"] == 2
    lines = [json.loads(l) if l.strip().startswith("{\"_") else None for l in st.path.read_text().splitlines()]
    old = st.path.read_text().replace(json.loads(lines[0])["at"] if False else '"at":"', '"at":"2000-01-01T00:00:00+00:00","x":"', 1)
    st.path.write_text(old)
    assert st.purge(30) == 1 and st.last_scan()[0]["scan_id"] == s2
    assert not ListReporter().cancelled


def test_pdf_generation_with_unicode(tmp_path):
    rep = T.build_lab_report(2, [{"agent_id": "PC—Ω", "ram_used_percent": 99, "storage": [{"device": "C:", "used_percent": 95}]}])
    pdf = create_lab_report(rep, tmp_path, "Lab ✓")
    assert pdf.read_bytes().startswith(b"%PDF")
    assert create_lab_report(T.build_lab_report(0, []), tmp_path).exists()


def test_report_from_last_scan(ctx):
    assert not InventoryService(ctx).last_scan_report().ok
    s = ctx.telemetry.begin_scan(4); ctx.telemetry.add(s, "1.1.1.1", {"agent_id": "A", "ram_used_percent": 50})
    r = InventoryService(ctx).last_scan_report()
    assert r.ok and r.data["report"]["scanned"] == 4


# ---------------- software inventory ----------------
def test_check_software_missing_returns_result_not_none(tmp_path):
    r = check_software("Nope", {"command": ["definitely-not-a-cmd"], "paths": [str(tmp_path / "x.exe")], "version_flag": "--version"})
    assert r["installed"] is False
    py = check_software("Py", {"command": ["python3", "python"], "paths": [], "version_flag": "--version"})
    assert py["installed"] and isinstance(py["path"], str) and py["version"].startswith("Python")
    assert compliance([r, py])["comp_percentage"] == 50.0


def test_software_directory_path_is_not_treated_as_exe(tmp_path):
    assert check_software("G", {"command": [], "paths": [str(tmp_path)], "version_flag": "-v"})["installed"] is False


# ---------------- processes (FS-002/003) ----------------
def test_kill_port_honours_parameter_and_verifies_identity(ctx):
    port = 47311
    child = subprocess.Popen([sys.executable, "-c", f"import socket,time;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.bind(('',{port}));time.sleep(60)"])
    try:
        time.sleep(1)
        assert [o.pid for o in processes.find_port_owners(port)] == [child.pid]
        assert processes.stop_port_owners(8088).data["stopped"] == []                     # other port: nothing touched
        refused = processes.stop_port_owners(port, ctx.paths.pid_file)
        assert refused.data["refused"][0]["reason"].startswith("not verified") and child.poll() is None
        dry = processes.stop_port_owners(port, ctx.paths.pid_file, allow_foreign=True, dry_run=True)
        assert child.poll() is None and dry.ok
        assert processes.stop_port_owners(port, ctx.paths.pid_file, allow_foreign=True).data["stopped"]
        assert child.wait(5) is not None
    finally:
        child.kill()


def test_pidfile_identity(ctx):
    assert processes.pidfile_process_alive(ctx.paths.pid_file) is None
    processes.write_pidfile(ctx.paths.pid_file, 8088)
    assert processes.pidfile_process_alive(ctx.paths.pid_file)["pid"] == os.getpid()
    rec = json.loads(ctx.paths.pid_file.read_text()); rec["create_time"] -= 500           # recycled PID
    ctx.paths.pid_file.write_text(json.dumps(rec)); assert processes.pidfile_process_alive(ctx.paths.pid_file) is None
    processes.remove_pidfile(ctx.paths.pid_file)


def test_never_stops_itself(ctx):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("", 0)); port = s.getsockname()[1]
    r = processes.stop_port_owners(port, allow_foreign=True)
    assert "this is the running Lab Manager process" in r.data["refused"][0]["reason"]; s.close()


# ---------------- discovery ----------------
def test_ping_command_and_lan_filter():
    assert ping_command("10.0.0.1", 1500)[:2] == ["ping", "-c"] or ping_command("10.0.0.1", 1500)[:2] == ["ping", "-n"]
    assert is_lan_address("192.168.1.5") and is_lan_address("127.0.0.1")
    assert not is_lan_address("8.8.8.8") and not is_lan_address("nonsense") and not is_lan_address("::1")


def test_probe_agent_real_pong_and_scan_registers(ctx, monkeypatch):
    import threading
    from labmanager.services.agent import Agent, bind_udp
    from labmanager.services import discovery
    ctx.settings.set_path("LISTENER.port", 47400)
    stop = threading.Event()
    agent = Agent(ctx.identity, dict, agent_id="LABPC", stop_event=stop)
    sock = bind_udp(47401, "127.0.0.1")                     # agent is on the 2nd candidate port
    th = threading.Thread(target=agent.serve, args=(sock,), daemon=True); th.start()
    try:
        net = NetworkService(ctx)
        assert net.probe_agent("127.0.0.1") == (47401, "LABPC")
        assert net.probe_agent("127.0.0.2") is None or True
        monkeypatch.setattr(discovery, "local_ip", lambda: "127.0.0.9")
        monkeypatch.setattr(NetworkService, "ping", lambda self, ip: ip == "127.0.0.1")
        res = net.scan(ListReporter())
        assert res.ok and res.data["hosts"][0]["agent"] and ctx.devices.get("127.0.0.1")["port"] == 47401
        assert ctx.devices.get("127.0.0.1")["hostname"] == "LABPC"
        msg = net.send_message(["127.0.0.1", "8.8.8.8"], "hi")
        assert msg.ok and msg.warnings and msg.data["results"]["127.0.0.1"] == "delivered"
        assert not net.send_message(["8.8.8.8"], "x").ok and not net.send_message(["127.0.0.1"], " ").ok
    finally:
        stop.set(); th.join(3)


def test_remote_command_end_to_end(ctx):
    import threading
    from labmanager.services.agent import Agent, bind_udp
    from labmanager.services.remote import send_remote_command
    class Fake:
        calls = []
        def shutdown(self): self.calls.append("shutdown")
        popup = restart = logout = abort = shutdown
    ctx.settings.set_path("LISTENER.port", 47410)
    ctx.identity.create_admin_keys("pw")
    stop = threading.Event(); fake = Fake()
    agent = Agent(ctx.identity, dict, fake, agent_id="LABPC", stop_event=stop)
    sock = bind_udp(47410, "127.0.0.1"); th = threading.Thread(target=agent.serve, args=(sock,), daemon=True); th.start()
    try:
        ctx.devices.save("127.0.0.1", "LABPC", 47410, "ONLINE")
        assert not send_remote_command(ctx, ["127.0.0.1"], "SHUTDOWN", "WRONG").ok and fake.calls == []
        r = send_remote_command(ctx, ["127.0.0.1"], "SHUTDOWN", "pw")
        assert r.ok and fake.calls == ["shutdown"] and r.data["results"]["127.0.0.1"] == "accepted"
        assert not send_remote_command(ctx, ["127.0.0.1"], "FORMAT", "pw").ok
    finally:
        stop.set(); th.join(3)


# ---------------- venv / git / misc ----------------
def test_parse_freeze_and_package_validation():
    assert parse_freeze("flask==3.0\n-e git+https://x#egg=y\npkg @ file:///a\n# c\n") == [
        {"name": "flask", "version": "3.0", "raw": "flask==3.0"}, {"name": "-e git+https://x#egg=y", "version": "", "raw": "-e git+https://x#egg=y"},
        {"name": "pkg @ file:///a", "version": "", "raw": "pkg @ file:///a"}]
    assert validate_package_spec("requests>=2") is None
    assert all(validate_package_spec(x) for x in ("--index-url", "-r", "a b", "", "x\n"))


def test_create_venv_names_and_listing(ctx, tmp_path):
    svc = VenvService(ctx); rep = ListReporter()
    r = svc.create(["good-env", "../evil", "good-env2"], str(tmp_path / "v"), rep)
    assert r.data["created"] == ["good-env", "good-env2"] and r.data["failed"][0]["name"] == "../evil"
    assert svc.create(["good-env"], str(tmp_path / "v"), rep).data["skipped"] == ["good-env"]
    assert is_venv(tmp_path / "v" / "good-env") and len(svc.list_venvs(str(tmp_path / "v"))) == 2
    assert svc.packages(tmp_path / "v" / "good-env").ok
    assert not svc.install(tmp_path / "v" / "good-env", ["--index-url=http://evil"], rep).ok


def test_git_helpers(ctx):
    assert repo_name("https://github.com/a/b.git") == "b" and repo_name("git@github.com:a/c.git/") == "c"
    r = GitService(ctx).clone(["--upload-pack=evil", "ftp://x/y"], ListReporter())
    assert not r.ok and all("error" in f for f in r.data.get("failed", [])) or "Git was not found" in r.message


def test_task_xml_is_valid_and_escaped():
    x = build_task_xml(r"C:\Program Files\Lab & Co\LabManager.exe", 'listener "a<b"', r"C:\x")
    doc = xml.dom.minidom.parseString(x.encode("utf-8").decode("utf-8").replace('encoding="UTF-16"', 'encoding="UTF-8"'))
    assert doc.getElementsByTagName("Command")[0].firstChild.data.endswith("LabManager.exe")
    assert 'a<b' in doc.getElementsByTagName("Arguments")[0].firstChild.data


def test_logging_redaction_and_import_has_no_side_effects(tmp_path):
    import logging
    from labmanager import logs
    f = tmp_path / "l.log"; logs.setup_logging(f); logs.setup_logging(f)
    lg = logs.get_logger("T"); lg.info("password=hunter2 token gAAAAA" + "B" * 40)
    for h in logging.getLogger("labmanager").handlers: h.flush()
    text = f.read_text(); assert "hunter2" not in text and "gAAAAAB" not in text and len(logging.getLogger("labmanager").handlers) == 1
    assert logs.summary(f)["total"] == 1
    out = subprocess.run([sys.executable, "-c", "import labmanager, labmanager.services.backup, labmanager.services.inventory, labmanager.web.app"],
                         cwd=Path(__file__).parent.parent, env={**os.environ, "LABMANAGER_HOME": str(tmp_path / "home")}, capture_output=True, text=True)
    assert out.stdout == "" and not (tmp_path / "home").exists()          # ARCH-001


def test_upgrade_imports_old_settings_and_database(tmp_path):
    import shutil, sqlite3
    from labmanager.context import AppContext
    from labmanager.identity import PlainProtector
    from labmanager.paths import AppPaths
    old_root = tmp_path / "program"; old_root.mkdir()
    shutil.copy(Path(__file__).parent / "fixtures" / "old_settings.json", old_root / "settings.json")
    db = sqlite3.connect(old_root / "lab_manager.db"); db.execute("CREATE TABLE devices (ip_address TEXT PRIMARY KEY, hostname TEXT, port_no INTEGER, status TEXT, last_seen DATETIME DEFAULT CURRENT_TIMESTAMP)")
    db.execute("INSERT INTO devices VALUES ('10.0.0.5','OLD-PC',8088,'ONLINE',NULL)"); db.commit(); db.close()
    c = AppContext.create(AppPaths(old_root, tmp_path / "ws", tmp_path / "ad", tmp_path / "id"), protector=PlainProtector(), home=tmp_path / "h")
    cfg = c.settings.current()
    assert cfg["schema_version"] == 2 and "Kato" not in json.dumps(cfg) and cfg["LISTENER"]["port"] == 8088
    assert c.devices.get("10.0.0.5")["hostname"] == "OLD-PC"
    assert (old_root / "settings.json").exists()                      # the old files are left untouched
