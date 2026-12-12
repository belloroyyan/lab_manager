"""The endpoint agent: receives authenticated requests and answers them.

SEC-001  Every datagram is handled inside try/except.  Bad packets are logged
         (source + reason only) and dropped; the receive loop never dies.
SEC-002  Only well-formed v2 envelopes are processed; commands are chosen by
         the envelope's `type`/`cmd`, never by guessing from text.
SEC-004  Admin commands need an Ed25519 signature that the *endpoint can check
         but cannot forge* (it only holds the public key).
SEC-005  Replay cache + timestamp window (see protocol.py).
SEC-006  The dangerous-command window is bound to the key that opened it, each
         signed command names its target machine, and every command id works once.
FUNC-004 Replies are always sealed with the shared key; no plaintext path.
"""
from __future__ import annotations

import math
import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable, Protocol

from .. import __version__, sysutil
from ..identity import IdentityStore, fingerprint, verify_signature
from ..logs import get_logger
from ..protocol import (ADMIN_COMMANDS, DANGEROUS_COMMANDS, Envelope, MAX_DATAGRAM, NoKeyError,
                        ProtocolError, RateLimiter, ReplayCache, SecureChannel, SAFE_COMMANDS,
                        TYPE_MESSAGE, TYPE_REQUEST, TYPE_RESPONSE)
from .procs import run_capture
from .listener_tasks import TaskDispatcher
from .events import EventStore, removable_drives

log = get_logger("Listener")
MAX_REMOTE_MINUTES = 60
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class Actions(Protocol):
    """What the agent can DO to this machine.  Replaceable in tests."""
    def shutdown(self) -> bool: ...
    def restart(self) -> bool: ...
    def logout(self) -> bool: ...
    def abort(self) -> bool: ...
    def popup(self, sender: str, text: str) -> None: ...


class SystemActions:
    def _shutdown(self, *args: str) -> bool:
        if not sysutil.IS_WINDOWS:
            log.warning("Power commands are only implemented for Windows")
            return False
        return run_capture(["shutdown", *args], timeout=15).ok

    def shutdown(self) -> bool:
        return self._shutdown("/s", "/t", "30")

    def restart(self) -> bool:
        return self._shutdown("/r", "/t", "30")

    def logout(self) -> bool:
        return self._shutdown("/l")

    def abort(self) -> bool:
        return self._shutdown("/a")

    def popup(self, sender: str, text: str) -> None:
        """Show a message box WITHOUT blocking the receive loop."""
        def _show() -> None:
            try:
                from tkinter import Tk, messagebox
                root = Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                messagebox.showinfo("LAB MANAGER MESSAGE", f"From: {sender}\n\n{text}", parent=root)
                root.destroy()
            except Exception as exc:  # no display, tkinter missing, ...
                log.warning("Could not show popup: %s", exc)
        threading.Thread(target=_show, daemon=True, name="popup").start()


@dataclass
class _Window:
    expires: float
    signer: str


class Agent:
    def __init__(self, identity: IdentityStore, telemetry_fn: Callable[[], dict],
                 actions: Actions | None = None, *, agent_id: str | None = None,
                 max_skew: float = 300.0, clock: Callable[[], float] = time.time,
                 stop_event: threading.Event | None = None,
                 task_dispatcher: TaskDispatcher | None = None,
                 event_store: EventStore | None = None):
        self.identity = identity
        self.telemetry_fn = telemetry_fn
        self.actions = actions or SystemActions()
        self.agent_id = agent_id or socket.gethostname()
        self.clock = clock
        self.stop_event = stop_event or threading.Event()
        self.task_dispatcher = task_dispatcher
        self.events = event_store or EventStore(agent_id=self.agent_id)
        self.channel = SecureChannel(identity.fernet, max_skew=max_skew, clock=clock,
                                     replay=ReplayCache(ttl=2 * max_skew + 60, clock=clock))
        self.limiter = RateLimiter(clock=clock)
        self._window: _Window | None = None

    # -- the one entry point for packets ---------------------------------
    def handle(self, data: bytes, addr: tuple) -> bytes | None:
        """Process one datagram and return the reply datagram (or None)."""
        src = addr[0]
        if not self.limiter.allow(src):
            log.warning("Rate limit hit by %s; packet dropped", src)
            self.events.emit("security.rate_limited", {"source_ip": src})
            return None
        try:
            env = self.channel.open(data, check_replay=True)
        except NoKeyError:
            log.error("Packet from %s ignored: this agent has no secret key", src)
            self.events.emit("security.authentication_failed", {"source_ip": src, "reason": "nokey"})
            return None
        except ProtocolError as exc:
            # Log WHY, but never the content, and never answer an unauthenticated sender.
            log.warning("Rejected packet from %s: %s", src, exc.code)
            if exc.code == "replay":
                self.events.emit("security.replay_attempt", {"source_ip": src, "reason": exc.code})
            elif exc.code in {"decrypt", "stale", "malformed", "version", "type"}:
                self.events.emit("security.authentication_failed", {"source_ip": src, "reason": exc.code})
            return None
        if env.type == TYPE_MESSAGE:
            return self._on_message(env, src)
        if env.type == TYPE_REQUEST:
            return self._on_request(env, src)
        log.info("Ignored unexpected %s from %s", env.type, src)
        return None

    # -- handlers --------------------------------------------------------
    def _reply(self, req: Envelope, ok: bool = True, **payload) -> bytes:
        body = {"ok": ok, **payload}
        return self.channel.seal(Envelope(TYPE_RESPONSE, req.cmd, self.agent_id, payload=body,
                                          reply_to=req.id, ts=self.clock()))

    def _on_message(self, env: Envelope, src: str) -> bytes:
        text = _CTRL.sub("", str(env.payload.get("text", "")))[:2000]
        log.info("Message from %s (%d chars)", src, len(text))
        self.actions.popup(f"{env.sender} ({src})", text)
        return self._reply(env, delivered=True)

    def _on_request(self, env: Envelope, src: str) -> bytes:
        cmd = env.cmd
        if cmd == "PING":
            return self._reply(env, pong=True, agent_id=self.agent_id, version=__version__)
        if cmd == "INFO":
            log.info("Authenticated INFO request from %s", src)
            return self._reply(env, telemetry=self.telemetry_fn())
        if cmd == "CAPABILITIES":
            tasks = self.task_dispatcher.capabilities() if self.task_dispatcher else []
            return self._reply(env, protocol=2, capabilities=tasks)
        if cmd == "EVENTS":
            after_seq = env.payload.get("after_seq", 0)
            limit = env.payload.get("limit", 20)
            if isinstance(after_seq, bool) or not isinstance(after_seq, int) or after_seq < 0:
                return self._reply(env, ok=False, error="invalid_event_cursor")
            if isinstance(limit, bool) or not isinstance(limit, int):
                return self._reply(env, ok=False, error="invalid_event_limit")
            return self._reply(env, agent_id=self.agent_id,
                               events=self.events.pending(after_seq, max(1, min(limit, 25))))
        if cmd == "TASK_STATUS":
            job_id = env.payload.get("task_id") if isinstance(env.payload, dict) else None
            if not self.task_dispatcher:
                return self._reply(env, ok=False, error="tasks_unavailable")
            return self._reply(env, **self.task_dispatcher.status(job_id))
        if cmd == "TASK":
            task_name = env.payload.get("task", "unknown") if isinstance(env.payload, dict) else "unknown"
            self.events.emit("task.received", {"task": str(task_name)[:64], "source_ip": src})
            if not self.task_dispatcher:
                self.events.emit("task.rejected", {"task": str(task_name)[:64], "reason": "tasks_unavailable"})
                return self._reply(env, ok=False, error="tasks_unavailable")
            if self.task_dispatcher.requires_admin(env.payload):
                denial = self._authorize(env, dangerous=False)
                if denial:
                    log.warning("DENIED TASK from %s: %s", src, denial)
                    event = ("security.wrong_target" if denial == "wrong_target" else
                             "security.authentication_failed" if denial in {"no_admin_key", "unsigned", "bad_signature"}
                             else "security.command_denied")
                    self.events.emit(event, {"source_ip": src, "command": "TASK", "reason": denial})
                    self.events.emit("task.rejected", {"task": str(task_name)[:64], "reason": denial})
                    return self._reply(env, ok=False, error=denial, denied=True)
            if self.task_dispatcher.requires_admin(env.payload):
                job_id = self.task_dispatcher.start(env.payload)
                if not job_id:
                    self.events.emit("task.rejected", {"task": str(task_name)[:64], "reason": "task_busy"})
                    return self._reply(env, ok=False, error="task_busy")
                return self._reply(env, task_id=job_id, task_status="running")
            result = self.task_dispatcher.dispatch(env.payload)
            task_ok = bool(result.pop("ok", False))
            log.info("Task %s from %s: %s", env.payload.get("task", "?"), src,
                     "accepted" if task_ok else result.get("error", "rejected"))
            return self._reply(env, ok=task_ok, **result)
        if cmd in ADMIN_COMMANDS or cmd in DANGEROUS_COMMANDS:
            denial = self._authorize(env, dangerous=cmd in DANGEROUS_COMMANDS)
            if denial:
                log.warning("DENIED %s from %s: %s", cmd, src, denial)
                event = ("security.wrong_target" if denial == "wrong_target" else
                         "security.authentication_failed" if denial in {"no_admin_key", "unsigned", "bad_signature"}
                         else "security.command_denied")
                self.events.emit(event, {"source_ip": src, "command": cmd, "reason": denial})
                return self._reply(env, ok=False, error=denial, denied=True)
            return self._execute_privileged(env, src)
        log.warning("Unknown command %r from %s", cmd, src)
        return self._reply(env, ok=False, error="unknown_command")

    def _authorize(self, env: Envelope, dangerous: bool) -> str | None:
        """Return a denial reason, or None if the command may proceed."""
        pub = self.identity.admin_public_key()
        if not pub:
            return "no_admin_key"          # safe default: nobody is authorised
        if not env.sig:
            return "unsigned"
        if not verify_signature(pub, env.signing_bytes(), env.sig):
            return "bad_signature"
        if env.to != self.agent_id:
            return "wrong_target"          # a command signed for another PC
        if dangerous:
            w = self._window
            if not w or w.expires < self.clock() or w.signer != fingerprint(pub):
                return "window_closed"
        return None

    def _execute_privileged(self, env: Envelope, src: str) -> bytes:
        cmd = env.cmd
        if cmd == "ENABLE_REMOTE":
            minutes = env.payload.get("minutes", 10)
            minutes = max(1, min(int(minutes) if isinstance(minutes, (int, float)) else 10, MAX_REMOTE_MINUTES))
            self._window = _Window(self.clock() + minutes * 60, fingerprint(self.identity.admin_public_key()))
            log.warning("Remote commands ENABLED for %d min by %s", minutes, src)
            return self._reply(env, enabled=True, minutes=minutes)
        if cmd == "DISABLE_REMOTE":
            self._window = None
            log.warning("Remote commands DISABLED by %s", src)
            return self._reply(env, enabled=False)
        log.warning("%s accepted from %s", cmd, src)
        reply = self._reply(env, accepted=True)   # answer first: the action may end this process
        if cmd == "KILL":
            self.stop_event.set()                 # graceful stop instead of killing by port
        else:
            getattr(self.actions, cmd.lower())()
        return reply

    # -- network loop ---------------------------------------------------
    def serve(self, sock: socket.socket) -> None:
        sock.settimeout(1.0)  # wake up regularly to notice stop_event
        self.events.record_start(self.agent_id, __version__)
        removable = removable_drives()
        last_usb_poll = time.monotonic()
        log.info("Agent %s listening (protocol v2)", self.agent_id)
        while not self.stop_event.is_set():
            now = time.monotonic()
            if now - last_usb_poll >= 10:
                current = removable_drives()
                for mount, device in current.items():
                    if mount not in removable:
                        self.events.emit("usb.inserted", {"mountpoint": mount, "device": device})
                for mount, device in removable.items():
                    if mount not in current:
                        self.events.emit("usb.removed", {"mountpoint": mount, "device": device})
                removable, last_usb_poll = current, now
            try:
                data, addr = sock.recvfrom(MAX_DATAGRAM + 1)
            except socket.timeout:
                continue
            except ConnectionResetError:
                continue  # Windows reports earlier ICMP errors on UDP sockets this way
            except OSError as exc:
                if self.stop_event.is_set():
                    break
                log.error("Receive error: %s", exc)
                time.sleep(0.2)
                continue
            try:
                reply = self.handle(data, addr)
            except Exception:  # last line of defence: nothing may stop the loop
                log.exception("Unhandled error while processing a packet from %s", addr[0])
                continue
            if reply:
                try:
                    sock.sendto(reply, addr)
                except OSError as exc:
                    log.warning("Could not reply to %s: %s", addr[0], exc)
        if self.task_dispatcher:
            self.task_dispatcher.close()
        self.events.emit("agent.stopped", {}, agent_id=self.agent_id)
        log.info("Agent stopped")


def bind_udp(port: int, host: str = "") -> socket.socket:
    """Bind exclusively.  The old code set SO_REUSEADDR, which on Windows lets
    ANOTHER program bind the same UDP port and steal packets."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if sysutil.IS_WINDOWS and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        s.bind((host, port))
    except OSError as exc:
        s.close()
        raise OSError(f"UDP port {port} is already in use ({exc})") from exc
    return s
