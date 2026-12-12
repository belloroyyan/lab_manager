"""LAN discovery and messaging (FUNC-002, FUNC-003, FUNC-004).

  * Ports come from ONE place: `port_config(settings)`.
  * "Is an agent there?" is answered by an authenticated PING -> PONG, not by
    UDP `connect_ex()` (which succeeds for any address, so every device looked
    "online").
  * Messages go through the shared encrypted channel and are acknowledged.
"""
from __future__ import annotations

import ipaddress
import math
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

from .. import sysutil
from ..context import AppContext
from ..identity import IdentityError
from ..logs import get_logger
from ..protocol import NoKeyError
from ..results import OpResult, Reporter
from ..settings import coerce_like, port_config, SettingsValidationError
from ..transport import AgentClient
from .netutil import local_ip
from .procs import run_capture

log = get_logger("NetworkHandler")
LISTENER_TASKS = {"telemetry.collect", "inventory.software"}
REMOTE_OPERATION_TASKS = {"remote.operation.plan", "remote.operation.execute",
                          "remote.git.plan", "remote.git.execute",
                          "remote.settings.plan", "remote.settings.execute"}
REMOTE_TASK_LIMITS = {
    "remote.operation.plan": (900.0, 900.0),
    "remote.operation.execute": (3600.0, 3600.0),
    "remote.git.plan": (900.0, 900.0),
    "remote.git.execute": (3600.0, 3600.0),
    "remote.settings.plan": (900.0, 900.0),
    "remote.settings.execute": (3600.0, 3600.0),
}


def is_lan_address(ip: str) -> bool:
    """Only private/loopback/link-local addresses may be targeted (never the internet)."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.version == 4 and (a.is_private or a.is_loopback or a.is_link_local)


def ping_command(ip: str, timeout_ms: int) -> list[str]:
    if sysutil.IS_WINDOWS:
        return ["ping", "-n", "1", "-w", str(timeout_ms), ip]          # milliseconds
    return ["ping", "-c", "1", "-W", str(max(1, math.ceil(timeout_ms / 1000))), ip]  # seconds


class NetworkService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    # -- primitives ----------------------------------------------------------
    def ping(self, ip: str) -> bool:
        ms = self.ctx.settings.current()["NETWORK"]["ping_timeout"]
        return run_capture(ping_command(ip, ms), timeout=ms / 1000 + 4).ok

    @staticmethod
    def hostname(ip: str) -> str:
        try:
            return socket.gethostbyaddr(ip)[0]
        except (socket.herror, socket.gaierror, OSError):
            pass
        if sysutil.IS_WINDOWS:
            r = run_capture(["nbtstat", "-A", ip], timeout=6)
            for line in r.stdout.splitlines():
                if "<00>" in line and "GROUP" not in line:
                    return line.split()[0].strip()
        return "Unknown Device"

    def client(self) -> AgentClient:
        s = self.ctx.settings.current()
        return AgentClient(self.ctx.identity, max_skew=float(s["SECURITY"]["max_clock_skew_seconds"]))

    def probe_agent(self, ip: str, client: AgentClient | None = None) -> tuple[int, str] | None:
        """Authenticated PING on every candidate port at once.  Returns (port, agent_id) or None."""
        client = client or self.client()
        ports = port_config(self.ctx.settings.current()).candidates()
        replies = client.request_many([(ip, p) for p in ports], "PING", timeout=1.5, retries=1)
        for (_, port), r in sorted(replies.items(), key=lambda kv: kv[0][1]):
            if r.ok and r.payload.get("pong"):
                return port, str(r.payload.get("agent_id", ""))
        return None

    # -- scanning --------------------------------------------------------------
    def scan(self, reporter: Reporter, probe_agents: bool = True) -> OpResult:
        my_ip = local_ip()
        if not my_ip:
            return OpResult.failure("Could not determine this PC's network address. Are you connected to a LAN?")
        base = ".".join(my_ip.split(".")[:-1])
        reporter.log(f"Your IP: {my_ip}. Scanning {base}.1 - {base}.254 ...")
        ips = [f"{base}.{i}" for i in range(1, 255)]
        alive: list[str] = []
        with ThreadPoolExecutor(max_workers=50) as pool:
            futures = {pool.submit(self.ping, ip): ip for ip in ips}
            for n, fut in enumerate(as_completed(futures), 1):
                if reporter.cancelled:
                    pool.shutdown(wait=False, cancel_futures=True)
                    return OpResult.failure("Scan cancelled.")
                if fut.result():
                    alive.append(futures[fut])
                reporter.progress(n, len(ips), "pinging")
        alive.sort(key=lambda ip: int(ip.split(".")[-1]))
        can_probe = probe_agents and self.ctx.identity.has_key()
        if probe_agents and not can_probe:
            reporter.log("No secret key configured: devices are listed but agents were not checked.", "warning")
        client = self.client() if can_probe else None
        hosts: list[dict] = []
        with ThreadPoolExecutor(max_workers=16) as pool:
            names = {ip: pool.submit(self.hostname, ip) for ip in alive}
            probes = {ip: pool.submit(self.probe_agent, ip, client) for ip in alive} if can_probe else {}
            for n, ip in enumerate(alive, 1):
                name = names[ip].result()
                probe = probes[ip].result() if ip in probes else None
                port, agent_id = probe if probe else (None, "")
                status = "ONLINE" if probe else ("NO_AGENT" if can_probe else "ONLINE")
                shown = agent_id or (name if name != "Unknown Device" else f"Device-{ip.split('.')[-1]}")
                self.ctx.devices.save(ip, shown, port, status)
                hosts.append({"ip": ip, "hostname": shown, "port": port, "status": status,
                              "agent": bool(probe), "is_self": ip == my_ip})
                reporter.log(f"{ip:<15} {shown:<24} {'agent on port ' + str(port) if port else status}")
                reporter.progress(n, len(alive), "identifying")
        return OpResult.success(f"{len(hosts)} device(s) active, {sum(h['agent'] for h in hosts)} with an agent.",
                                my_ip=my_ip, hosts=hosts)

    # -- messaging -----------------------------------------------------------------
    def _targets_for(self, ips: list[str]) -> tuple[list[tuple[str, int]], list[str]]:
        default_port = port_config(self.ctx.settings.current()).listener_port
        targets, rejected = [], []
        for ip in ips:
            if not is_lan_address(ip):
                rejected.append(ip)
                continue
            dev = self.ctx.devices.get(ip)
            targets.append((ip, (dev or {}).get("port") or default_port))
        return targets, rejected

    def send_message(self, ips: list[str], text: str, reporter: Reporter | None = None) -> OpResult:
        text = text.strip()
        if not text:
            return OpResult.failure("Message is empty.")
        if len(text) > 2000:
            return OpResult.failure("Message is too long (2000 characters maximum).")
        targets, rejected = self._targets_for(ips)
        if not targets:
            return OpResult.failure("No valid LAN addresses to send to." + (f" Rejected: {', '.join(rejected)}" if rejected else ""))
        try:
            replies = self.client().request_many(targets, "MESSAGE", {"text": text}, timeout=4.0,
                                                 retries=1, message=True)
        except NoKeyError:
            return OpResult.failure("No secret key configured. Generate or import one (I/O > Keys).")
        delivered = {ip: r.ok for (ip, _), r in replies.items()}
        for (ip, _), r in replies.items():
            if reporter:
                reporter.log(f"{ip}: {'delivered' if r.ok else r.error}", "info" if r.ok else "warning")
        n = sum(delivered.values())
        res = OpResult(n > 0, f"Delivered to {n} of {len(targets)} device(s).",
                       {"results": {ip: ("delivered" if ok else replies[(ip, p)].error)
                                    for (ip, p), ok in zip(replies.keys(), delivered.values())}})
        if rejected:
            res.warnings.append("Skipped non-LAN addresses: " + ", ".join(rejected))
        return res

    def run_listener_task(self, ips: list[str], task: str, reporter: Reporter | None = None) -> OpResult:
        """Run one fixed, read-only listener task on selected known LAN agents."""
        if task not in LISTENER_TASKS:
            return OpResult.failure("That listener task is not available from the web UI.")
        targets, rejected = self._targets_for(ips)
        if not targets:
            return OpResult.failure("No valid LAN addresses were selected.")
        try:
            replies = self.client().request_many(
                targets, "TASK", {"schema_version": 1, "task": task, "params": {},
                                  "max_runtime": 30, "max_output_bytes": 8000},
                timeout=35.0, retries=0)
        except NoKeyError:
            return OpResult.failure("No secret key configured. Generate or import one (I/O > Keys).")
        results = {}
        for (ip, _), reply in replies.items():
            results[ip] = {"ok": reply.ok, "error": reply.error,
                           "data": reply.payload.get("data", {}) if reply.ok else {}}
            if reporter:
                reporter.log(f"{ip}: {'completed' if reply.ok else reply.error}",
                             "info" if reply.ok else "warning")
        res = OpResult(any(v["ok"] for v in results.values()),
                       f"{task}: completed on {sum(v['ok'] for v in results.values())} of {len(results)} device(s).",
                       {"task": task, "results": results})
        if rejected:
            res.warnings.append("Skipped non-LAN addresses: " + ", ".join(rejected))
        return res

    def run_remote_operation(self, ip: str, task: str, params: dict,
                             admin_password: str, reporter: Reporter | None = None) -> OpResult:
        """Run only the signed preview/execute tasks on one previously scanned LAN agent."""
        if task not in REMOTE_OPERATION_TASKS:
            return OpResult.failure("That remote operation task is not available.")
        if not is_lan_address(str(ip)):
            return OpResult.failure("Remote operations are limited to private LAN agent addresses.")
        known = self.ctx.devices.get(str(ip))
        if not known or not known.get("port"):
            return OpResult.failure("Scan the network first and select a known agent device.")
        if not isinstance(admin_password, str) or not admin_password:
            return OpResult.failure("Enter the administrator signing-key password.")
        client = self.client()
        if not client.has_key():
            return OpResult.failure("No secret key configured. Generate or import one (I/O > Keys).")
        port = int(known["port"])
        target = (str(ip), port)
        try:
            ping = client.request(str(ip), port, "PING", timeout=3.0, retries=0)
            if not ping.ok or not ping.payload.get("pong"):
                return OpResult.failure("The selected agent did not answer its authenticated identity check.")
            agent_id = str(ping.payload.get("agent_id", ""))
            if not agent_id or agent_id != str(known.get("hostname", "")):
                return OpResult.failure("The endpoint identity changed. Scan the network again before proceeding.")
            runtime, timeout = REMOTE_TASK_LIMITS[task]
            reply = client.request_task(str(ip), port, task, params, timeout=timeout + 5,
                                        max_runtime=runtime, max_output_bytes=8_000,
                                        admin_password=admin_password, agent_id=agent_id)
        except (NoKeyError, IdentityError) as exc:
            return OpResult.failure(str(exc) or "Could not sign the endpoint request.")
        except (OSError, ValueError) as exc:
            return OpResult.failure(f"Could not contact the selected agent: {exc}")
        if not reply.ok:
            return OpResult.failure(f"Endpoint rejected the signed request: {reply.error}",
                                    denied=reply.denied)
        data = reply.payload.get("data", {})
        if not isinstance(data, dict):
            return OpResult.failure("Endpoint returned an invalid operation response.")
        if task in {"remote.operation.plan", "remote.git.plan", "remote.settings.plan"}:
            if not data.get("valid"):
                return OpResult.failure(str(data.get("message", "Endpoint could not create a preview.")))
            if reporter:
                reporter.log(f"Preview created on {agent_id}; expires in {data.get('expires_in_seconds', 0)} seconds.")
            return OpResult.success("Endpoint preview ready.", agent_id=agent_id,
                                    operation=data.get("operation"), plan_id=data.get("plan_id"),
                                    expires_in_seconds=data.get("expires_in_seconds"),
                                    preview=data.get("preview", {}))
        operation_ok = bool(data.get("operation_ok"))
        message = str(data.get("message", "Remote operation finished."))
        if reporter:
            reporter.log(f"{agent_id}: {message}", "info" if operation_ok else "warning")
        return OpResult(operation_ok, message,
                        {"agent_id": agent_id, "result": data.get("result_data", {})},
                        list(data.get("warnings", [])))

    def collect_events(self, reporter: Reporter | None = None) -> OpResult:
        """Pull pending agent events; cursors advance only after local persistence."""
        targets = [(d["ip"], int(d["port"])) for d in self.ctx.devices.all()
                   if d.get("ip") and d.get("port") and is_lan_address(str(d["ip"]))]
        if not targets:
            return OpResult.failure("No known agent devices. Scan the network first.")
        client = self.client()
        if not client.has_key():
            return OpResult.failure("No secret key configured. Generate or import one (I/O > Keys).")
        imported, unreachable = 0, 0
        errors = {}
        def fetch(target):
            ip, port = target
            return target, client.request(ip, port, "EVENTS",
                                         {"after_seq": self.ctx.events.cursor(ip), "limit": 25},
                                         timeout=3.0, retries=0)
        with ThreadPoolExecutor(max_workers=min(20, len(targets))) as pool:
            futures = [pool.submit(fetch, t) for t in targets]
            for future in as_completed(futures):
                (ip, _), reply = future.result()
                if not reply.ok:
                    unreachable += 1
                    if reply.error != "no response":
                        errors[ip] = reply.error
                    continue
                rows = reply.payload.get("events", [])
                n = self.ctx.events.ingest_remote(ip, str(reply.payload.get("agent_id", "unknown")), rows)
                imported += n
                if reporter:
                    reporter.log(f"{ip}: {n} new event(s) collected")
        return OpResult(True, f"Collected {imported} new event(s) from {len(targets) - unreachable} agent(s).",
                        {"imported": imported, "agents": len(targets), "unreachable": unreachable, "errors": errors})

    def broadcast_to_known_agents(self, text: str, reporter: Reporter) -> OpResult:
        """'All devices': scan, then message every device that has a verified agent."""
        scan = self.scan(reporter)
        if not scan.ok:
            return scan
        ips = [h["ip"] for h in scan.data["hosts"] if h["agent"]]
        if not ips:
            return OpResult.failure("No devices with a Lab Manager agent were found.")
        return self.send_message(ips, text, reporter)

    # -- configuration ----------------------------------------------------------------
    def change_port(self, new_port: int | str) -> OpResult:
        try:
            self.ctx.settings.set_path("LISTENER.port", new_port)
        except SettingsValidationError as exc:
            return OpResult.failure("; ".join(exc.problems))
        return OpResult.success(f"Listening port changed to {new_port}. Restart the listener and "
                                f"re-run Listener setup to open the firewall for the new port.")

    def saved_devices(self) -> list[dict]:
        return self.ctx.devices.all()
