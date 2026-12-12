"""Entry point: python main.py [web|console|listener|start|--version]."""
from __future__ import annotations

import argparse
import sys
import time

from . import __version__, sysutil
from .context import AppContext
from .logs import get_logger


def _listener(ctx: AppContext, args) -> int:
    from .cli import ui
    from .cli.menu import identity_setup
    from .services import processes
    from .services.listener_service import ListenerService, ensure_firewall_rule
    ls = ListenerService(ctx)
    if args.status:
        for k, v in ls.status().items():
            print(f"{k:<16}: {v}")
        return 0
    if args.stop:
        ui.show(ls.stop_other(allow_foreign=False))
        return 0
    if not sysutil.is_admin() and not args.force and sysutil.IS_WINDOWS:
        print("Relaunching as administrator...")
        if sysutil.relaunch_as_admin():      # preserves --setup etc. (UX-001); FUNC-001: no bare sleep()
            time.sleep(1)
            return 0
    first = ctx.identity.is_first_run()
    if first or args.setup:
        print("=" * 50 + "\n   LAB MANAGER LISTENER - SETUP\n" + "=" * 50)
        identity_setup(ctx)
    elif sysutil.IS_WINDOWS and not args.visible:
        sysutil.hide_console_window()
    if ctx.settings.current()["SECURITY"]["manage_firewall_rules"] and sysutil.is_admin():
        ensure_firewall_rule(ls.status()["configured_port"])
    res = ls.run_foreground()
    print(res.message)
    return 0 if res.ok or res.data.get("already_running") else 1


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Keep the historical mode commands while also accepting the friendlier
    # `LabManager.exe start web` form used by the lb.exe wrapper.
    if raw_argv and raw_argv[0].lower() == "start":
        if len(raw_argv) < 2 or raw_argv[1].lower() not in {"web", "console", "listener"}:
            print("Usage: LabManager.exe start {web|console|listener} [options]", file=sys.stderr)
            return 2
        raw_argv = [raw_argv[1], *raw_argv[2:]]
    p = argparse.ArgumentParser(prog="labmanager", description="Lab Manager (browser UI by default)")
    p.add_argument("--version", action="version", version=f"Lab Manager {__version__}")
    p.epilog = "Friendly form: LabManager.exe start web | start console | start listener"
    p.add_argument("--elevated", action="store_true", help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="mode")
    w = sub.add_parser("web", help="start the browser interface")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--port", type=int, default=5000)
    w.add_argument("--open", action="store_true", help="open the browser")
    w.add_argument("--show-console", action="store_true", help="keep the launcher terminal visible")
    w.add_argument("--allow-remote", action="store_true", help="allow a non-local --host (NOT recommended)")
    sub.add_parser("console", help="open the interactive console menu")
    l = sub.add_parser("listener", help="run the endpoint agent")
    l.add_argument("--setup", "-s", action="store_true")
    l.add_argument("--force", "-f", action="store_true", help="do not try to elevate")
    l.add_argument("--status", action="store_true")
    l.add_argument("--stop", action="store_true")
    l.add_argument("--visible", action="store_true")
    args = p.parse_args(raw_argv)

    ctx = AppContext.create(console_log=False)
    log = get_logger("Main")
    log.info("Session launched (mode=%s)", args.mode or "web")
    try:
        if args.mode in (None, "web"):
            from .web.app import run_web
            # No subcommand is the desktop-friendly browser launch. Explicit
            # `web` keeps its historical opt-in browser behavior unless --open
            # is supplied; both modes hide the host terminal by default.
            open_browser = True if args.mode is None else args.open
            host = getattr(args, "host", "127.0.0.1")
            port = getattr(args, "port", 5000)
            allow_remote = getattr(args, "allow_remote", False)
            show_console = getattr(args, "show_console", False)
            return run_web(ctx, host, port, open_browser, allow_remote,
                           hide_console=not show_console)
        if args.mode == "console":
            from .cli.menu import run_menu
            run_menu(ctx)
            return 0
        if args.mode == "listener":
            return _listener(ctx, args)
        s = ctx.settings.current()
        if s["SECURITY"]["require_admin_privileges"] and not sysutil.is_admin() and sysutil.IS_WINDOWS:
            print("Relaunching as administrator...")
            if sysutil.relaunch_as_admin():
                return 0
        from .cli.menu import run_menu
        run_menu(ctx)
        return 0
    except (KeyboardInterrupt, EOFError):
        print("\nCancelling process...")
        log.critical("Forceful exit")
        return 130
    finally:
        log.info("Session ended")


if __name__ == "__main__":
    sys.exit(main())
