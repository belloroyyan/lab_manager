"""Remote administration commands (SHUTDOWN, RESTART, LOGOUT, ABORT, KILL ...).

NEW console side of the protocol.  The old console had no way to send these
commands even though the listener understood them; that left the dangerous
path untestable.  Every command is signed with the administrator's private
key (unlocked with the operator password), names ONE target machine, and is
accepted once.  See agent.py for the checks on the receiving side.
"""
from __future__ import annotations

from ..context import AppContext
from ..identity import IdentityError
from ..protocol import ADMIN_COMMANDS, DANGEROUS_COMMANDS, NoKeyError
from ..results import OpResult
from .discovery import NetworkService, is_lan_address
from ..settings import port_config
from ..logs import get_logger

log = get_logger("RemoteAdmin")


def send_remote_command(ctx: AppContext, ips: list[str], cmd: str, password: str, minutes: int = 10) -> OpResult:
    cmd = cmd.upper()
    if cmd not in DANGEROUS_COMMANDS | ADMIN_COMMANDS:
        return OpResult.failure(f"'{cmd}' is not a remote administration command.")
    if not ctx.identity.admin_public_key() or not ctx.identity.load().admin_private_key:
        return OpResult.failure("This machine has no admin signing key. Create one in I/O > Keys first.")
    net = NetworkService(ctx)
    default_port = port_config(ctx.settings.current()).listener_port
    targets, names = [], {}
    for ip in ips:
        dev = ctx.devices.get(ip)
        if not is_lan_address(ip) or not dev or not dev.get("hostname"):
            continue
        t = (ip, dev.get("port") or default_port)
        targets.append(t)
        names[t] = dev["hostname"]
    if not targets:
        return OpResult.failure("None of the selected devices are known agents. Run a LAN scan first.")
    client = net.client()
    results: dict[str, str] = {}
    try:
        if cmd in DANGEROUS_COMMANDS:  # open the time-boxed window first (also signed)
            opened = client.request_many(targets, "ENABLE_REMOTE", {"minutes": minutes}, timeout=4,
                                         agent_ids=names, admin_password=password)
            targets = [t for t in targets if opened[t].ok]
            for t, r in opened.items():
                if not r.ok:
                    results[t[0]] = f"window not opened: {r.error}"
        replies = client.request_many(targets, cmd, {"minutes": minutes}, timeout=4, agent_ids=names,
                                      admin_password=password) if targets else {}
    except IdentityError as exc:
        return OpResult.failure(str(exc))
    except NoKeyError:
        return OpResult.failure("No secret key configured.")
    for (ip, _), r in replies.items():
        results[ip] = "accepted" if r.ok else r.error
    n = sum(1 for v in results.values() if v in ("accepted",))
    log.warning("Remote command %s sent to %d device(s), %d accepted", cmd, len(ips), n)
    return OpResult(n > 0, f"{cmd}: accepted by {n} of {len(ips)} device(s).", {"results": results})
