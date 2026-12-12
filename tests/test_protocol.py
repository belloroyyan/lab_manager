import json, socket, threading, time
import pytest
from labmanager.identity import IdentityStore, PlainProtector
from labmanager.protocol import *
from labmanager.services.agent import Agent, bind_udp
from labmanager.transport import AgentClient


class Fake:
    def __init__(self): self.calls = []
    def popup(self, s, t): self.calls.append(("popup", t))
    def shutdown(self): self.calls.append("shutdown")
    def restart(self): self.calls.append("restart")
    def logout(self): self.calls.append("logout")
    def abort(self): self.calls.append("abort")


def make_agent(ctx, clock=time.time, **kw):
    fake = Fake()
    stop = threading.Event()
    return Agent(ctx.identity, lambda: {"agent_id": "PC1", "ram_used_percent": 5}, fake,
                 agent_id="PC1", clock=clock, stop_event=stop, **kw), fake


def sealed(ctx, cmd="PING", **kw):
    ch = SecureChannel(ctx.identity.fernet)
    env = Envelope(kw.pop("type", TYPE_REQUEST), cmd, "console", **kw)
    return ch, env, ch.seal(env)


def decode(ctx, data):
    return SecureChannel(ctx.identity.fernet).open(data)


# ---- SEC-001: nothing may crash the handler ---------------------------------
@pytest.mark.parametrize("junk", [b"", b"garbage", b"LAB2:", b"LAB2:notatoken", b"LAB|abc", b"\xff\xfe" * 50,
                                  b"LAB2:" + b"A" * 20000, b"LAB2:" + b"A" * 100])
def test_garbage_never_crashes_or_replies(ctx, junk):
    agent, _ = make_agent(ctx)
    assert agent.handle(junk, ("10.0.0.9", 1)) is None


def test_wrong_key_is_rejected(ctx, tmp_path):
    other = IdentityStore(tmp_path / "other.json", PlainProtector()); other.create("x", "a", "b"); other.generate_key()
    data = SecureChannel(other.fernet).seal(Envelope(TYPE_REQUEST, "PING", "evil"))
    agent, _ = make_agent(ctx)
    assert agent.handle(data, ("10.0.0.9", 1)) is None


def test_agent_without_key_does_not_crash(tmp_path):
    store = IdentityStore(tmp_path / "n.json", PlainProtector())
    agent = Agent(store, dict, Fake(), agent_id="X")
    assert agent.handle(b"LAB2:abc", ("1.1.1.1", 1)) is None


def test_ping_and_info(ctx):
    agent, _ = make_agent(ctx)
    _, env, data = sealed(ctx, "PING")
    r = decode(ctx, agent.handle(data, ("10.0.0.1", 5)))
    assert r.type == TYPE_RESPONSE and r.reply_to == env.id and r.payload["pong"]
    _, _, data = sealed(ctx, "INFO")
    assert decode(ctx, agent.handle(data, ("10.0.0.1", 5))).payload["telemetry"]["agent_id"] == "PC1"


def test_agent_audits_replay_authentication_and_wrong_target(ctx):
    agent, _ = make_agent(ctx)
    packet = sealed(ctx, "PING")[2]
    assert agent.handle(packet, ("10.0.0.8", 5))
    assert agent.handle(packet, ("10.0.0.8", 5)) is None
    rows = agent.events.recent()
    assert any(x["event"] == "security.replay_attempt" for x in rows)
    agent.handle(b"LAB2:not-a-valid-token", ("10.0.0.9", 5))
    assert any(x["event"] == "security.authentication_failed" for x in agent.events.recent())
    ctx.identity.create_admin_keys("pw")
    agent, _ = make_agent(ctx)
    assert reply(ctx, agent, signed(ctx, "ENABLE_REMOTE", to="PC1"))["enabled"]
    assert reply(ctx, agent, signed(ctx, "SHUTDOWN", to="OTHER-PC"))["error"] == "wrong_target"
    assert any(x["event"] == "security.wrong_target" for x in agent.events.recent())


def test_agent_event_buffer_is_fetchable_and_lifecycle_is_audited(ctx):
    from labmanager.services.events import EventStore
    from labmanager.services.agent import Agent
    events = EventStore(agent_id="PC1")
    agent = Agent(ctx.identity, lambda: {}, Fake(), agent_id="PC1", event_store=events)
    assert agent.handle(sealed(ctx, "EVENTS", payload={"after_seq": 0})[2], ("10.0.0.1", 5))
    sock = bind_udp(0, "127.0.0.1")
    stop = threading.Event(); agent.stop_event = stop
    t = threading.Thread(target=agent.serve, args=(sock,), daemon=True); t.start()
    try:
        time.sleep(0.05)
        stop.set(); t.join(3)
        names = [x["event"] for x in events.recent()]
        assert "agent.started" in names and "agent.stopped" in names
    finally:
        sock.close()


def test_admin_collects_remote_events_from_known_agent(ctx, tmp_path):
    from labmanager.services.events import EventStore
    from labmanager.services.agent import Agent
    from labmanager.services.discovery import NetworkService
    endpoint_events = EventStore(tmp_path / "endpoint-events.ndjson", agent_id="PC1")
    endpoint_events.emit("agent.started")
    endpoint_events.emit("task.completed", {"task": "telemetry.collect"})
    agent = Agent(ctx.identity, lambda: {}, Fake(), agent_id="PC1", event_store=endpoint_events)
    sock = bind_udp(0, "127.0.0.1")
    port = sock.getsockname()[1]
    stop = threading.Event(); agent.stop_event = stop
    thread = threading.Thread(target=agent.serve, args=(sock,), daemon=True); thread.start()
    ctx.devices.save("127.0.0.1", "PC1", port, "ONLINE")
    try:
        result = NetworkService(ctx).collect_events()
        assert result.ok and result.data["imported"] >= 2
        rows = ctx.events.recent()
        assert any(x["event"] == "task.completed" and x["source"] == "remote" for x in rows)
        assert ctx.events.cursor("127.0.0.1") > 0
        again = NetworkService(ctx).collect_events()
        assert again.ok and again.data["imported"] == 0
    finally:
        stop.set(); thread.join(3); sock.close()


def test_typed_tasks_are_capability_limited_and_schema_checked(ctx):
    from labmanager.services.listener_tasks import TaskDispatcher
    dispatcher = TaskDispatcher(ctx, lambda: {"agent_id": "PC1", "ram_used_percent": 5})
    agent, _ = make_agent(ctx, task_dispatcher=dispatcher)
    capabilities = decode(ctx, agent.handle(sealed(ctx, "CAPABILITIES")[2], ("10.0.0.1", 5))).payload
    assert {x["task"] for x in capabilities["capabilities"]} == {
        "telemetry.collect", "inventory.software", "remote.operation.plan", "remote.operation.execute",
        "remote.git.plan", "remote.git.execute", "remote.settings.plan", "remote.settings.execute"}
    remote_caps = {x["task"]: x for x in capabilities["capabilities"] if x["task"].startswith("remote.")}
    assert all(x["requires_admin_signature"] and not x["read_only"] for x in remote_caps.values())
    payload = {"schema_version": 1, "task": "telemetry.collect", "params": {}}
    result = decode(ctx, agent.handle(sealed(ctx, "TASK", payload=payload)[2], ("10.0.0.1", 5))).payload
    assert result["ok"] and result["data"]["telemetry"]["agent_id"] == "PC1"
    bad = {"schema_version": 1, "task": "telemetry.collect", "params": {}, "command": "whoami"}
    rejected = decode(ctx, agent.handle(sealed(ctx, "TASK", payload=bad)[2], ("10.0.0.1", 5))).payload
    assert rejected == {"ok": False, "error": "unknown_task_fields"}
    unknown = {"schema_version": 1, "task": "shell.execute", "params": {}}
    rejected = decode(ctx, agent.handle(sealed(ctx, "TASK", payload=unknown)[2], ("10.0.0.1", 5))).payload
    assert rejected == {"ok": False, "error": "unknown_task"}


def test_task_limits_and_replay_are_enforced(ctx):
    from labmanager.services.listener_tasks import TaskDispatcher
    dispatcher = TaskDispatcher(ctx, lambda: {"agent_id": "PC1"})
    agent, _ = make_agent(ctx, task_dispatcher=dispatcher)
    too_large = {"schema_version": 1, "task": "telemetry.collect", "params": {},
                 "max_output_bytes": 0}
    assert decode(ctx, agent.handle(sealed(ctx, "TASK", payload=too_large)[2], ("10.0.0.1", 5))).payload["error"] == "invalid_output_limit"
    payload = {"schema_version": 1, "task": "telemetry.collect", "params": {}}
    _, _, data = sealed(ctx, "TASK", payload=payload)
    assert agent.handle(data, ("10.0.0.1", 5)) is not None
    assert agent.handle(data, ("10.0.0.1", 5)) is None


def test_task_dispatcher_records_accepted_started_completed_and_rejected(ctx):
    from labmanager.services.listener_tasks import TaskDispatcher
    seen = []
    dispatcher = TaskDispatcher(ctx, lambda: {"agent_id": "PC1"},
                                event_fn=lambda name, details: seen.append(name))
    good = {"schema_version": 1, "task": "telemetry.collect", "params": {}}
    assert dispatcher.dispatch(good)["ok"]
    assert seen == ["task.accepted", "task.started", "task.completed"]
    bad = {"schema_version": 1, "task": "not.registered", "params": {}}
    assert not dispatcher.dispatch(bad)["ok"]
    assert seen[-1] == "task.rejected"
    dispatcher.close()


def test_remote_operation_tasks_require_admin_signature_and_target(ctx, tmp_path):
    from labmanager.services.listener_tasks import TaskDispatcher
    ctx.identity.create_admin_keys("pw")
    dispatcher = TaskDispatcher(ctx, lambda: {"agent_id": "PC1"})
    agent, _ = make_agent(ctx, task_dispatcher=dispatcher)
    params = {"operation": "files.sort", "root": str(tmp_path), "kind": "rule",
              "mode": "move", "include_directories": False}
    payload = {"schema_version": 1, "task": "remote.operation.plan", "params": params,
               "max_runtime": 900, "max_output_bytes": 8000}
    unsigned = reply(ctx, agent, sealed(ctx, "TASK", payload=payload)[2])
    assert unsigned["error"] == "unsigned" and unsigned["denied"]
    wrong_target = reply(ctx, agent, signed(ctx, "TASK", to="OTHER-PC", **payload))
    assert wrong_target["error"] == "wrong_target" and wrong_target["denied"]
    names = [x["event"] for x in agent.events.recent()]
    assert "security.authentication_failed" in names and "security.wrong_target" in names
    assert any(x["event"] == "task.rejected" and x["details"].get("reason") == "unsigned"
               for x in agent.events.recent())
    dispatcher.close()


def test_remote_git_plan_is_https_only_and_endpoint_bound(ctx):
    from labmanager.services.listener_tasks import TaskDispatcher
    ctx.identity.create_admin_keys("pw")
    dispatcher = TaskDispatcher(ctx, lambda: {"agent_id": "PC1"})
    agent, _ = make_agent(ctx, task_dispatcher=dispatcher)
    base = {"schema_version": 1, "task": "remote.git.plan", "max_runtime": 900,
            "max_output_bytes": 8000}
    params = {"operation": "git.clone", "url": "ssh://git@example.com/org/repo.git", "name": "repo"}
    denied = reply(ctx, agent, sealed(ctx, "TASK", payload={**base, "params": params})[2])
    assert denied["error"] == "unsigned" and denied["denied"]
    rejected = dispatcher.dispatch({**base, "params": params})
    assert rejected["ok"] and not rejected["data"]["valid"]
    assert "HTTPS" in rejected["data"]["message"]
    accepted = dispatcher.dispatch({**base, "params": {
        "operation": "git.clone", "url": "https://example.com/org/repo.git", "name": "repo"}})
    assert accepted["ok"] and accepted["data"]["valid"]
    dispatcher.close()


def test_remote_settings_plan_is_allowlisted_and_revalidated(ctx):
    from labmanager.services.listener_tasks import TaskDispatcher
    ctx.identity.create_admin_keys("pw")
    dispatcher = TaskDispatcher(ctx, lambda: {"agent_id": "PC1"})
    base = {"schema_version": 1, "task": "remote.settings.plan", "max_runtime": 900,
            "max_output_bytes": 8000}
    unsafe = {"operation": "settings.update", "changes": {"BACKUP.default_sources": ["C:\\Users"]}}
    rejected = dispatcher.dispatch({**base, "params": unsafe})
    assert rejected["ok"] and not rejected["data"]["valid"]
    assert "not remotely editable" in rejected["data"]["message"]
    params = {"operation": "settings.update", "changes": {"LISTENER.port": 9099}}
    preview = dispatcher.dispatch({**base, "params": params})
    assert preview["ok"] and preview["data"]["valid"]
    plan_id = preview["data"]["plan_id"]
    result = dispatcher.dispatch({"schema_version": 1, "task": "remote.settings.execute",
                                  "params": {"plan_id": plan_id}, "max_runtime": 3600,
                                  "max_output_bytes": 8000})
    assert result["ok"] and result["data"]["operation_ok"]
    assert ctx.settings.current()["LISTENER"]["port"] == 9099
    again = dispatcher.dispatch({"schema_version": 1, "task": "remote.settings.execute",
                                 "params": {"plan_id": plan_id}, "max_runtime": 3600,
                                 "max_output_bytes": 8000})
    assert again["ok"] and not again["data"]["operation_ok"]
    dispatcher.close()


def test_remote_file_sort_requires_fresh_plan_and_executes_once(ctx, tmp_path):
    from labmanager.services.listener_tasks import TaskDispatcher
    from labmanager.services.discovery import NetworkService
    ctx.identity.create_admin_keys("pw")
    source = tmp_path / "remote-downloads"
    source.mkdir(); (source / "one.jpg").write_text("one")
    dispatcher = TaskDispatcher(ctx, lambda: {"agent_id": "PC1"})
    agent, _ = make_agent(ctx, task_dispatcher=dispatcher)
    sock = bind_udp(0, "127.0.0.1")
    port = sock.getsockname()[1]
    thread = threading.Thread(target=agent.serve, args=(sock,), daemon=True); thread.start()
    ctx.devices.save("127.0.0.1", "PC1", port, "ONLINE")
    service = NetworkService(ctx)
    params = {"operation": "files.sort", "root": str(source), "kind": "rule",
              "mode": "move", "include_directories": False}
    try:
        preview = service.run_remote_operation("127.0.0.1", "remote.operation.plan", params, "pw")
        assert preview.ok and preview.data["preview"]["count"] == 1
        plan_id = preview.data["plan_id"]
        (source / "late.pdf").write_text("added after the preview")
        stale = service.run_remote_operation("127.0.0.1", "remote.operation.execute",
                                             {"plan_id": plan_id}, "pw")
        assert not stale.ok and "changed after preview" in stale.message
        assert (source / "one.jpg").exists() and (source / "late.pdf").exists()

        fresh = service.run_remote_operation("127.0.0.1", "remote.operation.plan", params, "pw")
        assert fresh.ok and fresh.data["preview"]["count"] == 2
        done = service.run_remote_operation("127.0.0.1", "remote.operation.execute",
                                            {"plan_id": fresh.data["plan_id"]}, "pw")
        assert done.ok and (source / "Sorted" / "Images" / "one.jpg").exists()
        again = service.run_remote_operation("127.0.0.1", "remote.operation.execute",
                                             {"plan_id": fresh.data["plan_id"]}, "pw")
        assert not again.ok and "missing or expired" in again.message
    finally:
        agent.stop_event.set(); thread.join(3); sock.close()


def test_remote_plan_expires_and_async_task_keeps_agent_responsive(ctx, tmp_path):
    from dataclasses import replace
    from labmanager.services.listener_tasks import TaskDispatcher
    ctx.identity.create_admin_keys("pw")
    dispatcher = TaskDispatcher(ctx, lambda: {"agent_id": "PC1"})
    spec = dispatcher._tasks["remote.operation.plan"]
    def slow_handler(params):
        time.sleep(0.15)
        return {"valid": True}
    dispatcher._tasks["remote.operation.plan"] = replace(spec, handler=slow_handler)
    agent, _ = make_agent(ctx, task_dispatcher=dispatcher)
    payload = {"schema_version": 1, "task": "remote.operation.plan", "params": {
        "operation": "files.sort", "root": str(tmp_path), "kind": "rule",
        "mode": "move", "include_directories": False}, "max_runtime": 900, "max_output_bytes": 8000}
    accepted = reply(ctx, agent, signed(ctx, "TASK", **payload))
    assert accepted["task_status"] == "running"
    assert reply(ctx, agent, sealed(ctx, "PING")[2])["pong"]
    deadline = time.monotonic() + 2
    status = dispatcher.status(accepted["task_id"])
    while status["task_status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.02); status = dispatcher.status(accepted["task_id"])
    assert status["task_status"] == "done" and status["task_result"]["ok"]

    real = TaskDispatcher(ctx, lambda: {})
    plan = real.dispatch({"schema_version": 1, "task": "remote.operation.plan", "params": {
        "operation": "files.sort", "root": str(tmp_path), "kind": "rule",
        "mode": "move", "include_directories": False}})
    plan_id = plan["data"]["plan_id"]
    real._plans[plan_id].expires_at = time.monotonic() - 1
    expired = real.dispatch({"schema_version": 1, "task": "remote.operation.execute",
                             "params": {"plan_id": plan_id}})
    assert not expired["data"]["operation_ok"] and "expired" in expired["data"]["message"]
    dispatcher.close(); real.close()


# ---- SEC-005: replay / staleness ------------------------------------------------
def test_replay_rejected(ctx):
    agent, _ = make_agent(ctx)
    _, _, data = sealed(ctx, "PING")
    assert agent.handle(data, ("10.0.0.1", 5)) is not None
    assert agent.handle(data, ("10.0.0.1", 5)) is None


def test_stale_timestamp_rejected(ctx):
    agent, _ = make_agent(ctx)
    _, _, data = sealed(ctx, "PING", ts=time.time() - 3600)
    assert agent.handle(data, ("10.0.0.1", 5)) is None


def test_unknown_version_and_type(ctx):
    ch = SecureChannel(ctx.identity.fernet)
    for patch in ({"v": 3}, {"type": "weird"}):
        d = Envelope(TYPE_REQUEST, "PING", "c").to_dict(); d.update(patch)
        data = WIRE_PREFIX + ctx.identity.fernet().encrypt(json.dumps(d).encode())
        with pytest.raises(ProtocolError):
            ch.open(data)


def test_unknown_command_answered_with_error(ctx):
    agent, _ = make_agent(ctx)
    _, _, data = sealed(ctx, "FORMAT_C")
    assert decode(ctx, agent.handle(data, ("10.0.0.1", 5))).payload["error"] == "unknown_command"


def test_rate_limit(ctx):
    agent, _ = make_agent(ctx)
    answered = sum(1 for _ in range(60) if agent.handle(sealed(ctx, "PING")[2], ("10.0.0.7", 1)))
    assert answered == 30


# ---- SEC-004/006: dangerous commands --------------------------------------------------
def signed(ctx, cmd, to="PC1", pw="pw", **payload):
    env = Envelope(TYPE_REQUEST, cmd, "console", payload=payload, to=to)
    env.sig = ctx.identity.sign(env.signing_bytes(), pw)
    return SecureChannel(ctx.identity.fernet).seal(env)


def reply(ctx, agent, data):
    return decode(ctx, agent.handle(data, ("10.0.0.1", 5))).payload


def test_dangerous_rejected_by_default(ctx):
    agent, fake = make_agent(ctx)
    assert reply(ctx, agent, sealed(ctx, "SHUTDOWN")[2])["error"] == "no_admin_key"
    ctx.identity.create_admin_keys("pw")
    assert reply(ctx, agent, sealed(ctx, "SHUTDOWN")[2])["error"] == "unsigned"
    assert fake.calls == []


def test_signed_flow_and_window(ctx):
    ctx.identity.create_admin_keys("pw")
    now = [time.time()]
    agent, fake = make_agent(ctx, clock=lambda: now[0])
    assert reply(ctx, agent, signed(ctx, "SHUTDOWN"))["error"] == "window_closed"
    assert reply(ctx, agent, signed(ctx, "ENABLE_REMOTE", minutes=1))["enabled"]
    assert reply(ctx, agent, signed(ctx, "SHUTDOWN"))["accepted"] and fake.calls == ["shutdown"]
    now[0] += 120                                          # window (1 min) expires
    assert reply(ctx, agent, signed(ctx, "RESTART"))["error"] == "window_closed"


def test_wrong_target_and_forged_signature(ctx, tmp_path):
    ctx.identity.create_admin_keys("pw")
    agent, fake = make_agent(ctx)
    reply(ctx, agent, signed(ctx, "ENABLE_REMOTE"))
    assert reply(ctx, agent, signed(ctx, "SHUTDOWN", to="OTHER-PC"))["error"] == "wrong_target"
    attacker = IdentityStore(tmp_path / "atk.json", PlainProtector()); attacker.create("x", "a", "b")
    attacker.create_admin_keys("x")
    env = Envelope(TYPE_REQUEST, "SHUTDOWN", "console", to="PC1")
    env.sig = attacker.sign(env.signing_bytes(), "x")
    assert reply(ctx, agent, SecureChannel(ctx.identity.fernet).seal(env))["error"] == "bad_signature"
    assert fake.calls == []


def test_wrong_admin_password_cannot_sign(ctx):
    from labmanager.identity import IdentityError
    ctx.identity.create_admin_keys("pw")
    with pytest.raises(IdentityError):
        ctx.identity.sign(b"x", "nope")


def test_replayed_signed_command_rejected(ctx):
    ctx.identity.create_admin_keys("pw")
    agent, fake = make_agent(ctx)
    reply(ctx, agent, signed(ctx, "ENABLE_REMOTE"))
    cmd = signed(ctx, "SHUTDOWN")
    assert agent.handle(cmd, ("10.0.0.1", 5)) is not None
    assert agent.handle(cmd, ("10.0.0.1", 5)) is None
    assert fake.calls == ["shutdown"]


def test_kill_stops_loop_gracefully(ctx):
    ctx.identity.create_admin_keys("pw")
    agent, _ = make_agent(ctx)
    reply(ctx, agent, signed(ctx, "ENABLE_REMOTE"))
    reply(ctx, agent, signed(ctx, "KILL"))
    assert agent.stop_event.is_set()


def test_message_popup(ctx):
    agent, fake = make_agent(ctx)
    ch, env, data = sealed(ctx, "MESSAGE", type=TYPE_MESSAGE, payload={"text": "hello\x07 class"})
    assert decode(ctx, agent.handle(data, ("10.0.0.1", 1))).payload["delivered"]
    assert fake.calls == [("popup", "hello class")]


# ---- real sockets: the loop survives garbage and clients get answers -------------------------
def test_end_to_end_over_udp(ctx):
    agent, _ = make_agent(ctx)
    sock = bind_udp(0, "127.0.0.1")
    port = sock.getsockname()[1]
    t = threading.Thread(target=agent.serve, args=(sock,), daemon=True); t.start()
    try:
        g = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for junk in (b"x", b"LAB2:zzz", b"\x00" * 3000):
            g.sendto(junk, ("127.0.0.1", port))
        c = AgentClient(ctx.identity)
        assert c.request("127.0.0.1", port, "PING").payload["pong"]
        res = c.request_many([("127.0.0.1", port), ("127.0.0.1", port + 1)], "PING", timeout=1.0, retries=0)
        assert res[("127.0.0.1", port)].ok and res[("127.0.0.1", port + 1)].error == "no response"
    finally:
        agent.stop_event.set(); t.join(3)


def test_client_without_key_raises(tmp_path):
    store = IdentityStore(tmp_path / "e.json", PlainProtector())
    with pytest.raises(NoKeyError):
        AgentClient(store).request("127.0.0.1", 9, "PING")


def test_identity_secrets_not_plaintext_and_legacy_migration(tmp_path):
    p = tmp_path / "lab_secret.json"
    p.write_text(json.dumps({"school_name": "S", "lab_name": "L", "bench": "1", "log_path": None,
                             "secret_key": "SECRET-LEGACY-KEY", "password_hash": "a$b", "created_at": "", "last_modified": ""}))
    class Rot:  # visibly "encrypting" protector so we can check the file contents
        name = "rot"
        def protect(self, d): return d[::-1]
        def unprotect(self, d): return d[::-1]
    from labmanager import identity
    identity._PROTECTORS["rot"] = Rot
    st = IdentityStore(p, Rot())
    assert st.load().secret_key == "SECRET-LEGACY-KEY"
    assert "SECRET-LEGACY-KEY" not in p.read_text()
    assert st.legacy_backup.exists() and st.delete_legacy_backup()
    assert st.load().secret_key == "SECRET-LEGACY-KEY"


def test_password_hash_legacy_compat():
    import hashlib
    from labmanager.identity import verify_password, hash_password
    salt = b"0123456789abcdef"
    legacy = salt.hex() + "$" + hashlib.pbkdf2_hmac("sha256", b"pw", salt, 100_000).hex()
    assert verify_password("pw", legacy) and not verify_password("no", legacy)
    assert verify_password("pw", hash_password("pw", 1000))


def test_key_bundle_roundtrip(ctx, tmp_path):
    ctx.identity.create_admin_keys("pw")
    out = ctx.identity.export_key_bundle(tmp_path / "usb")
    other = IdentityStore(tmp_path / "o.json", PlainProtector()); other.create("p", "a", "b")
    other.import_key(out.parent)
    assert other.load().secret_key == ctx.identity.load().secret_key
    assert other.admin_public_key() == ctx.identity.admin_public_key()
    assert not other.load().admin_private_key       # the endpoint never receives the private half
