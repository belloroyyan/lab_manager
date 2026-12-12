"""Console-side network client: send requests, collect authenticated replies.

Old design: broadcast "LAB|INFO", then `time.sleep()` and hope the local
listener had appended answers to a file.  New design: the SAME socket that
sends the request receives the reply (UDP replies go back to the sender's
address), matched by request id.  No background listener is needed on the
console, no files are involved, and every answer is authenticated (FUNC-003,
FUNC-004).
"""
from __future__ import annotations

import select
import socket
import time
from dataclasses import dataclass, field

from .identity import IdentityError, IdentityStore
from .logs import get_logger
from .protocol import (Envelope, MAX_DATAGRAM, NoKeyError, ProtocolError, SecureChannel,
                       TYPE_MESSAGE, TYPE_REQUEST, TYPE_RESPONSE)

log = get_logger("Transport")
Target = tuple[str, int]


@dataclass
class Reply:
    ok: bool
    error: str = ""
    payload: dict = field(default_factory=dict)

    @property
    def denied(self) -> bool:
        return not self.ok and bool(self.payload.get("denied"))


def _sender_name() -> str:
    return (socket.gethostname() or "console")[:64]


class AgentClient:
    def __init__(self, identity: IdentityStore, max_skew: float = 300.0, clock=time.time):
        self.identity = identity
        self.channel = SecureChannel(identity.fernet, max_skew=max_skew, clock=clock)
        self.clock = clock

    def has_key(self) -> bool:
        return self.identity.fernet() is not None

    def request_many(self, targets: list[Target], cmd: str, payload: dict | None = None,
                     timeout: float = 5.0, retries: int = 1, *, message: bool = False,
                     agent_ids: dict[Target, str] | None = None, admin_password: str | None = None,
                     ) -> dict[Target, Reply]:
        """Send `cmd` to every target and wait up to `timeout` seconds for replies.

        `retries` re-sends to targets that have not answered yet (UDP can drop
        packets).  A fresh envelope (new id/nonce) is used for every attempt, so
        the agent's replay protection never mistakes a retry for an attack.
        """
        if not self.has_key():
            raise NoKeyError("no secret key is configured")
        if not targets:
            return {}
        results: dict[Target, Reply] = {}
        pending_ids: dict[str, Target] = {}
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("", 0))
            attempts = max(1, retries + 1)
            window = timeout / attempts
            for _ in range(attempts):
                for t in targets:
                    if t in results:
                        continue
                    env = Envelope(TYPE_MESSAGE if message else TYPE_REQUEST, cmd, _sender_name(),
                                   payload=dict(payload or {}), ts=self.clock())
                    if admin_password is not None:
                        env.to = (agent_ids or {}).get(t)
                        if not env.to:
                            results[t] = Reply(False, "unknown agent name: scan first")
                            continue
                        env.sig = self.identity.sign(env.signing_bytes(), admin_password)
                    try:
                        sock.sendto(self.channel.seal(env), t)
                        pending_ids[env.id] = t
                    except OSError as exc:
                        results[t] = Reply(False, f"send failed: {exc}")
                self._collect(sock, pending_ids, results, window)
                if all(t in results for t in targets):
                    break
        finally:
            sock.close()
        for t in targets:
            results.setdefault(t, Reply(False, "no response"))
        return results

    def _collect(self, sock, pending_ids, results, window: float) -> None:
        deadline = time.monotonic() + window
        while time.monotonic() < deadline:
            if all(t in results for t in pending_ids.values()):
                return
            ready, _, _ = select.select([sock], [], [], max(0.0, deadline - time.monotonic()))
            if not ready:
                return
            try:
                data, addr = sock.recvfrom(MAX_DATAGRAM + 1)
            except OSError:  # e.g. Windows ICMP "port unreachable" surfaces as ConnectionReset
                continue
            try:
                env = self.channel.open(data)
            except ProtocolError as exc:
                log.warning("Ignored reply from %s (%s)", addr[0], exc.code)
                continue
            target = pending_ids.get(env.reply_to or "")
            if env.type != TYPE_RESPONSE or target is None or target[0] != addr[0]:
                continue  # not an answer to something we asked / wrong source
            ok = bool(env.payload.get("ok", False))
            results[target] = Reply(ok, "" if ok else str(env.payload.get("error", "rejected")), env.payload)

    def request(self, ip: str, port: int, cmd: str, payload: dict | None = None, timeout: float = 5.0,
                **kw) -> Reply:
        return self.request_many([(ip, port)], cmd, payload, timeout, **kw)[(ip, port)]

    def capabilities(self, ip: str, port: int, timeout: float = 5.0) -> Reply:
        """Return the fixed capabilities advertised by one listener."""
        return self.request(ip, port, "CAPABILITIES", timeout=timeout, retries=0)

    def request_task(self, ip: str, port: int, task: str, params: dict | None = None,
                     timeout: float = 5.0, max_runtime: float = 30.0,
                     max_output_bytes: int = 8_000, *, admin_password: str | None = None,
                     agent_id: str | None = None) -> Reply:
        """Request one fixed registry task; mutations need an endpoint-bound admin signature."""
        payload = {"schema_version": 1, "task": task, "params": dict(params or {}),
                   "max_runtime": max_runtime, "max_output_bytes": max_output_bytes}
        target = (ip, port)
        deadline = time.monotonic() + timeout
        first = self.request(ip, port, "TASK", payload, timeout=min(5.0, timeout), retries=0,
                             admin_password=admin_password,
                             agent_ids={target: agent_id} if agent_id else None)
        job_id = first.payload.get("task_id") if first.ok else None
        if not job_id:
            return first
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            status = self.request(ip, port, "TASK_STATUS", {"task_id": job_id},
                                  timeout=min(3.0, max(0.2, remaining)), retries=0)
            state = status.payload.get("task_status") if status.ok else None
            if state == "done":
                result = status.payload.get("task_result")
                if not isinstance(result, dict):
                    return Reply(False, "invalid_task_result")
                ok = bool(result.get("ok"))
                return Reply(ok, "" if ok else str(result.get("error", "task_failed")), result)
            if state == "missing":
                return Reply(False, "task_status_expired")
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        return Reply(False, "task_timeout")
