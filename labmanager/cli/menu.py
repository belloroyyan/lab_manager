"""Console menus.  Each handler asks questions, calls a service, shows the result.
No business logic lives here (ARCH-007)."""
from __future__ import annotations

import platform
import subprocess
import time
import webbrowser
from pathlib import Path

from .. import logs, sysutil
from ..context import AppContext
from ..help_text import HELP
from ..identity import IdentityError
from ..results import OpResult
from ..services import processes, switcher
from ..services.backup import BackupService
from ..services.cleanup import CleanupService
from ..services.discovery import NetworkService
from ..services.drives import get_drives
from ..services.file_sorter import FileSorter
from ..services.git_tools import GitService, find_git_bash
from ..services.health import HealthService
from ..services.inventory import InventoryService
from ..services.listener_service import ListenerService, create_startup_task, ensure_firewall_rule
from ..services.remote import send_remote_command
from ..services.reports import create_lab_report
from ..services.safety import format_bytes, parse_path_list
from ..services.updater import check_for_update
from ..services.venvs import VenvService
from ..settings import SettingsValidationError, validate
from .ui import *


def submenu(title: str, options: list[tuple[str, str, callable]]) -> None:
    clear()
    header(title)
    print()
    for key, label, _ in options:
        print(f"  [{key}] {label}")
    print("  [0] Back to Main Menu\n" + "-" * 70)
    choice = ask("Select").lower()
    for key, _, fn in options:
        if choice == key:
            fn()
            pause()
            return
    if choice != "0":
        print("Invalid choice.")
        pause()


# ------------------------------------------------------------------ [1] PLEM
def plem(ctx):
    print(f"{YELLOW}PLEM (new-PC provisioning) is not part of this package: core/plem.py, plem.bat and "
          f"plem.yaml were never included.\nSee README > 'Decision needed'.{RESET}")
    pause()


# ------------------------------------------------------------------ [2] storage
def storage(ctx: AppContext):
    clear()
    print(f"{YELLOW}Detected drives:{RESET}")
    for i, d in enumerate(get_drives(), 1):
        print(f"  {i}. {d['name']} ({d['letter']}) [{d['type']}] {d['free_gb']}GB free / {d['total_gb']}GB total")
    path = ask("\nFolder to organise")
    if not path:
        return print("Path not specified.") or pause()
    mode = ask("Mode (move/copy)", "move").lower()
    print("  1. Rule-Based Sort (by file type)\n  2. Auto-Group Shows (by series)")
    kind = ask("Sort type")
    sorter = FileSorter(ctx)
    if kind == "1":
        dirs = confirm("Also move sub-folders into a 'Directories' folder?", False)
        res = sorter.plan_rule_sort(path, mode, dirs)
    elif kind == "2":
        res = sorter.plan_series_sort(path, mode)
    else:
        return print("Invalid choice.") or pause()
    if not res.ok:
        show(res)
        return pause()
    plan = res.data["plan"]
    print(f"\n{BOLD}Preview:{RESET} {len(plan.moves)} item(s) will be {mode}d inside {plan.root}")
    for cat, n in plan.summary().items():
        print(f"   {cat:<24} {n}")
    for m in plan.moves[:8]:
        print(f"{GRAY}   {Path(m['src']).name}  ->  {m['category']}{RESET}")
    if plan.moves and confirm("Proceed?"):
        show(run_job(lambda rep: sorter.execute(plan, rep)))
    pause()


# ------------------------------------------------------------------ [3] backup
def backup(ctx: AppContext):
    clear()
    svc = BackupService(ctx)
    sources = ask_paths("Source folder(s) to back up") or ctx.settings.current()["BACKUP"]["default_sources"]
    password = ask_secret("Archive password (blank = no encryption)")
    plan = svc.plan(sources, encrypted=bool(password))
    print(f"\n{BOLD}Backup preview{RESET}\n  Destination: {plan.destination}\n  Encrypted: {bool(password)}\n"
          f"  Exclusion rules: {'ON' if plan.skip_rules else 'OFF'}")
    for s in plan.sources:
        print(f"  - {s.path}: {s.files} file(s), {format_bytes(s.bytes)}, {s.skipped} excluded, {s.empty} empty")
    for e in plan.errors:
        print(f"{RED}  x {e}{RESET}")
    for w in plan.warnings:
        print(f"{YELLOW}  ! {w}{RESET}")
    if not plan.sources:
        return pause()
    if confirm(f"Create the backup ({plan.total_files} files, {format_bytes(plan.total_bytes)})?"):
        res = run_job(lambda rep: svc.run(plan, password or None, rep))
        show(res)
        if res.ok:
            d = res.data
            print(f"  {d['files']} file(s), {d['skipped']} excluded, {d['empty']} empty, {d['seconds']}s")
    pause()


# ------------------------------------------------------------------ [4] git
def git(ctx):
    svc = GitService(ctx)

    def clone():
        urls = [u for u in ask("Repository URL(s) separated by |").split("|") if u.strip()]
        show(run_job(lambda rep: svc.clone(urls, rep)))

    def pull():
        repos = svc.list_repos()
        for r in repos:
            print(f"  - {r['name']}")
        name = ask("Repository to update")
        show(run_job(lambda rep: svc.pull(name, rep)))

    def bash():
        gb = find_git_bash()
        print(f"{RED}Git Bash not found.{RESET}") if not gb else subprocess.run([gb, "--login", "-i"])

    submenu("GIT OPS MENU", [("1", "Clone Git Repository", clone), ("2", "Update (pull) a repository", pull),
                             ("3", "Open Git Bash", bash)])


# ------------------------------------------------------------------ [5] venv
def venv(ctx):
    svc = VenvService(ctx)

    def create():
        names = ask("Environment name(s), separated by spaces").split()
        dest = ask("Destination folder (blank = default)")
        show(run_job(lambda rep: svc.create(names, dest or None, rep)))

    def pick():
        for v in svc.list_venvs():
            print(f"  - {v['name']}")
        name = ask("Environment name or full path")
        path = svc.resolve(name)
        if not path:
            print(f"{RED}Not a virtual environment.{RESET}")
        return path

    def update():
        name = ask("Environment name/path ('all' for every environment)")
        if name == "all":
            return show(run_job(svc.upgrade_all))
        p = svc.resolve(name)
        show(run_job(lambda rep: svc.upgrade(p, rep))) if p else print(f"{RED}Not a virtual environment.{RESET}")

    def install():
        p = pick()
        if p:
            show(run_job(lambda rep: svc.install(p, ask("Package name(s), separated by spaces").split(), rep)))

    def listing():
        p = pick()
        if p:
            r = svc.packages(p)
            show(r)
            for pk in r.data.get("packages", []):
                print(f"   {pk['name']:<35} {pk['version']}")

    submenu("VENV OPS MENU", [("1", "Create Virtual Environment", create), ("2", "Update Venv Packages", update),
                              ("3", "Install Packages", install), ("4", "List Installed Packages", listing)])


# ------------------------------------------------------------------ [6] network
def network(ctx: AppContext):
    net, ls = NetworkService(ctx), ListenerService(ctx)

    def scan():
        r = run_job(net.scan)
        show(r)

    def message():
        who = ask("'all' devices or 'selected' device?", "all").lower()
        text = ask("Message")
        if who == "selected":
            show(net.send_message([ask("Device IP")], text))
        else:
            show(run_job(lambda rep: net.broadcast_to_known_agents(text, rep)))

    def port():
        print(f"Current port: {ctx.settings.current()['LISTENER']['port']}")
        n = ask("New port (1024-65535, blank to cancel)")
        if n:
            show(net.change_port(n))

    def records():
        for d in net.saved_devices():
            print(f"  {d['ip']:<15} {d['hostname'] or '-':<24} port={d['port']} {d['status']}  {d['last_seen']}")

    def listen():
        print(f"Listener status: {ls.status()}")
        if confirm("Start the listener in this window? (Ctrl+C stops it)", True):
            ensure_firewall_rule(ls.status()["configured_port"]).message and None
            try:
                show(ls.run_foreground())
            except KeyboardInterrupt:
                print("\nListener stopped.")

    def free_port():
        dry = ls.stop_other(dry_run=True)
        for o in dry.data.get("owners", []):
            print(f"  PID {o['pid']} {o['name']}  {o['exe']}  lab-manager={o['is_lab_manager']}")
        if not dry.data.get("owners"):
            return print("The port is free.")
        foreign = any(not o["is_lab_manager"] for o in dry.data["owners"])
        if foreign and not confirm_typed("A program that is NOT verified as Lab Manager owns the port.", "KILL"):
            return print("Cancelled.")
        if not foreign and not confirm("Stop the Lab Manager listener?"):
            return
        show(ls.stop_other(allow_foreign=foreign))

    def remote():
        cmd = ask("Command (SHUTDOWN/RESTART/LOGOUT/ABORT/KILL/DISABLE_REMOTE)").upper()
        ips = ask("Target device IP(s), separated by spaces").split()
        if confirm_typed(f"{cmd} will be sent to {', '.join(ips)}.", cmd):
            show(send_remote_command(ctx, ips, cmd, ask_secret("Administrator password")))

    submenu("NETWORK OPS MENU", [("1", "Scan Local Area Network", scan), ("2", "Send Message", message),
                                 ("3", "Change Listening Port", port), ("4", "Show Stored Device Records", records),
                                 ("5", "Start Listener", listen), ("6", "Free the listener port", free_port),
                                 ("7", "Remote commands (advanced)", remote)])


# ------------------------------------------------------------------ [7] system checks
def syscheck(ctx):
    svc = HealthService(ctx)

    def env():
        dirs = parse_path_list(ask("Extra folders to check for venvs (use ';' between paths, blank = none)"))
        r = run_job(lambda rep: svc.environment_status(dirs, rep))
        show(r)
        print_status(r.data.get("status"))

    def scans():
        if not sysutil.is_admin():
            print(f"{YELLOW}System scans need Administrator rights.{RESET}")
            if confirm("Relaunch as administrator now?", True) and sysutil.relaunch_as_admin():
                raise SystemExit(0)
            return
        if confirm("Run sfc /scannow and DISM CheckHealth? (can take a long time)"):
            fix = confirm("Also run DISM /RestoreHealth to repair the system image?")
            show(run_job(lambda rep: svc.system_scan(rep, fix)))

    def last():
        print_status(svc.last_status())

    submenu("SYSTEM CHECK MENU", [("1", "Environment Status Check", env), ("2", "Run System Scans", scans),
                                  ("3", "View Last Environment Status", last)])


def print_status(d: dict | None) -> None:
    if not d:
        return print("No previous environment scan found.")
    print(f"\nScanned: {d.get('timestamp')}\nPython: {d.get('python_version')}\nGit: {d.get('git_version')}\n"
          f"Admin: {d.get('is_admin')}   Venvs: {d.get('venvs_found', 0)}")
    for f in d.get("folders", []):
        print(f"  folder {f['path']}: {f['status']}")
    for v in d.get("venvs", []):
        print(f"  {v['name']}  pip: {v['pip_version']}  packages: {v['package_count']}")


# ------------------------------------------------------------------ [8] cleanup
def cleanup(ctx: AppContext):
    svc = CleanupService(ctx)

    def top():
        r = run_job(lambda rep: svc.top_space_consumers(ask("Folder to analyse (blank = your user folder)") or None, 10, rep))
        show(r)
        for row in r.data.get("rows", []):
            bar = "█" * (row["percent"] * 30 // 100) + "░" * (30 - row["percent"] * 30 // 100)
            print(f"{row['path'][-45:]:<46}{row['size']:>10}  {bar} {row['percent']:>3}%")

    def temp():
        plan = run_job(lambda rep: svc.plan_temp_cleanup(reporter=rep))
        d = plan.to_dict(10)
        print(f"\n{BOLD}Temp cleanup preview{RESET}\n  Folders: {', '.join(plan.targets)}\n  Only items older than {plan.min_age_hours:g} h\n"
              f"  Will delete {d['count']} item(s), about {d['total_size']}\n  Kept: {plan.skipped_recent} recent, {plan.skipped_excluded} excluded")
        for i in plan.items[:10]:
            print(f"{GRAY}   {i.path}{RESET}")
        for w in plan.warnings:
            print(f"{YELLOW}  ! {w}{RESET}")
        if plan.items and confirm_typed(f"{d['count']} item(s) / {d['total_size']} will be permanently deleted.", "DELETE"):
            show(run_job(lambda rep: svc.execute_cleanup(plan, rep)))

    def recycle():
        info = svc.recycle_bin_info()
        show(info)
        if info.ok and info.data["items"] and confirm_typed(f"Permanently delete {info.message} from the Recycle Bin.", "EMPTY"):
            show(svc.empty_recycle_bin())

    def large():
        path = ask("Folder to scan")
        size = ask("Minimum size in MB", "100")
        mode = ask("Mode (move/copy)", "move")
        r = svc.plan_large_files(path, float(size) if size.replace('.', '', 1).isdigit() else 100, mode)
        show(r)
        if r.ok and r.data["plan"].items:
            plan = r.data["plan"]
            print(f"{plan.to_dict(10)['count']} file(s), {plan.to_dict(10)['total_size']} -> {plan.review_folder}")
            for i in plan.items[:10]:
                print(f"{GRAY}   {i['src']}  ({i['size']}){RESET}")
            if confirm(f"{mode.title()} these files?"):
                show(run_job(lambda rep: svc.execute_large_files(plan, rep)))

    submenu("CLEANUP MENU", [("1", "Show Top Space Consumers", top), ("2", "Clean Temporary Files", temp),
                             ("3", "Empty Recycle Bin", recycle), ("4", "Move Large Files to Review Folder", large)])


# ------------------------------------------------------------------ [9] I/O
def io_menu(ctx: AppContext):
    inv = InventoryService(ctx)

    def shell():
        if sysutil.IS_WINDOWS:
            subprocess.run(["cmd.exe", "/K", "prompt", "LAB-SHELL:", "$P$G"])
        else:
            print("Shell access opens cmd.exe and is only available on Windows.")

    def software():
        r = inv.software_report()
        for it in r.data["items"]:
            print(f"{it['name']:<18} {'Installed' if it['installed'] else 'Missing':<10} {it['version'] or ''} {it['path'] or ''}")
        s = r.data["summary"]
        print(f"\nCompliance: {s['comp_percentage']}% ({s['installed']}/{s['total_checked']})")
        if s["missing_software"]:
            print("Missing:", ", ".join(s["missing_software"]))

    def lan():
        r = run_job(inv.lan_report)
        show(r)
        if r.ok:
            present(ctx, r.data["report"])

    def last():
        r = inv.last_scan_report()
        show(r)
        if r.ok:
            present(ctx, r.data["report"])

    def keys():
        submenu("KEYS & IDENTITY", [("1", "Generate secret key", lambda: gen_key(ctx)),
                                    ("2", "Import secret key / key bundle", lambda: import_key(ctx)),
                                    ("3", "Export key bundle (for USB)", lambda: export_key(ctx)),
                                    ("4", "Create administrator signing key", lambda: admin_key(ctx)),
                                    ("5", "Identity setup (password, lab, bench)", lambda: identity_setup(ctx))])

    submenu("I/O MENU", [("1", "Open Shell Access", shell), ("2", "Run Inventory Check", software),
                         ("3", "Run Inventory Check Across LAN", lan), ("4", "Report from last saved scan", last),
                         ("5", "Keys & identity", keys)])


def present(ctx, report: dict) -> None:
    print(f"\nDevices on LAN: {report['scanned']} | responded: {report['responded']} | critical: {report['critical']} | warnings: {report['warnings']}")
    for d in report["devices"]:
        print(f"\n  [{d['status']}] {d['agent_id']} bench {d['bench']}  {d['ip_on_lan']}  CPU {d['cpu_name']}\n"
              f"      RAM {d['ram_used_percent']}% of {d['ram_total_gb']} GB, uptime {d['uptime']}")
        for n in d["note"]:
            print(f"      - {n}")
    if report["devices"] and confirm("Generate a PDF from this report?"):
        pdf = create_lab_report(report, ctx.paths.report_dir, ctx.settings.current()["GENERAL"]["lab_name"])
        print(f"{GREEN}PDF saved: {pdf}{RESET}")


def gen_key(ctx):
    if ctx.identity.has_key() and not confirm_typed("A key already exists. A new key means EVERY lab PC must receive it again.", "REPLACE"):
        return print("Cancelled.")
    ctx.identity.generate_key()
    print(f"{GREEN}New secret key generated and stored (encrypted).{RESET}")
    if confirm("Export a key bundle now?"):
        export_key(ctx)


def export_key(ctx):
    try:
        dest = ask("Destination folder", str(Path.cwd()))
        p = ctx.identity.export_key_bundle(dest)
        print(f"{GREEN}Exported -> {p}{RESET}\n{YELLOW}This file is the key in readable form: copy it to the lab PCs, then delete it.{RESET}")
    except IdentityError as e:
        print(f"{RED}{e}{RESET}")


def import_key(ctx):
    try:
        ctx.identity.import_key(ask("Path to secret.key (or its folder)"))
        print(f"{GREEN}Key imported.{RESET}")
    except IdentityError as e:
        print(f"{RED}{e}{RESET}")


def admin_key(ctx):
    if ctx.identity.load().admin_private_key and not confirm_typed("Replacing the signing key invalidates the old one on every endpoint.", "REPLACE"):
        return
    pw = ask_secret("Administrator password (protects the signing key)")
    ctx.identity.create_admin_keys(pw)
    print(f"{GREEN}Signing key created. Export a key bundle so endpoints receive the PUBLIC key.{RESET}")


def identity_setup(ctx):
    if not ctx.identity.is_first_run() and not ctx.identity.check_password(ask_secret("Existing password")):
        return print(f"{RED}Incorrect password.{RESET}")
    while True:
        pw, again = ask_secret("Create setup password"), ask_secret("Confirm password")
        if pw and pw == again:
            break
        print("Passwords do not match or are empty.")
    s = ctx.settings.current()["GENERAL"]
    res = ListenerService(ctx).setup(pw, ask("School name", s["school_name"]), ask("Lab name", "FOCIT Lab"),
                                     ask("Bench number (e.g. 039)"), ask("Log file path (blank = none)") or None,
                                     ask("Path to secret.key (blank = skip)") or None,
                                     firewall=confirm("Create the firewall rule (needs Administrator)?", True),
                                     startup_task=confirm("Start the listener at logon (scheduled task)?"))
    show(res)
    for n in res.data.get("notes", []):
        print("  -", n)


# ------------------------------------------------------------------ L / S / U / H
def logs_menu(ctx: AppContext):
    s = logs.summary(ctx.paths.log_file)
    print(f"Total {s['total']} entries: {s['critical']} critical, {s['error']} errors, {s['warning']} warnings")

    def view():
        for line in logs.tail(ctx.paths.log_file, int(ask("How many recent lines", "20") or 20)):
            colour = {"critical": RED, "error": RED, "warning": YELLOW}.get(logs.classify(line), GRAY)
            print(f"{colour}{line}{RESET}")

    def clr():
        if confirm_typed("All activity history in the current log will be erased.", "CLEAR"):
            logs.clear(ctx.paths.log_file)
            print("Logs cleared.")

    submenu("LOG OPS MENU", [("1", "View Log History", view), ("2", "Clear Activity", clr)])


def settings_menu(ctx: AppContext):
    clear()
    header("SETTINGS MENU")
    cfg = ctx.settings.current()

    def dump(node, depth=0):
        for k, v in node.items():
            if isinstance(v, dict) and k not in ("extensions",) and depth < 2:
                print("  " * depth + f"{CYAN}[{k}]{RESET}")
                dump(v, depth + 1)
            else:
                print("  " * depth + f"{k:<26}: {v}")
    dump(cfg)
    for p in ctx.settings.problems:
        print(f"{RED}Problem: {p}{RESET}")
    print("\n  [e] Edit a setting   [r] Restore defaults   [0] Back")
    c = ask("Choice").lower()
    try:
        if c == "e":
            key = ask("Setting path, e.g. LISTENER.port or BACKUP.skip")
            print("Lists: separate values with ';'.")
            val = ask("New value")
            ctx.settings.set_path(key.strip(), val.split(";") if ";" in val else val)
            print(f"{GREEN}Saved.{RESET}")
        elif c == "r" and confirm_typed("All settings return to their defaults.", "RESET"):
            ctx.settings.reset()
            print("Defaults restored.")
    except SettingsValidationError as e:
        print(f"{RED}Not saved: {e}{RESET}")
    pause()


def updates(ctx):
    print("Checking for updates...")
    r = check_for_update()
    show(r)
    if r.data.get("update_available") and confirm("Open the download page?"):
        webbrowser.open(r.data["url"])
    pause()


def open_web_ui(ctx):
    """Console -> web.  Re-uses a running web UI, otherwise starts one in its own window."""
    print("Opening the web interface...")
    res = switcher.open_web(ctx)
    show(res)
    if res.ok:
        print(f"{GRAY}Link (it signs you in): {res.data['url']}{RESET}\n"
              f"{GRAY}The web UI keeps running in its own window; this menu stays open.{RESET}")
    pause()


def help_(ctx):
    print(f"{GREEN}{HELP}{RESET}")
    pause()


# ------------------------------------------------------------------ main loop
def run_menu(ctx: AppContext) -> None:
    items = {"1": plem, "2": storage, "3": backup, "4": git, "5": venv, "6": network, "7": syscheck, "8": cleanup,
             "9": io_menu, "l": logs_menu, "s": settings_menu, "w": open_web_ui, "u": updates, "h": help_}
    first = ctx.settings.current()["GENERAL"]["first_run"]
    log = logs.get_logger("Menu")
    if first:
        cfg = ctx.settings.current()
        cfg["GENERAL"]["first_run"] = False
        ctx.settings.save(cfg)
        log.info("First run completed.")
    switcher.register_console(ctx)           # lets the web UI know a console is already open
    try:
        _menu_loop(ctx, items, log)
    finally:
        switcher.unregister_console(ctx)


def _menu_loop(ctx: AppContext, items: dict, log) -> None:
    while True:
        clear()
        school = ctx.settings.current()["GENERAL"]["school_name"]
        header(f"{school} LAB MANAGER MAIN MENU")
        print("\n  [1] Configure New PC / Install Software\n  [2] Storage Operations\n  [3] Backup Operations\n"
              "  [4] Clone Git Repository\n  [5] Virtual Environment\n  [6] Run Network Tests and Commands\n"
              "  [7] System Checks and Health\n  [8] Cleanup Operations\n  [9] I/O\n"
              "\n  [L] Logs\n  [S] Settings\n  [W] Open Web Interface (browser)\n  [U] Check For Updates\n  [H] Read Help Manual\n\n  [0] Exit Application\n" + "-" * 70)
        choice = ask("Select option").lower()
        if choice in ("0", "q", "exit"):
            print("Exiting Lab Manager.")
            return
        if choice in ("hide", "unhide"):                       # kept from the original menu
            (sysutil.hide_file if choice == "hide" else sysutil.unhide_file)(ctx.paths.identity_file)
            continue
        fn = items.get(choice)
        if not fn:
            print("Invalid option.")
            time.sleep(1)
            continue
        try:
            fn(ctx)
        except (KeyboardInterrupt, EOFError):
            print(f"\n{YELLOW}Cancelled.{RESET}")
            time.sleep(1)
        except Exception as exc:  # noqa: BLE001 - keep the menu alive, keep the evidence
            log.exception("Unhandled error in menu option %s", choice)
            print(f"\n{RED}Unexpected error: {exc}. Details are in the log.{RESET}")
            pause()
