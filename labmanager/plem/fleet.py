"""Persistent PLEM fleet rollout coordinator.

The coordinator owns deployment intent and per-agent state. Endpoint execution is
delegated to a caller-supplied dispatcher; this module never executes commands
on remote machines and never treats a profile as a shell script.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Iterable


class FleetError(ValueError):
    pass


class FleetCoordinator:
    STATES = {"draft", "queued", "running", "succeeded", "partial", "failed", "cancelled"}
    AGENT_STATES = {"pending", "dispatched", "running", "succeeded", "failed", "skipped"}

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init()

    def _connect(self):
        c = sqlite3.connect(self.db_path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def _init(self):
        with self._connect() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS plem_deployments (
                deployment_id TEXT PRIMARY KEY,
                profile_name TEXT NOT NULL,
                profile_version TEXT NOT NULL,
                profile_sha256 TEXT NOT NULL,
                profile_yaml TEXT NOT NULL,
                target_root TEXT NOT NULL,
                state TEXT NOT NULL,
                strategy TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                created_by TEXT NOT NULL DEFAULT 'local-admin',
                error TEXT
            );
            CREATE TABLE IF NOT EXISTS plem_deployment_agents (
                deployment_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                ip TEXT NOT NULL,
                port INTEGER NOT NULL,
                stage INTEGER NOT NULL,
                state TEXT NOT NULL,
                task_id TEXT,
                acknowledgement_json TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY(deployment_id, agent_id),
                FOREIGN KEY(deployment_id) REFERENCES plem_deployments(deployment_id)
            );
            CREATE INDEX IF NOT EXISTS idx_plem_deployment_state
                ON plem_deployments(state, created_at);
            """)

    @staticmethod
    def _valid_agent(a):
        return (isinstance(a, dict) and isinstance(a.get("agent_id"), str)
                and 1 <= len(a["agent_id"]) <= 64
                and isinstance(a.get("ip"), str) and 1 <= len(a["ip"]) <= 64
                and isinstance(a.get("port"), int) and 1 <= a["port"] <= 65535)

    def create(self, *, profile_name: str, profile_version: str, profile_yaml: str,
               profile_sha256: str, target_root: str, agents: list[dict],
               strategy: str = "canary", canary_count: int = 1,
               created_by: str = "local-admin") -> dict:
        if strategy not in {"all_at_once", "canary", "batches"}:
            raise FleetError("Unknown rollout strategy")
        if not isinstance(profile_yaml, str) or not 1 <= len(profile_yaml.encode("utf-8")) <= 12000:
            raise FleetError("Profile must be between 1 byte and 12 KB for the current UDP transport")
        if not isinstance(profile_sha256, str) or len(profile_sha256) != 64:
            raise FleetError("Invalid profile digest")
        if not isinstance(target_root, str) or not target_root.strip() or len(target_root) > 1024:
            raise FleetError("A valid endpoint target root is required")
        if not isinstance(agents, list) or not agents or len(agents) > 250:
            raise FleetError("Select between 1 and 250 registered agents")
        if not all(self._valid_agent(a) for a in agents):
            raise FleetError("Every target must have an agent ID, IP address and valid port")
        ids = [a["agent_id"] for a in agents]
        if len(set(ids)) != len(ids):
            raise FleetError("Duplicate agent IDs are not allowed")
        if strategy == "canary" and not 1 <= canary_count <= len(agents):
            raise FleetError("Canary count must be within the selected fleet size")
        if strategy == "all_at_once":
            stage_for = lambda i: 0
        elif strategy == "canary":
            stage_for = lambda i: 0 if i < canary_count else 1
        else:
            stage_for = lambda i: i // max(1, canary_count)
        did = uuid.uuid4().hex
        now = time.time()
        with self._lock, self._connect() as c:
            c.execute("""INSERT INTO plem_deployments
                (deployment_id,profile_name,profile_version,profile_sha256,profile_yaml,
                 target_root,state,strategy,created_at,updated_at,created_by)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (did, profile_name, profile_version, profile_sha256, profile_yaml,
                 target_root, "draft", strategy, now, now, created_by))
            for i, a in enumerate(agents):
                c.execute("""INSERT INTO plem_deployment_agents
                    (deployment_id,agent_id,ip,port,stage,state,updated_at)
                    VALUES (?,?,?,?,?,?,?)""",
                    (did, a["agent_id"], a["ip"], a["port"], stage_for(i), "pending", now))
        return self.get(did)

    def get(self, deployment_id: str) -> dict:
        with self._connect() as c:
            d = c.execute("SELECT * FROM plem_deployments WHERE deployment_id=?",
                          (deployment_id,)).fetchone()
            if not d:
                raise FleetError("Deployment not found")
            agents = c.execute("""SELECT agent_id,ip,port,stage,state,task_id,
                                  acknowledgement_json,updated_at
                                  FROM plem_deployment_agents
                                  WHERE deployment_id=? ORDER BY stage,agent_id""",
                               (deployment_id,)).fetchall()
        result = dict(d)
        result.pop("profile_yaml", None)
        result["agents"] = []
        for a in agents:
            item = dict(a)
            raw = item.pop("acknowledgement_json")
            item["acknowledgement"] = json.loads(raw) if raw else None
            result["agents"].append(item)
        result["counts"] = {s: sum(a["state"] == s for a in result["agents"])
                            for s in sorted(self.AGENT_STATES)}
        return result

    def profile_for_dispatch(self, deployment_id: str) -> dict:
        """Internal-only profile retrieval for a trusted dispatcher."""
        with self._connect() as c:
            row = c.execute("SELECT profile_yaml,target_root,profile_sha256 FROM plem_deployments WHERE deployment_id=?",
                            (deployment_id,)).fetchone()
        if not row:
            raise FleetError("Deployment not found")
        return dict(row)

    def start(self, deployment_id: str) -> dict:
        now = time.time()
        with self._lock, self._connect() as c:
            row = c.execute("SELECT state FROM plem_deployments WHERE deployment_id=?",
                            (deployment_id,)).fetchone()
            if not row or row["state"] != "draft":
                raise FleetError("Only a draft deployment can be started")
            c.execute("UPDATE plem_deployments SET state='queued',updated_at=? WHERE deployment_id=?",
                      (now, deployment_id))
        return self.get(deployment_id)

    def active_stage(self, deployment_id: str) -> tuple[int | None, list[dict]]:
        """Return the lowest unfinished stage; later stages are held until it succeeds."""
        with self._connect() as c:
            rows = c.execute("""SELECT agent_id,ip,port,stage,state FROM plem_deployment_agents
                                WHERE deployment_id=? ORDER BY stage,agent_id""",
                             (deployment_id,)).fetchall()
        pending_stages = sorted({r["stage"] for r in rows if r["state"] in {"pending","dispatched","running"}})
        if not pending_stages:
            return None, []
        stage = pending_stages[0]
        return stage, [dict(r) for r in rows if r["stage"] == stage and r["state"] == "pending"]

    def mark(self, deployment_id: str, agent_id: str, state: str, *,
             task_id: str | None = None, acknowledgement: dict | None = None,
             error: str | None = None) -> dict:
        if state not in self.AGENT_STATES:
            raise FleetError("Invalid agent deployment state")
        now = time.time()
        ack = json.dumps(acknowledgement, ensure_ascii=False) if acknowledgement is not None else None
        with self._lock, self._connect() as c:
            cur = c.execute("""UPDATE plem_deployment_agents
                SET state=?,task_id=COALESCE(?,task_id),
                    acknowledgement_json=COALESCE(?,acknowledgement_json),updated_at=?
                WHERE deployment_id=? AND agent_id=?""",
                (state, task_id, ack, now, deployment_id, agent_id))
            if cur.rowcount != 1:
                raise FleetError("Deployment agent not found")
            rows = c.execute("SELECT state FROM plem_deployment_agents WHERE deployment_id=?",
                             (deployment_id,)).fetchall()
            states = [r["state"] for r in rows]
            if all(s == "succeeded" for s in states):
                overall = "succeeded"
            elif all(s in {"succeeded","failed","skipped"} for s in states):
                overall = "partial" if any(s == "succeeded" for s in states) else "failed"
            elif any(s in {"dispatched","running","succeeded"} for s in states):
                overall = "running"
            else:
                overall = "queued"
            c.execute("UPDATE plem_deployments SET state=?,updated_at=?,error=? WHERE deployment_id=?",
                      (overall, now, error[:1000] if error else None, deployment_id))
        return self.get(deployment_id)

    def cancel(self, deployment_id: str) -> dict:
        now = time.time()
        with self._lock, self._connect() as c:
            row = c.execute("SELECT state FROM plem_deployments WHERE deployment_id=?",
                            (deployment_id,)).fetchone()
            if not row or row["state"] in {"succeeded","failed","partial","cancelled"}:
                raise FleetError("Deployment cannot be cancelled")
            c.execute("""UPDATE plem_deployments SET state='cancelled',updated_at=?
                         WHERE deployment_id=?""", (now, deployment_id))
            c.execute("""UPDATE plem_deployment_agents SET state='skipped',updated_at=?
                         WHERE deployment_id=? AND state='pending'""", (now, deployment_id))
        return self.get(deployment_id)

    def list(self, limit: int = 50) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        with self._connect() as c:
            rows = c.execute("SELECT deployment_id FROM plem_deployments ORDER BY created_at DESC LIMIT ?",
                             (limit,)).fetchall()
        return [self.get(r["deployment_id"]) for r in rows]
