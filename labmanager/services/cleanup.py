"""Cleanup operations (FS-001, FS-004, FS-005, UX-003).

Every destructive action is split in two:
    plan_*()      look, count, measure, change NOTHING;
    execute_*()   perform exactly the plan that was shown.
The user interface shows the plan and asks for a typed confirmation in between.
"""
from __future__ import annotations

import fnmatch
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

from ..context import AppContext
from ..logs import get_logger
from ..results import OpResult, Reporter
from .safety import format_bytes, is_protected_path, tree_stats, normalize_path, unique_path, is_within

log = get_logger("CleanupManager")
REVIEW_DIR_NAME = "large_files_review"


@dataclass
class CleanupItem:
    path: str
    bytes: int
    is_dir: bool
    age_hours: float


@dataclass
class CleanupPlan:
    targets: list[str]
    items: list[CleanupItem] = field(default_factory=list)
    skipped_recent: int = 0
    skipped_excluded: int = 0
    unreadable: int = 0
    min_age_hours: float = 24
    warnings: list[str] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(i.bytes for i in self.items)

    def to_dict(self, max_items: int = 200) -> dict:
        d = asdict(self)
        d["items"] = d["items"][:max_items]
        d.update(count=len(self.items), total_bytes=self.total_bytes, total_size=format_bytes(self.total_bytes),
                 truncated=len(self.items) > max_items)
        return d


@dataclass
class LargeFilePlan:
    source: str
    review_folder: str
    mode: str
    min_size_mb: float
    items: list[dict] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(i["bytes"] for i in self.items)

    def to_dict(self, max_items: int = 200) -> dict:
        return {"source": self.source, "review_folder": self.review_folder, "mode": self.mode,
                "min_size_mb": self.min_size_mb, "items": self.items[:max_items], "count": len(self.items),
                "total_bytes": self.total_bytes, "total_size": format_bytes(self.total_bytes),
                "truncated": len(self.items) > max_items}


class CleanupService:
    def __init__(self, ctx: AppContext, temp_dir: Path | None = None):
        self.ctx = ctx
        self.temp_dir = Path(temp_dir) if temp_dir else Path(tempfile.gettempdir())

    # -- disk usage ---------------------------------------------------------------
    def top_space_consumers(self, path: str | None, top_n: int, reporter: Reporter) -> OpResult:
        base = normalize_path(path) if path else Path.home()
        if not base.is_dir():
            return OpResult.failure(f"{base} is not a folder.")
        ignored = {n.lower() for n in self.ctx.settings.current()["BACKUP"]["ignored_folders"]}
        try:
            children = [c for c in base.iterdir() if c.is_dir() and not c.is_symlink() and c.name.lower() not in ignored]
        except PermissionError:
            return OpResult.failure(f"Permission denied reading {base}.")
        rows = []
        for i, c in enumerate(children, 1):
            if reporter.cancelled:
                return OpResult.failure("Cancelled.")
            size, _, _ = tree_stats(c, reporter)
            rows.append({"path": str(c), "bytes": size, "size": format_bytes(size)})
            reporter.progress(i, len(children), c.name)
        rows.sort(key=lambda r: r["bytes"], reverse=True)
        top = rows[:top_n]
        biggest = top[0]["bytes"] if top else 0
        for r in top:
            r["percent"] = int(r["bytes"] / biggest * 100) if biggest else 0
        return OpResult.success(f"Analysed {len(rows)} folder(s) in {base}.", base=str(base), rows=top)

    # -- temp files ------------------------------------------------------------------
    def plan_temp_cleanup(self, min_age_hours: float | None = None, reporter: Reporter | None = None,
                          *, audit: bool = True) -> CleanupPlan:
        s = self.ctx.settings.current()["CLEANUP"]
        age = s["min_age_hours"] if min_age_hours is None else float(min_age_hours)
        patterns = [p.lower() for p in s["exclude_patterns"]]
        targets = [self.temp_dir] + [normalize_path(p) for p in s["extra_paths"]]
        plan = CleanupPlan([str(t) for t in targets], min_age_hours=age)
        now = time.time()
        for target in targets:
            if is_protected_path(target):
                plan.warnings.append(f"{target} is a protected system location and was skipped.")
                continue
            if not target.is_dir():
                plan.warnings.append(f"{target} does not exist or is not a folder.")
                continue
            try:
                entries = list(target.iterdir())
            except OSError as exc:
                plan.warnings.append(f"Could not read {target}: {exc}")
                continue
            for entry in entries:
                if reporter and reporter.cancelled:
                    return plan
                if any(fnmatch.fnmatch(entry.name.lower(), p) for p in patterns):
                    plan.skipped_excluded += 1
                    continue
                try:
                    if entry.is_symlink():
                        size, newest = 0, entry.lstat().st_mtime
                    elif entry.is_dir():
                        size, newest, _ = tree_stats(entry)
                        newest = max(newest, entry.stat().st_mtime)
                    else:
                        st = entry.stat()
                        size, newest = st.st_size, st.st_mtime
                except OSError:
                    plan.unreadable += 1
                    continue
                age_h = (now - newest) / 3600
                if age_h < age:
                    plan.skipped_recent += 1
                    continue
                plan.items.append(CleanupItem(str(entry), size, entry.is_dir() and not entry.is_symlink(), round(age_h, 1)))
        if audit:
            self.ctx.events.emit("cleanup.plan_created", {"kind": "temporary_files", "items": len(plan.items),
                                                           "min_age_hours": age})
        return plan

    def execute_cleanup(self, plan: CleanupPlan, reporter: Reporter) -> OpResult:
        self.ctx.events.emit("cleanup.executed", {"kind": "temporary_files", "items_planned": len(plan.items)})
        allowed = [Path(t).resolve() for t in plan.targets]
        removed, freed, failed = 0, 0, []
        for n, item in enumerate(plan.items, 1):
            if reporter.cancelled:
                break
            p = Path(item.path)
            # Safety re-check: only DIRECT children of a planned target are ever deleted.
            if p.parent.resolve() not in allowed:
                failed.append({"path": item.path, "error": "outside the planned folders"})
                continue
            try:
                if p.is_symlink() or p.is_file():
                    p.unlink()
                elif p.is_dir():
                    errors: list[str] = []
                    shutil.rmtree(p, onerror=lambda f, path, exc: errors.append(str(path)))
                    if errors:
                        failed.append({"path": item.path, "error": f"{len(errors)} item(s) in use or protected"})
                        continue
                removed += 1
                freed += item.bytes
            except OSError as exc:
                failed.append({"path": item.path, "error": exc.strerror or str(exc)})
            reporter.progress(n, len(plan.items), p.name)
        log.info("SUCCESS: temp cleanup removed %d items (%d bytes), %d failed", removed, freed, len(failed))
        res = OpResult(True, f"Removed {removed} item(s), freed {format_bytes(freed)}; {len(failed)} could not be removed.",
                       {"removed": removed, "freed_bytes": freed, "failed": failed[:100]})
        if reporter.cancelled:
            res.warnings.append("Cancelled before finishing.")
        return res

    # -- recycle bin (Windows) ---------------------------------------------------------------
    def recycle_bin_info(self) -> OpResult:
        if sys.platform != "win32":
            return OpResult.failure("The Recycle Bin is only available on Windows.")
        import ctypes
        from ctypes import wintypes

        class Info(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_int64), ("i64NumItems", ctypes.c_int64)]
        info = Info(ctypes.sizeof(Info))
        rc = ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info))
        if rc != 0:
            return OpResult.failure("Could not read the Recycle Bin.")
        return OpResult.success(f"{info.i64NumItems} item(s), {format_bytes(info.i64Size)}",
                                items=int(info.i64NumItems), bytes=int(info.i64Size))

    def empty_recycle_bin(self) -> OpResult:
        """Call only AFTER the operator confirmed (the UI shows the size first)."""
        if sys.platform != "win32":
            return OpResult.failure("The Recycle Bin is only available on Windows.")
        import ctypes
        flags = 0x1 | 0x2 | 0x4  # no confirm dialog, no progress UI, no sound (we confirmed already)
        rc = ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, flags) & 0xFFFFFFFF
        if rc == 0:
            log.info("SUCCESS: Recycle Bin emptied")
            return OpResult.success("Recycle Bin emptied.")
        if rc == 0x8000FFFF:  # E_UNEXPECTED is returned when it is already empty
            return OpResult.success("Recycle Bin is already empty.")
        return OpResult.failure(f"Could not empty the Recycle Bin (code {rc:#x}).")

    # -- large files ------------------------------------------------------------------------
    def plan_large_files(self, source: str, min_size_mb: float = 100, mode: str = "move",
                         reporter: Reporter | None = None, *, audit: bool = True) -> OpResult:
        src = normalize_path(source)
        if mode not in ("move", "copy"):
            return OpResult.failure("Mode must be 'move' or 'copy'.")
        if not src.is_dir():
            return OpResult.failure(f"{src} is not a folder.")
        if is_protected_path(src):
            return OpResult.failure(f"{src} is a system location and is refused.")
        review = src / REVIEW_DIR_NAME
        ignored = {n.lower() for n in self.ctx.settings.current()["BACKUP"]["ignored_folders"]} | {REVIEW_DIR_NAME}
        threshold = float(min_size_mb) * 1024 * 1024
        plan = LargeFilePlan(str(src), str(review), mode, float(min_size_mb))
        taken: set[str] = set()
        # Snapshot first, move later: we never change the tree we are still walking (FS-004)
        for root, dirs, files in os.walk(src, followlinks=False):
            if reporter and reporter.cancelled:
                return OpResult.failure("Cancelled.")
            dirs[:] = [d for d in dirs if d.lower() not in ignored and not (Path(root) / d).is_symlink()]
            for f in files:
                fp = Path(root) / f
                try:
                    if fp.is_symlink() or fp.stat().st_size < threshold:
                        continue
                    size = fp.stat().st_size
                except OSError:
                    continue
                rel = fp.relative_to(src)         # keep folder context (FS-005)
                dest = unique_path(review / rel, taken)
                plan.items.append({"src": str(fp), "dest": str(dest), "bytes": size, "size": format_bytes(size)})
        if audit:
            self.ctx.events.emit("cleanup.plan_created", {"kind": "large_files", "items": len(plan.items),
                                                           "mode": mode, "min_size_mb": float(min_size_mb)})
        return OpResult.success(f"{len(plan.items)} file(s) of {min_size_mb} MB or more.", plan=plan)

    def execute_large_files(self, plan: LargeFilePlan, reporter: Reporter) -> OpResult:
        self.ctx.events.emit("cleanup.executed", {"kind": "large_files", "items_planned": len(plan.items),
                                                  "mode": plan.mode})
        done, failed, manifest_rows = 0, [], []
        for n, it in enumerate(plan.items, 1):
            if reporter.cancelled:
                break
            src, dest = Path(it["src"]), Path(it["dest"])
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                (shutil.move if plan.mode == "move" else shutil.copy2)(str(src), str(dest))
                done += 1
                manifest_rows.append({"original": str(src), "now": str(dest), "bytes": it["bytes"], "mode": plan.mode})
                reporter.log(f"{'Moved' if plan.mode == 'move' else 'Copied'}: {src.name} ({it['size']})")
            except OSError as exc:
                failed.append({"path": str(src), "error": exc.strerror or str(exc)})
            reporter.progress(n, len(plan.items), src.name)
        if manifest_rows:  # a record of where everything came from
            mpath = Path(plan.review_folder) / "manifest.json"
            old = []
            try:
                old = json.loads(mpath.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
            mpath.write_text(json.dumps(old + manifest_rows, indent=2), encoding="utf-8")
        return OpResult(True, f"{done} file(s) {'moved' if plan.mode == 'move' else 'copied'} to {plan.review_folder}",
                        {"done": done, "failed": failed})
