"""File sorting (FS-006).  Plan first, then execute.

Changes from the old FileSorter
  * the destination folder is excluded from the scan, so the sorter can no longer
    process its own output;
  * only FILES move by default.  The old code also moved folders into
    "Directories"; that is still available (`include_directories=True`) but is
    now opt-in because it is a surprising default;
  * a name collision gets "name (1).ext" instead of overwriting or failing;
  * cancellation uses a token, not `signal.signal()` (which crashes when used
    from a web server thread);
  * `sort_repeat` honours the move/copy mode (it used to ignore it).
"""
from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

from ..context import AppContext
from ..logs import get_logger
from ..results import OpResult, Reporter
from .safety import is_protected_path, normalize_path, unique_path

log = get_logger("FileSorter")
SERIES_RE = re.compile(r"^(.*?)(?:(?:[sS]\d{1,2})?[eE]\d{1,2}|\d{1,2}x\d{1,2})")
SKIP_NAMES = {"desktop.ini", "thumbs.db"}


@dataclass
class SortPlan:
    kind: str
    root: str
    mode: str
    destination: str
    moves: list[dict] = field(default_factory=list)   # {src, dst, category}
    skipped: list[dict] = field(default_factory=list)

    def summary(self) -> dict:
        cats: dict[str, int] = {}
        for m in self.moves:
            cats[m["category"]] = cats.get(m["category"], 0) + 1
        return cats

    def to_dict(self, max_items: int = 200) -> dict:
        d = asdict(self)
        d.update(count=len(self.moves), by_category=self.summary(), truncated=len(self.moves) > max_items)
        d["moves"], d["skipped"] = self.moves[:max_items], self.skipped[:max_items]
        return d


class FileSorter:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    def _exts(self) -> dict[str, list[str]]:
        return self.ctx.settings.current()["BACKUP"]["extensions"]

    def _category(self, path: Path, exts: dict) -> str:
        suffix = path.suffix.lower()
        if "download" in suffix:
            return "Uncompleted Downloads"
        for cat, lst in exts.items():
            if suffix in [e.lower() for e in lst]:
                return cat
        return "Others"

    def _validate(self, root: str, mode: str) -> tuple[Path | None, str]:
        if mode not in ("move", "copy"):
            return None, "Mode must be 'move' or 'copy'."
        p = normalize_path(root)
        if not p.is_dir():
            return None, f"{p} is not a folder."
        if is_protected_path(p):
            return None, f"{p} is a system location and is refused."
        return p, ""

    # -- planning ----------------------------------------------------------------------
    def plan_rule_sort(self, root: str, mode: str = "move", include_directories: bool = False) -> OpResult:
        p, err = self._validate(root, mode)
        if not p:
            return OpResult.failure(err)
        folder = (f"Downloads-{time.strftime('%Y-%m-%d_%H%M%S')}" if p.name.lower() == "downloads" else "Sorted")
        dest_root = p / folder
        exts, taken = self._exts(), set()
        plan = SortPlan("rule", str(p), mode, str(dest_root))
        for entry in sorted(p.iterdir(), key=lambda e: e.name.lower()):
            if entry == dest_root or entry.name == "Sorted":
                plan.skipped.append({"path": str(entry), "reason": "output folder"})
            elif entry.is_symlink():
                plan.skipped.append({"path": str(entry), "reason": "symbolic link"})
            elif entry.name.lower() in SKIP_NAMES:
                plan.skipped.append({"path": str(entry), "reason": "system file"})
            elif entry.is_dir():
                if include_directories:
                    plan.moves.append({"src": str(entry), "category": "Directories",
                                       "dst": str(unique_path(dest_root / "Directories" / entry.name, taken))})
                else:
                    plan.skipped.append({"path": str(entry), "reason": "folder (not moved)"})
            elif entry.is_file():
                cat = self._category(entry, exts)
                plan.moves.append({"src": str(entry), "category": cat,
                                   "dst": str(unique_path(dest_root / cat / entry.name, taken))})
        return OpResult.success(f"{len(plan.moves)} item(s) to {mode}.", plan=plan)

    def plan_series_sort(self, root: str, mode: str = "move") -> OpResult:
        p, err = self._validate(root, mode)
        if not p:
            return OpResult.failure(err)
        exts = self._exts()
        media = {e.lower() for e in exts.get("Videos", []) + exts.get("Subtitles", [])}
        groups: dict[str, list[Path]] = {"Non-series": []}
        plan = SortPlan("series", str(p), mode, str(p))
        for f in sorted(p.iterdir(), key=lambda e: e.name.lower()):
            if f.is_symlink() or f.is_dir():
                plan.skipped.append({"path": str(f), "reason": "folder or link"})
            elif f.is_file() and f.suffix.lower() in media:
                m = SERIES_RE.match(f.name)
                if m:
                    title = m.group(1).replace(".", " ").replace("_", " ").strip().rstrip("-").strip().title()
                    groups.setdefault(title or "Non-series", []).append(f)
                else:
                    groups["Non-series"].append(f)
            else:
                plan.skipped.append({"path": str(f), "reason": "not a video/subtitle file"})
        taken: set[str] = set()
        for title, files in groups.items():
            for f in files:
                plan.moves.append({"src": str(f), "category": title,
                                   "dst": str(unique_path(p / title / f.name, taken))})
        return OpResult.success(f"{len(plan.moves)} media file(s) in {len([g for g in groups.values() if g])} group(s).",
                                plan=plan)

    # -- executing ------------------------------------------------------------------------
    def execute(self, plan: SortPlan, reporter: Reporter) -> OpResult:
        done, failed = 0, []
        total = len(plan.moves)
        for i, mv in enumerate(plan.moves, 1):
            if reporter.cancelled:
                reporter.log(f"Stopped after {i - 1}/{total} items.", "warning")
                break
            src, dst = Path(mv["src"]), Path(mv["dst"])
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if plan.mode == "copy":
                    (shutil.copytree if src.is_dir() else shutil.copy2)(src, dst)
                else:
                    shutil.move(str(src), str(dst))
                done += 1
            except OSError as exc:
                failed.append({"path": str(src), "error": exc.strerror or str(exc)})
                log.error("Failed to process %s: %s", src, exc)
            reporter.progress(i, total, src.name)
        log.info("SUCCESS: sort finished (%d/%d)", done, total)
        return OpResult(True, f"{done} of {total} item(s) {'copied' if plan.mode == 'copy' else 'moved'}.",
                        {"total": total, "done": done, "failed": failed, "cancelled": reporter.cancelled})
