# Lab Manager 3.2.1

Administration toolkit for a computer lab: organise files, back up, manage Python environments and Git repos,
discover lab PCs, collect their health, message them, and (optionally) control them remotely.

Three ways to run it, all using the same code underneath:

| Command | What you get |
|---|---|
| `python main.py` | the console menu (everything from v2.1, same numbering) |
| `python main.py web` | a browser interface on `http://127.0.0.1:5000`, for this PC only |
| `python main.py listener` | the endpoint agent for lab PCs (`--setup`, `--status`, `--stop`, `--force`) |

## Windows installer

For normal Windows deployment, use `LabManager-3.2.1-Setup.exe`. It installs the application and the `lb.exe` command launcher under `Program Files`, creates the Start Menu entry and optional desktop shortcut, registers an uninstaller, and can add the install directory to the system `PATH`. User settings, databases, backups, logs, and protected identity files remain in their existing `%APPDATA%`, `%PROGRAMDATA%`, and workspace locations during upgrades and uninstall.

The installer does not automatically enroll a PC as a listener. Use the **Listener setup** shortcut or run `LabManager.exe listener --setup` as Administrator when configuring an endpoint.

## Command-line launcher

The full executable accepts both the historical modes and the explicit `start` form:

```powershell
LabManager.exe start web
LabManager.exe start console
LabManager.exe start listener
```

The installer also provides the shorter `lb.exe` wrapper when its install directory is on `PATH`:

```powershell
lb start web
lb start console
lb start listener
lb setup listener
lb status
lb stop listener
lb version
```

`lb.exe` delegates to `LabManager.exe`; it is not a second application process or a separate configuration store.

## Source/developer install

Python **3.10 or newer** (CI covers 3.10 to 3.13). Windows is the primary target.

```powershell
python -m venv .venv
.venv\Scripts\activate
pip uninstall -y fpdf        # the old package conflicts with fpdf2
pip install -r requirements.txt
python main.py
```

Your v2.1 `settings.json`, device database and key file are picked up and upgraded automatically on first run
(old copies are left untouched; see CHANGES.md).

## The web interface

```powershell
python main.py web --open
```

The console prints a link containing a one-time token; opening it signs the browser in. The server accepts
connections from this PC only. Every page covers a menu from the console: sorting, backups, cleanup, environments,
Git, network and listener, inventory and PDF reports, system checks, keys and identity, settings, logs, help and
updates. Long jobs show live progress on the **session tape** (right-hand column), can be cancelled, and keep
running if you change pages. Anything destructive shows a preview first and asks you to type a word to confirm.

### Switching between the console and the web UI

* In the console, press **[W]** to open the web interface. If one is already running it is re-used and your browser opens already signed in; otherwise one is started in its own window.
* In the web UI, the **Open console** button (bottom of the left rail) opens the console menu in a new window on this PC. It is disabled if the web UI was started with `--allow-remote`, and it will not open a second console if one is already open.
* They are separate programs sharing settings, keys and the device database, so a running job in one does not appear in the other.
* To hand the sign-in over, the web UI keeps its token in `%APPDATA%\Lab Manager\web.json` (readable by your user only) while it runs, and deletes it when it stops.

### Agent event tracking

On **Network & listener**, choose **Collect agent events** to retrieve buffered events from known agents. The page shows event history saved on the admin PC. Events cover agent lifecycle, configuration and policy changes, task lifecycle, authentication and replay failures, wrong-target requests, rate limits, memory or disk health transitions, maintenance activity, and removable-drive insertions or removals.

Each agent keeps a bounded journal and reports it over the encrypted protocol. The admin PC advances a per-agent cursor after storing each batch. The local journal is stored in the app-data folder as `agent_events.ndjson`.

### Remote Operate tasks

On **Agent tasks**, the remote Operate panel can preview and run file sorting, media grouping, backups, temporary-file cleanup, and large-file review on one known agent. The endpoint builds the preview locally and stores the plan in memory for 15 minutes. The operator reviews the returned preview, types `EXECUTE`, and signs both the preview and execution request with the administrator key. Each request is bound to the live endpoint identity. Before execution, the agent recomputes the plan and checks the selected paths and file metadata. A plan can run once; stale, expired, or previously used plans are rejected.

The remote registry does not expose a shell, package installation, arbitrary code, or free-form command strings. A separate Remote Git panel supports only HTTPS clone and `git pull --ff-only` into the endpoint's fixed Git workspace; embedded credentials, SSH/file remotes, arbitrary Git arguments, dirty repositories, and arbitrary paths are refused. Existing endpoint path protections remain in force. Remote backup plans are limited to 100,000 files and 20 GiB. Remote cleanup plans are limited to 50,000 items, and previews are refused if the details cannot fit safely in the bounded response. For encrypted backups, the archive password is sent only with the encrypted execution request and is not kept in the endpoint plan or task log.

The **Manage Agent settings** panel provides a separate signed preview/execute workflow for a narrow allowlist of settings: listener and network timing, backup safety, selected privacy/health flags, lab labels, and administrator-controlled capability policy. The endpoint validates the complete settings object, returns before/after values, stores the plan for 15 minutes, consumes it once, and rejects execution if any requested setting changed after preview. Paths, executable definitions, software checks, and identity/role fields remain local-only.

For student-facing endpoints, enable `SECURITY.agent_only_mode` and allow only read-only capabilities such as `telemetry.collect` and `inventory.software`. To remove the browser administration surface entirely, also enable `SECURITY.lockdown_mode`. Locked agents reject all web requests, including API mutations; unlock locally through the administrator CLI settings menu. This is intentionally not a JavaScript-only UI restriction.

The look (colours, fonts, spacing) lives in `labmanager/web/static/style.css`; every colour is a variable in the `:root` block at the top. Fonts are bundled locally, so nothing is fetched from the internet.

## Setting up a lab (typical order)

1. On the admin PC: **Keys & identity** > save identity, generate the secret key, create the signing key (with an administrator password), export a key bundle to a USB drive.
2. On each lab PC: run `python main.py listener --setup` (or `LabManager.exe listener --setup`) as Administrator, import the bundle, accept the firewall rule and "start at logon".
3. On the admin PC: **Network** > scan. Devices with a working agent show a port. **Inventory** > run the LAN inventory for a PDF.

## Security model (read this once)

* All traffic is encrypted *and authenticated* with the shared secret key. Anyone holding that key can ping a lab PC, ask for its telemetry and send it messages.
* **Shutdown / restart / log out / abort / stop-agent** additionally require an Ed25519 signature from the administrator key. The private half exists only on the admin PC and is locked by the administrator password; lab PCs hold only the public half. Each command names one target PC, is valid once, and only works while the lab PC's time-boxed remote window (opened by a signed command) is open.
* Remote Operate file tasks also require an Ed25519 signature and exact endpoint identity. Each starts with an endpoint-generated preview and ends with an explicit typed confirmation. Its expiring plan is held only in agent memory and is consumed on the first execution attempt.
* Remote Agent settings use the same Ed25519 target binding and typed confirmation. Only the documented scalar allowlist is accepted; the endpoint validates the complete settings object and rejects a plan when local settings changed after preview.
* Agent-only mode filters and enforces a signed administrator-defined capability allowlist at the endpoint dispatcher. Lockdown mode disables the web surface; the local administrator CLI is the recovery path.
* Packets expire (default 5 minutes of clock difference) and cannot be replayed. Garbage or wrong-key packets are logged and dropped without a reply.
* Keys are stored encrypted (Windows DPAPI, machine scope) in a folder restricted to Administrators. This stops a copied file from working elsewhere; it does **not** stop someone who is already Administrator on that PC.
* The web interface binds to 127.0.0.1, needs the start-up token, a CSRF header on every action, and a local `Host` header.

## Where things live (one storage contract)

| What | Location |
|---|---|
| Venvs, cloned repos, backups, PDF reports | `Desktop\Lab Manager\` (`venvs`, `git_repos`, `lab_manager_backups`, `reports`) |
| Settings, device database, logs, tracked events | `%APPDATA%\Lab Manager\` |
| Keys, listener pid file | `%ProgramData%\LabManager\` |

Set `LABMANAGER_HOME=<folder>` to put all three under one folder (portable installs, tests).

## Project layout

```
main.py                     launcher
labmanager/
  paths.py settings.py logs.py results.py context.py     configuration and wiring
  protocol.py identity.py transport.py                   the secure agent protocol
  services/                 all logic: backup, cleanup, file_sorter, venvs, git_tools, health,
                            inventory, discovery, agent, listener_service, events, remote, telemetry,
                            reports, processes, devices, updater, drives, safety, procs
  cli/                      console menus (the only code that prints or prompts)
  web/                      Flask app, job runner, templates, static
tests/                      119 automated tests
```

## Settings

Edit in the web UI (validated as a whole before saving) or the console. `settings.template.json` shows the full
shape; the live file is created per user on first run. The listening port is the single value `LISTENER.port`.

## Tests and builds

```powershell
pip install -r requirements-dev.txt
python -m pytest            # runs entirely inside temp folders; touches nothing on your PC
build.bat                   # tests, PyInstaller, Inno Setup installer, smoke tests
```

## Decisions and remaining work (nothing below was removed without asking)

1. **PLEM.** The earlier handwritten script was reviewed but not reused because it executed profile commands through a shell and bootstrapped Chocolatey by downloading and running a script. The Windows-first declarative prototype is available in the web UI under **Operate > Provision PCs**. It provisions only the PC running Lab Manager; remote package provisioning is not enabled. See `plem/README.md` for the operator workflow and current limits.
2. **Directories in the file sorter.** v2.1 also moved sub-folders into a "Directories" folder. It is still available but now opt-in (tick the box / answer the prompt), because it was the surprising default behind FS-006.
3. **Per-agent credentials.** SEC-003 offered (A) protect the shared key, or (B) give each agent its own credential. I implemented (A) plus signed admin commands. (B) changes how you deploy and is on `todo.md`.
4. **Version 3.0 is not compatible with v2.1 agents** (that was the point of SEC-002/004), which is why this is a major version. Update all lab PCs together; v2.1 agents will simply not answer. The current app version is 3.2.1; the wire-protocol version (`PROTOCOL_VERSION`, currently 2) is separate and changes only when the message format does.
5. **Remote commands UI.** v2.1's listener could receive shutdown/restart/kill, but the console had no way to send them. I added the sending side so the protection could be built and tested. It is under *Network > Remote commands (advanced)*. Tell me if you would rather not have it.
6. **Installer distribution.** Windows releases are distributed as an Inno Setup installer (`LabManager-<version>-Setup.exe`). Before publishing, sign the installer with Authenticode and publish its SHA-256 digest. The in-app updater accepts only a compatible installer with a published digest; it never replaces the executable directly.

## Not verified here

Automated tests ran on Linux with Python 3.12, and the web UI was driven in headless Chromium. Windows-only code
(DPAPI key wrapping, `icacls`, `netsh`, `schtasks`, Recycle Bin, UAC relaunch, the PowerShell hardware query,
sfc/DISM, and the PyInstaller build) is written carefully and isolated in small adapters but **has not been run
on Windows. Please run `build.bat` and the listener setup on one PC first. The release build additionally requires Inno Setup 6 (`ISCC.exe`) on PATH. It produces `release\LabManager-3.2.1-Setup.exe`; the raw `dist\LabManager.exe` is an internal build artifact, not the supported distribution format.


## PLEM guide

See [PLEM_USAGE.md](PLEM_USAGE.md) for the supported profile schema, operator workflow, examples, and prototype limitations.
