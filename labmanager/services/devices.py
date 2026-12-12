"""Device registry (SQLite).  Replaces utils/database.py.

ARCH-001: nothing happens at import time; the table is created by `init()`
which the bootstrap calls.  Each method opens its own short-lived connection
(safe to use from web worker threads).
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from ..logs import get_logger

log = get_logger("Database")
SCHEMA_VERSION = 1


class DeviceRegistry:
    def __init__(self, path: Path):
        self.path = Path(path)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS devices (
                            ip_address TEXT PRIMARY KEY, hostname TEXT, port_no INTEGER,
                            status TEXT, last_seen DATETIME DEFAULT CURRENT_TIMESTAMP)""")
            c.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def save(self, ip: str, hostname: str | None, port: int | None, status: str) -> None:
        with self._conn() as c:
            c.execute("""INSERT INTO devices (ip_address, hostname, port_no, status, last_seen)
                         VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                         ON CONFLICT(ip_address) DO UPDATE SET hostname=excluded.hostname,
                            port_no=excluded.port_no, status=excluded.status,
                            last_seen=CURRENT_TIMESTAMP""", (ip, hostname, port, status))

    def get(self, ip: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT ip_address, hostname, port_no, status, last_seen "
                            "FROM devices WHERE ip_address = ?", (ip,)).fetchone()
        return self._row(row) if row else None

    def all(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT ip_address, hostname, port_no, status, last_seen "
                             "FROM devices ORDER BY ip_address").fetchall()
        return sorted((self._row(r) for r in rows), key=lambda d: [int(p) if p.isdigit() else 0
                                                                   for p in d["ip"].split(".")])

    def count(self) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM devices").fetchone()[0]

    def summary(self) -> dict:
        return {"devices": self.count()}

    def clear(self) -> int:
        with self._conn() as c:
            n = c.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
            c.execute("DELETE FROM devices")
        log.warning("Cleared %d saved device record(s)", n)
        return int(n)

    @staticmethod
    def _row(r) -> dict:
        return {"ip": r[0], "hostname": r[1], "port": r[2], "status": r[3], "last_seen": r[4]}
