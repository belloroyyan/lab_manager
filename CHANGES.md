# What changed, and why (Lab Manager 3.0.0, from 2.1.4)

## 3.2.1

- Updated the application and installer version to 3.2.1.
- Added the online documentation link [Lab Manager Documentation)](https://labmanager-docs.vercel.app) to the in-app Help page and console help manual.

## 3.2.0

- Added a per-machine Inno Setup installer with Start Menu/Desktop shortcuts, an uninstaller, upgrade-safe application data handling, and an optional listener setup shortcut.
- Changed automatic updates to verify and launch the release installer instead of replacing `LabManager.exe` in place.
- Added the branded `lab_manager_logo.ico` asset and aligned the application/build version with the 3.2.0 release.
- Added `LabManager.exe start <web|console|listener>` and the installed `lb.exe` wrapper (`lb start web`, `lb status`, `lb setup listener`, and related commands). The installer can add both commands to the system PATH.

## Issue map

| ID | Status | What was done | Where |
 | --- | --- | --- | --- |
| SEC-001 | Fixed | Every datagram is handled inside try/except; bad packets are logged by reason and dropped; the loop survives garbage, wrong keys, resets. Tests send junk over real UDP. | `services/agent.py`, `tests/test_protocol.py` |
| SEC-002 | Fixed | One versioned envelope (`v`, `type`, `cmd`, `id`, `ts`, `nonce`...) with schema validation; commands chosen by field, not by sniffing text. | `protocol.py` |
| SEC-003 | Partly (option A) | Secrets live in an encrypted blob (DPAPI machine scope on Windows), folder ACL for Administrators, file-mode 600 elsewhere. Legacy plain file migrated, old copy kept until you delete it. Per-agent credentials (option B) not done. | `identity.py` |
| SEC-004 | Fixed | Operator password now protects an Ed25519 admin key. Dangerous commands need a signature endpoints can verify but not forge. No admin key = all dangerous commands refused. | `identity.py`, `agent.py:_authorize` |
| SEC-005 | Fixed | Encrypted timestamp window + replay cache + per-source rate limit. | `protocol.py` |
| SEC-006 | Fixed | The remote window records which key opened it; every command names its target PC; replayed commands rejected; `KILL` stops the loop gracefully. | `agent.py` |
| SEC-007 | Partly | `PRIVACY.collect_hardware_identifiers` can withhold serial/MAC/board; old scans purged after `report_retention_days` (default 90). Collection is still ON by default so reports keep working. | `telemetry.py`, `settings.py` |
| SEC-008 | Fixed | No `shell=True` anywhere. Argument lists, timeouts, `--` before git URLs, pip specs starting with `-` refused. | `services/procs.py`, `git_tools.py`, `venvs.py` |
| FS-001 | Fixed | Temp cleanup: plan first, only items older than N hours (default 24), exclusion patterns, symlinks unlinked not followed, typed `DELETE`, per-item failures reported. | `services/cleanup.py` |
| FS-002 | Fixed | The port argument is honoured (the old function always used 8088). | `services/processes.py` |
| FS-003 | Fixed | Owners are described; only a process proven to be our listener (pid file + start time) is stopped, anything else needs a typed `KILL`; never stops itself. | `processes.py` |
| FS-004 | Fixed | Large-file scan snapshots first, prunes the review folder and ignored folders. | `cleanup.py` |
| FS-005 | Fixed | Relative paths preserved, collision-safe names, `manifest.json` of original to new. | `cleanup.py` |
| FS-006 | Fixed | Destination excluded from the scan, files-only by default (directories opt-in), collisions get `name (1)`, `downloads` check works, cancel token instead of `signal`. | `services/file_sorter.py` |
| FS-007 | Fixed (design change) | No staging folder at all: files stream into `*.partial`, the archive is verified, then renamed atomically. Failures keep the partial/failed file. | `services/backup.py` |
| FS-008 | Fixed | Sources validated; drive roots, Windows, Program Files, ProgramData refused; destination inside a source auto-excluded; size/free-space warnings. | `backup.py`, `safety.py` |
| FUNC-001 | Fixed | The bare `time.sleep()` is gone; elevation relaunch is one helper. | `__main__.py`, `sysutil.py` |
| FUNC-002 | Fixed | One `LISTENER.port`; `default_port` migrated away; firewall rule name includes the port. | `settings.py:port_config` |
| FUNC-003 | Fixed | "Agent present" = authenticated PING answered with PONG on candidate ports, not UDP `connect_ex`. | `services/discovery.py` |
| FUNC-004 | Fixed | No plaintext send path; messages are acknowledged. | `transport.py` |
| FUNC-005 | Fixed | NDJSON telemetry store, scan ids, damage-tolerant reader. | `services/telemetry.py` |
| FUNC-006 | Fixed | Health is explicit comparisons in a pure function (the old check was always false). | `telemetry.py:evaluate` |
| FUNC-007 | Fixed | One manifest for the whole run, per-source entries. | `backup.py` |
| FUNC-008 | Fixed | `BACKUP.skip` defaults to true and existing `false` is migrated, as the README says. | `settings.py` |
| FUNC-009 | Fixed | Paths come one per line; spaces are never separators. | `safety.parse_path_list` |
| FUNC-010 | Fixed | Always `str` paths to subprocess. | `inventory.py` |
| FUNC-011 | Fixed | Each folder gets its own status; one bad folder no longer aborts the scan. | `health.py` |
| FUNC-012 | Fixed | `normalize()` gives every field a typed default. | `telemetry.py` |
| PKG-001 | **Needs review** | PLEM files were absent. Menu item kept as an explanation. | `cli/menu.py`, README |
| PKG-002 | Fixed | `build.bat` uses a clean venv, no user paths. | `build.bat` |
| PKG-003 | Fixed | Defaults generated per user; live `settings.json` is git-ignored; other users' paths re-homed on migration. | `settings.py` |
| PKG-004 | Partly | One storage contract in `paths.py` and README. The installer script (`.iss`) was not in the archive, so I could not align it; use the table in the README. | `paths.py` |
| PKG-005 | Fixed | Minimum is 3.10; every file parses under 3.10 rules; CI matrix 3.10 to 3.13 (workflow provided, not yet run). | `.github/workflows/ci.yml` |
| PKG-006 | Fixed (untested on Windows) | Reproducible spec with templates/static and hidden imports; smoke test of the frozen exe. | `labmanager.spec` |
| PKG-007 | Not done | Needs signed releases; `sha256_of()` is ready for the day downloads exist. | `services/updater.py` |
| PKG-008 | Fixed | README rewritten to match the code. | `README.md` |
| ARCH-001 | Fixed | Importing a module does nothing; `AppContext.create()` does the work once. A test proves import creates no folders. | `context.py` |
| ARCH-002 | Fixed | `SettingsStore.current()` re-reads when the file changes. | `settings.py` |
| ARCH-003 | Mostly | Broad `except Exception` removed from logic; the few that remain are deliberate last-resort guards (agent loop, job runner, menu loop) and always log. | various |
| ARCH-004 | Fixed | 119 tests. | `tests/` |
| ARCH-005 | Fixed | Validation of settings (types, ranges, cross-field), protocol envelopes and telemetry at the boundary. | `settings.py`, `protocol.py`, `telemetry.py` |
| ARCH-006 | Fixed | `Reporter` + `CancelToken` contract; the web UI shows progress and cancel. | `results.py`, `web/jobs.py` |
| ARCH-007 | Fixed | Services never print or prompt; CLI and web are thin front-ends. | `services/`, `cli/`, `web/` |
| ARCH-008 | Fixed | `schema_version`, ordered migration, backup-before-migrate, corrupt files quarantined. | `settings.py`, `identity.py` |
| UX-001 | Fixed | One elevation helper that preserves arguments; environment status no longer needs Administrator. | `sysutil.py`, `health.py` |
| UX-002 | Fixed | Single-instance listener (pid file), `--status`, `--stop`; startup no longer kills whatever is on the port. | `listener_service.py` |
| UX-003 | Fixed | Preview with counts and sizes, then typed confirmation for irreversible actions, in both UIs. | `cli/ui.py`, `web/static/app.js` |
| UX-004 | Fixed | All changes validated together before anything is saved. | `settings.py:apply` |
| UX-005 | Fixed | Rotating log, secret redaction filter. | `logs.py` |

### Added in 3.0.0 (after the first review)

- **Console <-> web switching:** `services/switcher.py`; console key `[W]`, web "Open console" button. Re-uses a running instance (pid + start-time records), hands over the web sign-in token through an owner-only file that is deleted on exit, waits a bounded time for the server, and is disabled under `--allow-remote`.
- **Restyled web UI** to match belloroyyan.netlify.app: warm paper background, deep green accent (`#315f52`), DM Sans + JetBrains Mono, mono eyebrow labels, numbered sections, pill buttons, and the session tape redrawn as the terminal window from that site's hero. All colours are variables at the top of `web/static/style.css`. The fonts are bundled in `web/static/fonts/` (SIL Open Font License, text in `LICENSES.txt`), not loaded from Google, so the UI works offline and under the strict content-security policy.
- **Version 3.0.0**, with the app version kept separate from the wire-protocol version.

### Added in 3.1.2

- **Signed remote Operate tasks:** the endpoint can preview and run fixed file sorting, media grouping, backups, temporary-file cleanup, and large-file review tasks. Both stages require an administrator signature bound to the live endpoint identity. The endpoint retains expiring, single-use plans in memory and recomputes file state before execution.
- **Remote task status polling:** lengthy endpoint operations run outside the UDP receive loop, so the listener continues processing event, health, USB, and control traffic. Task status and results are kept in bounded endpoint memory and returned over the encrypted channel.
- **Narrow remote boundary:** shell commands, package installation, and Git operations remain local. Remote plans and results respect the existing payload limit; backup and cleanup sizes have explicit caps.
- **Web preview and typed approval:** the Agent tasks page accepts per-operation inputs, displays endpoint-generated plan details, then requires `EXECUTE` and a fresh administrator signing-key password. Encrypted backup passwords are sent only for execution.
- **Local PLEM web workflow:** Operate > Provision PCs can list the built-in profile, import validated versioned YAML profiles, preview fixed actions on the Lab Manager host, and apply a 15-minute single-use plan after exact typed confirmation. Profile management and apply outcomes are recorded in local events. This does not enable remote package installation or fleet rollout.

## Follow-up changes (event history and multi-target UI)

- Tracked events now have server-side filtering and pagination (20 by default; 50/100 selectable).
- Event retention is configurable under Settings -> PRIVACY -> event_retention_count (100-100000; default 2000).
- Network messages, read-only agent tasks, and signed remote commands accept multiple selected agent addresses; results remain per-agent.
- Target selection is explicit in the UI and disruptive commands retain typed confirmation. The remote-command service signs each target-bound request independently.

Remote capability-policy updates and locked agent-only mode are implemented through the signed settings workflow, endpoint capability filtering/dispatch enforcement, and a master web lockdown switch. Controlled Remote Git clone/pull tasks and bounded Remote Agent settings changes remain implemented through dedicated signed task handlers, typed allowlists, target-bound expiring plans, and whole-state revalidation. They do not expose shell commands, arbitrary Git arguments, paths, or executable definitions.
