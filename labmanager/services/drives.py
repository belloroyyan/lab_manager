"""List drives.  Windows uses the Win32 API; other systems fall back to psutil (for development/testing)."""
from __future__ import annotations

import shutil
import string

import psutil

from .. import sysutil


def get_drives(include_fixed: bool = True, include_removable: bool = True) -> list[dict]:
    drives: list[dict] = []
    if sysutil.IS_WINDOWS:
        import ctypes
        k32 = ctypes.windll.kernel32
        mask = k32.GetLogicalDrives()
        for letter in string.ascii_uppercase:
            if mask & 1:
                root = f"{letter}:/"
                kind = k32.GetDriveTypeW(root)
                if (kind == 2 and include_removable) or (kind == 3 and include_fixed):
                    try:
                        buf = ctypes.create_unicode_buffer(1024)
                        k32.GetVolumeInformationW(ctypes.c_wchar_p(root), buf, 1024, None, None, None, None, 0)
                        total, _, free = shutil.disk_usage(root)
                        drives.append({"letter": root, "name": buf.value or "NO_LABEL",
                                       "type": "REMOVABLE" if kind == 2 else "FIXED",
                                       "total_gb": round(total / 1024 ** 3, 2), "free_gb": round(free / 1024 ** 3, 2)})
                    except OSError:
                        pass       # locked / not ready: skip this drive, keep listing the others
            mask >>= 1
        return drives
    for part in psutil.disk_partitions(all=False):
        try:
            u = psutil.disk_usage(part.mountpoint)
            drives.append({"letter": part.mountpoint, "name": part.device, "type": "FIXED",
                           "total_gb": round(u.total / 1024 ** 3, 2), "free_gb": round(u.free / 1024 ** 3, 2)})
        except OSError:
            continue
    return drives
