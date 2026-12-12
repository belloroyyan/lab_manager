"""Bounded local audit events and centrally collected agent events.

Events are deliberately metadata-only: operation details are short summaries, not
file contents, credentials, message bodies, or arbitrary command output.
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_EVENTS = 2000
MAX_DETAIL_BYTES = 2048


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_details(details: Any) -> dict:
    if not isinstance(details, dict):
        return {}
    cleaned = {}
    for key, value in list(details.items())[:24]:
        k = str(key)[:48]
        if isinstance(value, (str, int, float, bool)) or value is None:
            cleaned[k] = value[:300] if isinstance(value, str) else value
        elif isinstance(value, (list, tuple)):
            cleaned[k] = [str(x)[:120] for x in value[:20]]
        else:
            cleaned[k] = str(value)[:120]
    try:
        while len(json.dumps(cleaned, ensure_ascii=False).encode("utf-8")) > MAX_DETAIL_BYTES and cleaned:
            cleaned.pop(next(reversed(cleaned)))
    except (TypeError, ValueError):
        return {}
    return cleaned


class EventStore:
    """Thread-safe NDJSON event journal with a small state sidecar.

    On agent machines, ``pending`` exports uncollected local events. On the
    administrator machine, ``ingest_remote`` stores those events and advances a
    per-IP cursor only after records have been durably appended.
    """

    def __init__(self, path: Path | None = None, agent_id: str | None = None, max_events: int = MAX_EVENTS):
        self.path = Path(path) if path is not None else None
        self.state_path = self.path.with_suffix(self.path.suffix + ".state.json") if self.path else None
        self.agent_id = (agent_id or socket.gethostname() or "unknown")[:64]
        self.max_events = max(100, min(int(max_events), 100000))
        self._lock = threading.RLock()
        self._memory: list[dict] = []
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read_state(self) -> dict:
        if not self.state_path or not self.state_path.exists():
            return {"next_seq": 1, "cursors": {}, "observed": {}, "throttle": {}}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {"next_seq": 1, "cursors": {}, "observed": {}, "throttle": {}}
        except (OSError, json.JSONDecodeError):
            return {"next_seq": 1, "cursors": {}, "observed": {}, "throttle": {}}

    def _write_state(self, state: dict) -> None:
        if not self.state_path:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        tmp.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _read_events(self) -> list[dict]:
        if not self.path:
            return list(self._memory)
        if not self.path.exists():
            return []
        out = []
        try:
            with self.path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                        if isinstance(row, dict) and row.get("id"):
                            out.append(row)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            return []
        return out

    def _append(self, row: dict) -> None:
        if self.path is None:
            self._memory.append(row)
            self._memory = self._memory[-self.max_events:]
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        # Enforce both count-based retention and a disk-size safety ceiling.
        rows = self._read_events()
        if len(rows) > self.max_events or self.path.stat().st_size > 2_000_000:
            rows = rows[-self.max_events:]
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text("".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) + "\n"
                                     for x in rows), encoding="utf-8")
            os.replace(tmp, self.path)

    def emit(self, event: str, details: dict | None = None, *, agent_id: str | None = None,
             source: str = "local", throttle_seconds: int = 60) -> dict | None:
        name = str(event)[:64]
        data = _safe_details(details or {})
        with self._lock:
            state = self._read_state()
            throttle_key = f"{name}:{data.get('source_ip', '')}:{data.get('reason', '')}"
            if name.startswith("security.") and throttle_seconds > 0:
                last = float(state.get("throttle", {}).get(throttle_key, 0) or 0)
                now = time.time()
                if now - last < throttle_seconds:
                    return None
                throttle = state.setdefault("throttle", {})
                throttle[throttle_key] = now
                state["throttle"] = {k: v for k, v in throttle.items() if now - float(v or 0) < 3600}
                if len(state["throttle"]) > 512:
                    state["throttle"] = dict(sorted(state["throttle"].items(),
                                                     key=lambda kv: float(kv[1] or 0))[-512:])
            seq = int(state.get("next_seq", 1))
            state["next_seq"] = seq + 1
            row = {"id": uuid.uuid4().hex, "seq": seq, "timestamp": _now(), "event": name,
                   "agent_id": (agent_id or self.agent_id)[:64], "source": source,
                   "details": data}
            self._append(row)
            self._write_state(state)
            return row

    def observe(self, key: str, value: Any, event: str, details: dict | None = None,
                *, agent_id: str | None = None) -> bool:
        """Persist a fingerprint and emit only on a subsequent state change."""
        fingerprint = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
        with self._lock:
            state = self._read_state()
            old = state.setdefault("observed", {}).get(key)
            changed = old is not None and old != fingerprint
            state["observed"][key] = fingerprint
            self._write_state(state)
        if changed:
            payload = dict(details or {})
            payload.setdefault("setting", key[:120])
            self.emit(event, payload, agent_id=agent_id)
        return changed

    def record_start(self, agent_id: str, version: str = "") -> None:
        with self._lock:
            previous = next((x for x in reversed(self._read_events())
                             if x.get("agent_id") == agent_id and x.get("event") in
                             {"agent.started", "agent.restarted", "agent.stopped"}), None)
            event = "agent.restarted" if previous else "agent.started"
        self.emit(event, {"version": str(version)[:32]}, agent_id=agent_id)

    def pending(self, after_seq: int = 0, limit: int = 20) -> list[dict]:
        try:
            after_seq = max(0, int(after_seq))
        except (TypeError, ValueError):
            after_seq = 0
        with self._lock:
            events = [x for x in self._read_events()
                      if x.get("source") == "local" and int(x.get("seq", 0) or 0) > after_seq]
        events.sort(key=lambda x: int(x.get("seq", 0) or 0))
        out = []
        total = 0
        for row in events[:max(0, min(int(limit), 25))]:
            encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            size = len(encoded.encode("utf-8"))
            if total + size > 7000:
                break
            out.append(row)
            total += size
        return out

    def cursor(self, source_ip: str) -> int:
        with self._lock:
            return int(self._read_state().get("cursors", {}).get(source_ip, 0) or 0)

    def ingest_remote(self, source_ip: str, agent_id: str, events: list[dict]) -> int:
        if not isinstance(events, list):
            return 0
        source_ip = str(source_ip)[:64]
        valid = []
        for row in events[:25]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            try:
                seq = max(0, int(row.get("seq", 0) or 0))
            except (TypeError, ValueError):
                continue
            event = str(row.get("event", "unknown"))[:64]
            valid.append({"id": row["id"][:64], "seq": seq,
                          "timestamp": str(row.get("timestamp", ""))[:40], "event": event,
                          "agent_id": str(agent_id or row.get("agent_id", "unknown"))[:64],
                          "source": "remote", "source_ip": source_ip,
                          "details": _safe_details(row.get("details", {}))})
        with self._lock:
            existing = {x.get("id") for x in self._read_events()}
            added = 0
            for row in valid:
                if row["id"] in existing:
                    continue
                self._append(row)
                existing.add(row["id"])
                added += 1
            highest = max([self.cursor(source_ip)] + [x["seq"] for x in valid])
            state = self._read_state()
            state.setdefault("cursors", {})[source_ip] = highest
            self._write_state(state)
            return added

    def recent(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._read_events()
        rows.sort(key=lambda x: (str(x.get("timestamp", "")), int(x.get("seq", 0) or 0)), reverse=True)
        return rows[:max(0, min(int(limit), 500))]

    def query(self, *, page: int = 1, per_page: int = 20, search: str = "",
              event: str = "", agent: str = "", source: str = "") -> dict:
        """Filter and paginate retained events; newest records appear first."""
        try:
            page = max(1, int(page))
        except (TypeError, ValueError):
            page = 1
        try:
            per_page = max(1, min(int(per_page), 100))
        except (TypeError, ValueError):
            per_page = 20
        search, event, agent, source = (str(x or "").strip().lower() for x in (search, event, agent, source))
        with self._lock:
            rows = self._read_events()
        def matches(row):
            details = json.dumps(row.get("details", {}), ensure_ascii=False, sort_keys=True)
            return ((not event or event in str(row.get("event", "")).lower())
                    and (not agent or agent in str(row.get("agent_id", "")).lower())
                    and (not source or source == str(row.get("source", "")).lower())
                    and (not search or search in (str(row.get("event", "")) + " " + str(row.get("agent_id", "")) + " " + details).lower()))
        filtered = [r for r in rows if matches(r)]
        filtered.sort(key=lambda x: (str(x.get("timestamp", "")), int(x.get("seq", 0) or 0)), reverse=True)
        total = len(filtered)
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        start = (page - 1) * per_page
        return {"events": filtered[start:start + per_page], "page": page, "per_page": per_page,
                "total": total, "pages": pages, "retained": len(rows), "retention_limit": self.max_events}

    def summary(self) -> dict:
        rows = self._read_events()
        return {"events": len(rows), "agents": len({x.get("agent_id") for x in rows}),
                "remote": sum(1 for x in rows if x.get("source") == "remote")}

    def clear(self) -> dict:
        with self._lock:
            if self.path:
                self.path.unlink(missing_ok=True)
            else:
                self._memory.clear()
            if self.state_path:
                self.state_path.unlink(missing_ok=True)
        return {"events": 0}

    def track_health(self, record: dict) -> None:
        """Emit RAM/disk warning/critical transitions while suppressing unchanged polls."""
        ram = float(record.get("ram_used_percent", 0) or 0)
        self._health_transition("memory", "memory", ram, 70, 85)
        for disk in record.get("storage", []) or []:
            if not isinstance(disk, dict):
                continue
            mount = str(disk.get("device", "unknown"))[:100]
            self._health_transition(f"disk:{mount}", mount, float(disk.get("used_percent", 0) or 0), 75, 90)

    def _health_transition(self, key: str, resource: str, value: float, warning: float, critical: float) -> None:
        status = "critical" if value >= critical else "warning" if value >= warning else "healthy"
        with self._lock:
            state = self._read_state()
            old = state.setdefault("observed", {}).get(f"health:{key}")
            state["observed"][f"health:{key}"] = status
            self._write_state(state)
        if old != status and (old is not None or status != "healthy"):
            self.emit("health.threshold_changed", {"resource": resource, "previous": old or "unknown",
                                                     "status": status, "used_percent": round(value, 1),
                                                     "warning_percent": warning, "critical_percent": critical})


def removable_drives() -> dict[str, str]:
    """Return removable volume mount points, without inspecting their contents."""
    try:
        import psutil
        partitions = psutil.disk_partitions(all=False)
    except Exception:
        return {}
    found: dict[str, str] = {}
    if os.name == "nt":
        try:
            import ctypes
            get_type = ctypes.windll.kernel32.GetDriveTypeW
            get_type.argtypes = [ctypes.c_wchar_p]
            get_type.restype = ctypes.c_uint
            for part in partitions:
                root = (part.mountpoint[:3] if len(part.mountpoint) >= 3 else part.mountpoint)
                if get_type(root) == 2:  # DRIVE_REMOVABLE
                    found[part.mountpoint] = part.device
        except Exception:
            for part in partitions:
                if "removable" in str(part.opts).lower():
                    found[part.mountpoint] = part.device
    else:
        for part in partitions:
            device = Path(part.device).name
            # Walk from a partition to its parent block device where possible.
            block = Path("/sys/class/block") / device
            try:
                resolved = block.resolve()
                candidates = (resolved / "removable", resolved.parent / "removable")
                removable = any(p.read_text().strip() == "1" for p in candidates if p.exists())
            except OSError:
                removable = False
            if removable or "removable" in str(part.opts).lower():
                found[part.mountpoint] = part.device
    return found
