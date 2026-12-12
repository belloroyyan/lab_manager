"""The agent wire protocol, version 2 (SEC-001, SEC-002, SEC-005, FUNC-004).

One versioned envelope, one encrypted path
------------------------------------------
Everything that crosses the network is an `Envelope`:

    {"v":2, "type":"request|response|message", "cmd":"PING", "id":"...",
     "ts":1760000000.1, "nonce":"...", "sender":"LAB-PC-01", "to":null,
     "reply_to":null, "payload":{...}, "sig":null}

It is serialised as JSON, encrypted with Fernet (authenticated encryption)
and prefixed with ``LAB2:``.  There is **no plaintext send path** any more.

Defences, in the order a packet meets them
    1. size limit           -> oversize packets are dropped before parsing
    2. prefix check         -> old v1 packets get a clear "legacy" reason
    3. decrypt + authenticate -> wrong key / tampering = rejected, loop continues
    4. schema validation    -> unknown version/type/command shapes rejected
    5. freshness            -> `ts` must be within +/- max_skew seconds
    6. replay cache         -> the same (sender,id,nonce) is accepted once only
    7. rate limit           -> per-source token budget (see RateLimiter)
"""
from __future__ import annotations

import json
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Callable

from cryptography.fernet import Fernet, InvalidToken

PROTOCOL_VERSION = 2
WIRE_PREFIX = b"LAB2:"
MAX_DATAGRAM = 16_384

TYPE_REQUEST, TYPE_RESPONSE, TYPE_MESSAGE = "request", "response", "message"
VALID_TYPES = {TYPE_REQUEST, TYPE_RESPONSE, TYPE_MESSAGE}

SAFE_COMMANDS = {"PING", "INFO", "CAPABILITIES", "TASK", "EVENTS"}  # fixed handlers only
ADMIN_COMMANDS = {"ENABLE_REMOTE", "DISABLE_REMOTE"}   # need a signature
DANGEROUS_COMMANDS = {"SHUTDOWN", "RESTART", "LOGOUT", "ABORT", "KILL"}  # signature + open window
ALL_COMMANDS = SAFE_COMMANDS | ADMIN_COMMANDS | DANGEROUS_COMMANDS | {"MESSAGE"}

_CMD_RE = re.compile(r"^[A-Z_]{1,32}$")
_ID_RE = re.compile(r"^[0-9a-f]{8,64}$")


class ProtocolError(Exception):
    """A packet was rejected.  `code` is a short machine-readable reason."""
    code = "protocol"


def _err(name: str, code: str) -> type[ProtocolError]:
    return type(name, (ProtocolError,), {"code": code})


OversizeError = _err("OversizeError", "oversize")
LegacyError = _err("LegacyError", "legacy")
DecryptError = _err("DecryptError", "decrypt")
MalformedError = _err("MalformedError", "malformed")
VersionError = _err("VersionError", "version")
TypeError_ = _err("UnknownTypeError", "type")
StaleError = _err("StaleError", "stale")
ReplayError = _err("ReplayError", "replay")
NoKeyError = _err("NoKeyError", "nokey")


@dataclass
class Envelope:
    type: str
    cmd: str
    sender: str
    payload: dict = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: float = field(default_factory=time.time)
    nonce: str = field(default_factory=lambda: secrets.token_hex(8))
    to: str | None = None          # intended recipient agent_id (binds dangerous commands)
    reply_to: str | None = None    # request id this answers
    sig: str | None = None         # base64 Ed25519 signature (admin / dangerous commands)
    v: int = PROTOCOL_VERSION

    def to_dict(self, include_sig: bool = True) -> dict:
        d = {"v": self.v, "type": self.type, "cmd": self.cmd, "id": self.id, "ts": self.ts,
             "nonce": self.nonce, "sender": self.sender, "to": self.to, "reply_to": self.reply_to,
             "payload": self.payload}
        if include_sig:
            d["sig"] = self.sig
        return d

    def signing_bytes(self) -> bytes:
        """Canonical bytes a signature covers: every field except `sig` itself."""
        return json.dumps(self.to_dict(include_sig=False), sort_keys=True,
                          separators=(",", ":")).encode()

    @classmethod
    def from_dict(cls, d: object) -> "Envelope":
        if not isinstance(d, dict):
            raise MalformedError("envelope is not an object")
        if d.get("v") != PROTOCOL_VERSION:
            raise VersionError(f"unsupported protocol version {d.get('v')!r}")
        if d.get("type") not in VALID_TYPES:
            raise TypeError_(f"unknown message type {d.get('type')!r}")
        cmd, sender = d.get("cmd"), d.get("sender")
        if not isinstance(cmd, str) or not _CMD_RE.match(cmd):
            raise MalformedError("bad command name")
        if not isinstance(sender, str) or not 0 < len(sender) <= 64:
            raise MalformedError("bad sender")
        if not isinstance(d.get("id"), str) or not _ID_RE.match(d["id"]):
            raise MalformedError("bad request id")
        ts = d.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            raise MalformedError("bad timestamp")
        if not isinstance(d.get("nonce"), str) or not 4 <= len(d["nonce"]) <= 64:
            raise MalformedError("bad nonce")
        payload = d.get("payload", {})
        if not isinstance(payload, dict):
            raise MalformedError("payload must be an object")
        for opt in ("to", "reply_to", "sig"):
            if d.get(opt) is not None and not isinstance(d[opt], str):
                raise MalformedError(f"bad {opt}")
        return cls(type=d["type"], cmd=cmd, sender=sender, payload=payload, id=d["id"], ts=float(ts),
                   nonce=d["nonce"], to=d.get("to"), reply_to=d.get("reply_to"), sig=d.get("sig"))


class ReplayCache:
    """Remember recently seen packet ids so a captured packet cannot be re-sent."""

    def __init__(self, ttl: float = 660.0, max_entries: int = 4096, clock: Callable[[], float] = time.time):
        self.ttl, self.max_entries, self.clock = ttl, max_entries, clock
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def check_and_add(self, key: str) -> bool:
        """True = first time we see this key.  False = replay."""
        now = self.clock()
        with self._lock:
            while self._seen and (len(self._seen) >= self.max_entries
                                  or next(iter(self._seen.values())) < now):
                self._seen.popitem(last=False)
            if key in self._seen and self._seen[key] >= now:
                return False
            self._seen[key] = now + self.ttl
            return True


class RateLimiter:
    """At most `limit` packets per `window` seconds from one source address."""

    def __init__(self, limit: int = 30, window: float = 10.0, clock: Callable[[], float] = time.time,
                 max_sources: int = 2048):
        self.limit, self.window, self.clock, self.max_sources = limit, window, clock, max_sources
        self._hits: OrderedDict[str, deque] = OrderedDict()

    def allow(self, source: str) -> bool:
        now = self.clock()
        q = self._hits.pop(source, None) or deque()
        while q and q[0] <= now - self.window:
            q.popleft()
        allowed = len(q) < self.limit
        if allowed:
            q.append(now)
        self._hits[source] = q
        while len(self._hits) > self.max_sources:
            self._hits.popitem(last=False)
        return allowed


class SecureChannel:
    """Seals and opens envelopes.  The key is fetched on every call so that
    importing a new key takes effect immediately (no stale module state)."""

    def __init__(self, fernet_provider: Callable[[], Fernet | None], max_skew: float = 300.0,
                 clock: Callable[[], float] = time.time, replay: ReplayCache | None = None):
        self._provider = fernet_provider
        self.max_skew = max_skew
        self.clock = clock
        self.replay = replay

    def seal(self, env: Envelope) -> bytes:
        f = self._provider()
        if f is None:
            raise NoKeyError("no secret key is configured")
        data = WIRE_PREFIX + f.encrypt(json.dumps(env.to_dict(), separators=(",", ":")).encode())
        if len(data) > MAX_DATAGRAM:
            raise OversizeError("message too large to send")
        return data

    def open(self, data: bytes, check_replay: bool = False) -> Envelope:
        if len(data) > MAX_DATAGRAM:
            raise OversizeError(f"{len(data)} bytes")
        if not data.startswith(WIRE_PREFIX):
            raise LegacyError("not a protocol v2 packet")
        f = self._provider()
        if f is None:
            raise NoKeyError("no secret key is configured")
        try:
            plain = f.decrypt(data[len(WIRE_PREFIX):])
        except (InvalidToken, ValueError, TypeError) as exc:
            raise DecryptError("could not decrypt/authenticate") from exc
        try:
            env = Envelope.from_dict(json.loads(plain))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise MalformedError("payload is not valid JSON") from exc
        if abs(self.clock() - env.ts) > self.max_skew:
            raise StaleError(f"timestamp off by {self.clock() - env.ts:.0f}s")
        if check_replay and self.replay is not None:
            if not self.replay.check_and_add(f"{env.sender}:{env.id}:{env.nonce}"):
                raise ReplayError("duplicate request")
        return env
