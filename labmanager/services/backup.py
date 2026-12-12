"""Backups (FS-007, FS-008, FUNC-007, FUNC-008, FUNC-009).

Design change worth understanding
---------------------------------
The old engine copied every file into a "staging" folder, zipped the folder,
then deleted the staging folder (and at the start of each run deleted any
staging folder left from before!).  Copying twice is slow, and deleting a
folder you did not just create is dangerous.

Now files are streamed straight into a zip named `*.partial`.  When the zip is
finished it is *verified*, and only then renamed to its final name (an atomic
rename).  If anything fails, the partial/failed file is kept for diagnosis
and nothing else on disk is touched.  There is no staging folder at all.
The archive layout (`Backup_<name>/...` plus `info.json`) is unchanged.
"""
from __future__ import annotations

import json
import os
import time
import zipfile
from dataclasses import dataclass, field, asdict
from pathlib import Path, PurePosixPath
from typing import Iterator

import pyzipper

from ..context import AppContext
from ..logs import get_logger
from ..results import OpResult, Reporter
from .safety import format_bytes, is_protected_path, is_within, normalize_path

log = get_logger("BackupManager")
MAX_PLAN_FILES = 200_000


@dataclass
class SourcePlan:
    path: str
    name: str
    arc_prefix: str
    kind: str          # VENV | DATA_DIR
    files: int = 0
    bytes: int = 0
    skipped: int = 0
    empty: int = 0


@dataclass
class BackupPlan:
    sources: list[SourcePlan]
    destination: str
    encrypted: bool
    total_files: int = 0
    total_bytes: int = 0
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    skip_rules: bool = True

    def to_dict(self) -> dict:
        d = asdict(self)
        d["total_size"] = format_bytes(self.total_bytes)
        return d


@dataclass
class _Entry:
    path: Path
    status: str        # file | skipped | empty | error
    reason: str = ""
    size: int = 0


class BackupService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    # -- configuration is read fresh each time (ARCH-002) -------------------
    def _cfg(self) -> dict:
        return self.ctx.settings.current()["BACKUP"]

    def default_destination(self) -> Path:
        raw = self._cfg()["default_destination"]
        p = Path(raw)
        return p if p.is_absolute() else self.ctx.paths.workspace / raw

    # -- walking ----------------------------------------------------------------
    def _walk(self, source: Path, exclude: list[Path]) -> Iterator[_Entry]:
        cfg = self._cfg()
        skip = bool(cfg["skip"])
        ignored = {n.lower() for n in cfg["ignored_folders"]}
        forbidden = {e.lower() for e in cfg["forbidden_extensions"]}
        for root, dirs, files in os.walk(source, followlinks=False):
            rootp = Path(root)
            kept = []
            for d in dirs:
                dp = rootp / d
                if dp.is_symlink():
                    yield _Entry(dp, "skipped", "symbolic link")
                elif any(dp.resolve() == x for x in exclude):
                    continue  # never back up the folder we are writing into
                elif skip and d.lower() in ignored:
                    yield _Entry(dp, "skipped", "ignored folder")
                else:
                    kept.append(d)
            dirs[:] = kept
            if not kept and not files and rootp != source:
                yield _Entry(rootp, "empty", "empty folder")
            for f in files:
                fp = rootp / f
                if fp.is_symlink():
                    yield _Entry(fp, "skipped", "symbolic link")
                elif skip and fp.suffix.lower() in forbidden:
                    yield _Entry(fp, "skipped", "forbidden extension")
                else:
                    try:
                        size = fp.stat().st_size
                    except OSError as exc:
                        yield _Entry(fp, "error", str(exc))
                        continue
                    yield _Entry(fp, "empty" if size == 0 else "file", "empty file" if size == 0 else "", size)

    # -- planning (nothing is written) ----------------------------------------------------
    def plan(self, sources: list[str], destination: str | None = None, encrypted: bool = False,
             allow_system_roots: bool = False, reporter: Reporter | None = None,
             *, audit: bool = True) -> BackupPlan:
        dest = normalize_path(destination) if destination else self.default_destination().resolve()
        plan = BackupPlan([], str(dest), encrypted, skip_rules=bool(self._cfg()["skip"]))
        if not sources:
            plan.errors.append("No source folders were given.")
            if audit:
                self.ctx.events.emit("backup.plan_created", {"sources": 0, "files": 0,
                                                              "encrypted": bool(encrypted)})
            return plan
        used: set[str] = set()
        for raw in sources:
            p = normalize_path(raw)
            if not p.exists():
                plan.errors.append(f"{p} does not exist.")
                continue
            if not p.is_dir():
                plan.errors.append(f"{p} is not a folder.")
                continue
            if is_protected_path(p) and not allow_system_roots:
                plan.errors.append(f"{p} is a system location and is refused. "
                                   "Choose a specific folder (or enable the override).")
                continue
            if is_within(dest, p):
                plan.warnings.append(f"The destination is inside {p.name}; it will be excluded from the backup.")
            prefix, n = f"Backup_{p.name or 'root'}", 2
            while prefix.lower() in used:       # two sources with the same folder name
                prefix = f"Backup_{p.name}_{n}"
                n += 1
            used.add(prefix.lower())
            sp = SourcePlan(str(p), p.name, prefix, "VENV" if (p / "pyvenv.cfg").exists() else "DATA_DIR")
            for e in self._walk(p, [dest]):
                if reporter and reporter.cancelled:
                    break
                if e.status == "file":
                    sp.files += 1
                    sp.bytes += e.size
                elif e.status == "skipped":
                    sp.skipped += 1
                elif e.status == "empty":
                    sp.empty += 1
                if sp.files + sp.skipped + sp.empty > MAX_PLAN_FILES:
                    plan.truncated = True
                    break
            plan.sources.append(sp)
        plan.total_files = sum(s.files for s in plan.sources)
        plan.total_bytes = sum(s.bytes for s in plan.sources)
        if plan.truncated:
            plan.warnings.append("The folder is very large; the figures above are an estimate.")
        if plan.total_bytes > 20 * 1024 ** 3:
            plan.warnings.append(f"This backup is large ({format_bytes(plan.total_bytes)}).")
        free = self._free_space(dest)
        if free is not None and plan.total_bytes > free:
            plan.warnings.append(f"Destination has {format_bytes(free)} free but the data is "
                                 f"{format_bytes(free)} (compression may help).")
        if audit:
            self.ctx.events.emit("backup.plan_created", {"sources": len(plan.sources), "files": plan.total_files,
                                                         "encrypted": bool(encrypted), "valid": not bool(plan.errors)})
        return plan

    @staticmethod
    def _free_space(dest: Path) -> int | None:
        probe = dest
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            import shutil
            return shutil.disk_usage(probe).free
        except OSError:
            return None

    # -- running ------------------------------------------------------------------------------
    def run(self, plan: BackupPlan, password: str | None, reporter: Reporter) -> OpResult:
        self.ctx.events.emit("backup.executed", {"sources": len(plan.sources), "files_planned": plan.total_files,
                                                 "encrypted": bool(password)})
        if plan.errors and not plan.sources:
            return OpResult.failure("Nothing to back up: " + " ".join(plan.errors))
        dest = Path(plan.destination)
        dest.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time())
        final = dest / f"lab_system_backup_{stamp}.zip"
        n = 1
        while final.exists():
            final = dest / f"lab_system_backup_{stamp}_{n}.zip"
            n += 1
        partial = final.with_name(final.name + ".partial")
        manifest: dict = {"version": 2, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "encrypted": bool(password), "sources": {}, "skipped": [], "empty": [], "errors": []}
        start, copied, done_bytes = time.time(), 0, 0
        total = max(1, plan.total_files)
        try:
            zf = (pyzipper.AESZipFile(partial, "w", compression=pyzipper.ZIP_DEFLATED,
                                      encryption=pyzipper.WZ_AES, strict_timestamps=False)
                  if password else
                  zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED, strict_timestamps=False))
            if password:
                zf.setpassword(password.encode("utf-8"))
            with zf:
                for sp in plan.sources:
                    src = Path(sp.path)
                    info = {"path": sp.path, "kind": sp.kind, "arc_prefix": sp.arc_prefix, "files": 0, "bytes": 0}
                    manifest["sources"][sp.name] = info
                    reporter.log(f"Archiving {src} ...")
                    for e in self._walk(src, [dest.resolve()]):
                        if reporter.cancelled:
                            raise _Cancelled()
                        rec = {"source": sp.name, "path": str(e.path), "reason": e.reason}
                        if e.status == "skipped":
                            manifest["skipped"].append(rec)
                        elif e.status == "empty":
                            manifest["empty"].append(rec)
                        elif e.status == "error":
                            manifest["errors"].append(rec)
                        else:
                            rel = e.path.relative_to(src)
                            try:
                                zf.write(e.path, arcname=str(PurePosixPath(sp.arc_prefix, *rel.parts)))
                                copied += 1
                                done_bytes += e.size
                                info["files"] += 1
                                info["bytes"] += e.size
                            except (OSError, ValueError) as exc:   # unreadable/locked file: record, carry on
                                manifest["errors"].append({**rec, "reason": str(exc)})
                                log.warning("Could not archive %s: %s", e.path, exc)
                            reporter.progress(min(copied, total), total, e.path.name)
                manifest["op_time"] = round(time.time() - start, 3)
                manifest["total_files"] = copied
                zf.writestr("info.json", json.dumps(manifest, indent=4))
        except _Cancelled:
            partial.unlink(missing_ok=True)
            return OpResult.failure("Backup cancelled. No archive was kept.")
        except OSError as exc:
            log.error("Backup failed: %s (partial kept at %s)", exc, partial)
            return OpResult.failure(f"Backup failed: {exc}. The partial file was kept: {partial}")

        if copied == 0:
            partial.unlink(missing_ok=True)
            return OpResult.failure("Backup cancelled: no files qualified (all empty or excluded).")
        if not self._verify(partial, password, copied + 1):
            failed = final.with_name(final.name + ".failed")
            os.replace(partial, failed)
            log.error("Backup verification FAILED; kept %s", failed)
            return OpResult.failure(f"Verification failed. The archive was kept for diagnosis: {failed}")
        os.replace(partial, final)  # atomic: a half-written archive never has the final name
        log.info("SUCCESS: backup %s (%d files)", final, copied)
        data = {"archive": str(final), "files": copied, "bytes": done_bytes, "skipped": len(manifest["skipped"]),
                "empty": len(manifest["empty"]), "errors": manifest["errors"][:50], "error_count": len(manifest["errors"]),
                "seconds": manifest["op_time"], "encrypted": bool(password)}
        res = OpResult.success(f"Backup created and verified: {final.name}", **data)
        if manifest["errors"]:
            res.warnings.append(f"{len(manifest['errors'])} file(s) could not be read and were skipped.")
        return res

    @staticmethod
    def _verify(path: Path, password: str | None, expected_entries: int) -> bool:
        """Re-open the finished archive WITH the password and check every CRC.
        (The old check opened encrypted archives without the password, so it
        always reported a failure for them.)"""
        try:
            with (pyzipper.AESZipFile(path, "r") if password else zipfile.ZipFile(path, "r")) as z:
                if password:
                    z.setpassword(password.encode("utf-8"))
                return z.testzip() is None and len(z.namelist()) == expected_entries
        except Exception as exc:
            log.error("Verification error: %s", exc)
            return False

    def list_backups(self) -> list[dict]:
        d = self.default_destination()
        if not d.exists():
            return []
        out = [{"name": f.name, "bytes": f.stat().st_size, "size": format_bytes(f.stat().st_size),
                "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(f.stat().st_mtime))}
               for f in d.iterdir() if f.is_file() and ".zip" in f.suffixes + [f.suffix]]
        return sorted(out, key=lambda x: x["modified"], reverse=True)


class _Cancelled(Exception):
    pass
