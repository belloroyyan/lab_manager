"""AppContext: the single object that wires the application together.

ARCH-001/002/ARCH-007: modules used to create folders, load settings and open
the database when they were *imported*.  Now nothing happens until
`AppContext.create()` is called once at start-up, and the context is then
passed to whatever needs it.  A test can build a context pointing at a
temporary folder and nothing on the real machine is touched.
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from . import logs
from .logs import get_logger
from .identity import IdentityStore
from .paths import AppPaths, default_paths
from .services.devices import DeviceRegistry
from .services.events import EventStore
from .services.telemetry import TelemetryStore
from .settings import SettingsStore
from .plem.fleet import FleetCoordinator


@dataclass
class AppContext:
    paths: AppPaths
    settings: SettingsStore
    identity: IdentityStore
    devices: DeviceRegistry
    telemetry: TelemetryStore
    events: EventStore
    fleet: FleetCoordinator

    @classmethod
    def create(cls, paths: AppPaths | None = None, *, console_log: bool = False,
               home: Path | None = None, protector=None) -> "AppContext":
        paths = paths or default_paths()
        paths.ensure_dirs()
        logs.setup_logging(paths.log_file, console=console_log)
        _import_legacy_state(paths)
        events = EventStore(paths.events_file)
        ctx = cls(paths=paths,
                  settings=SettingsStore(paths.settings_file, home=home, event_store=events),
                  identity=IdentityStore(paths.identity_file, protector),
                  devices=DeviceRegistry(paths.db_file),
                  telemetry=TelemetryStore(paths.telemetry_file), events=events,
                  fleet=FleetCoordinator(paths.appdata / "plem_fleet.sqlite3"))
        ctx.devices.init()
        settings = ctx.settings.load()
        ctx.events.max_events = settings["PRIVACY"].get("event_retention_count", 2000)
        days = settings["PRIVACY"]["report_retention_days"]
        ctx.telemetry.purge(days)
        return ctx


def _import_legacy_state(paths: AppPaths) -> None:
    """One-time upgrade step: v2.1 kept settings.json and lab_manager.db inside the program folder.
    If the new per-user copies do not exist yet, COPY the old ones (never move or delete them);
    SettingsStore then migrates the settings schema as usual."""
    for name, target in (("settings.json", paths.settings_file), ("lab_manager.db", paths.db_file)):
        old = paths.project_root / name
        if not target.exists() and old.is_file():
            try:
                shutil.copy2(old, target)
                get_logger("Context").info("Imported previous %s from %s", name, old)
            except OSError as exc:
                get_logger("Context").warning("Could not import %s: %s", name, exc)
