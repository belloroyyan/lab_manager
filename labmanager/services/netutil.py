"""Tiny network helpers shared by discovery, telemetry and the listener."""
from __future__ import annotations

import socket


def local_ip() -> str | None:
    """Address of the interface used for outbound traffic.

    A UDP "connect" sends no packet; it only asks the OS which route it would use.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
