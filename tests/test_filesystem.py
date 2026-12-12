import json, os, time, zipfile
from pathlib import Path
import pyzipper, pytest
from labmanager.results import ListReporter
from labmanager.services.backup import BackupService
from labmanager.services.cleanup import CleanupService
from labmanager.services.file_sorter import FileSorter
from labmanager.services.safety import parse_path_list, is_protected_path


def mk(p: Path, text="data"):
    p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text); return p


# ---------------- backup ----------------
def test_backup_multi_source_manifest_spaces_and_exclusions(ctx, tmp_path):
    a = tmp_path / "My Documents"; b = tmp_path / "other" / "My Documents"      # same folder name, path with spaces
    mk(a / "x.txt"); mk(a / "run.exe"); mk(a / "node_modules" / "m.js"); mk(a / "empty.txt", "")
    mk(b / "y.txt")
    svc = BackupService(ctx)
    plan = svc.plan([str(a), str(b)])
    assert not plan.errors and plan.total_files == 2
    assert {s.arc_prefix for s in plan.sources} == {"Backup_My Documents", "Backup_My Documents_2"}
    res = svc.run(plan, None, ListReporter())
    assert res.ok, res.message
    z = zipfile.ZipFile(res.data["archive"])
    names = z.namelist()
    assert "Backup_My Documents/x.txt" in names and "Backup_My Documents_2/y.txt" in names
    m = json.loads(z.read("info.json"))
    reasons = {s["reason"] for s in m["skipped"]}
    assert {"forbidden extension", "ignored folder"} <= reasons and len(m["empty"]) == 1
    # FUNC-007: skipped entries from the FIRST source survive when a second source is processed
    assert any(s["source"] == "My Documents" for s in m["skipped"])


def test_backup_encrypted_verifies_and_needs_password(ctx, tmp_path):
    src = tmp_path / "s"; mk(src / "f.txt", "secret")
    svc = BackupService(ctx)
    res = svc.run(svc.plan([str(src)], encrypted=True), "hunter2", ListReporter())
    assert res.ok and res.data["encrypted"]
    with pyzipper.AESZipFile(res.data["archive"]) as z:
        z.setpassword(b"hunter2"); assert z.read("Backup_s/f.txt") == b"secret"
    assert not list(Path(res.data["archive"]).parent.glob("*.partial"))


def test_backup_refuses_system_root_and_missing(ctx, tmp_path):
    plan = BackupService(ctx).plan([str(Path(tmp_path.anchor)), str(tmp_path / "nope")])
    assert len(plan.errors) == 2 and not plan.sources


def test_backup_destination_inside_source_is_excluded(ctx, tmp_path):
    src = tmp_path / "s"; mk(src / "f.txt"); dest = src / "out"
    svc = BackupService(ctx)
    plan = svc.plan([str(src)], destination=str(dest))
    assert plan.warnings
    res = svc.run(plan, None, ListReporter())
    assert res.ok and not any("out/" in n for n in zipfile.ZipFile(res.data["archive"]).namelist())


def test_backup_no_files_and_cancel(ctx, tmp_path):
    src = tmp_path / "s"; mk(src / "only.exe")
    svc = BackupService(ctx)
    assert not svc.run(svc.plan([str(src)]), None, ListReporter()).ok
    mk(src / "f.txt")
    rep = ListReporter(); rep.cancel_token.cancel()
    r = svc.run(svc.plan([str(src)]), None, rep)
    assert not r.ok and not list(Path(svc.plan([str(src)]).destination).glob("*.partial"))


def test_backup_skip_false_includes_everything(ctx, tmp_path):
    ctx.settings.set_path("BACKUP.skip", "false")
    src = tmp_path / "s"; mk(src / "a.exe")
    assert BackupService(ctx).plan([str(src)]).total_files == 1


def test_parse_path_list_keeps_spaces():
    assert parse_path_list('C:\\Users\\Alice\\My Documents\n"D:\\Data Files";E:\\x') == \
        ["C:\\Users\\Alice\\My Documents", "D:\\Data Files", "E:\\x"]


# ---------------- sorter ----------------
def test_sorter_files_only_excludes_output_and_handles_collisions(ctx, tmp_path):
    r = tmp_path / "dl"; mk(r / "a.jpg"); mk(r / "b.pdf"); mk(r / "c.weird"); mk(r / "sub" / "keep.txt")
    mk(r / "Sorted" / "Images" / "a.jpg")                  # pre-existing output with a clashing name
    fs = FileSorter(ctx)
    plan = fs.plan_rule_sort(str(r)).data["plan"]
    cats = plan.summary(); assert cats == {"Images": 1, "Documents": 1, "Others": 1}
    assert not any("sub" in m["src"] or "Sorted" in m["src"] for m in plan.moves)
    res = fs.execute(plan, ListReporter())
    assert res.ok and (r / "Sorted" / "Images" / "a (1).jpg").exists() and (r / "sub" / "keep.txt").exists()
    assert (r / "Sorted" / "Images" / "a.jpg").exists()   # original NOT overwritten


def test_sorter_dirs_opt_in_and_copy_mode(ctx, tmp_path):
    r = tmp_path / "d"; mk(r / "f.txt"); mk(r / "folder" / "x.txt")
    fs = FileSorter(ctx)
    plan = fs.plan_rule_sort(str(r), "copy", include_directories=True).data["plan"]
    assert "Directories" in plan.summary()
    fs.execute(plan, ListReporter())
    assert (r / "f.txt").exists() and (r / "Sorted" / "Documents" / "f.txt").exists()


def test_sorter_dry_plan_changes_nothing_and_rejects_bad_input(ctx, tmp_path):
    r = tmp_path / "d"; mk(r / "f.txt")
    FileSorter(ctx).plan_rule_sort(str(r))
    assert [p.name for p in r.iterdir()] == ["f.txt"]
    assert not FileSorter(ctx).plan_rule_sort(str(tmp_path / "missing")).ok
    assert not FileSorter(ctx).plan_rule_sort(str(r), "delete").ok
    assert not FileSorter(ctx).plan_rule_sort(tmp_path.anchor).ok


def test_series_sort(ctx, tmp_path):
    r = tmp_path / "tv"
    for n in ("Show.Name.S01E01.mkv", "Show.Name.S01E02.mkv", "Show.Name.S01E01.srt", "movie.mp4", "notes.txt"):
        mk(r / n)
    fs = FileSorter(ctx)
    plan = fs.plan_series_sort(str(r), "move").data["plan"]
    assert plan.summary() == {"Non-series": 1, "Show Name": 3}
    fs.execute(plan, ListReporter())
    assert (r / "Show Name" / "Show.Name.S01E02.mkv").exists() and (r / "notes.txt").exists()


# ---------------- cleanup ----------------
def test_temp_cleanup_age_exclude_symlink_and_isolation(ctx, tmp_path):
    temp = tmp_path / "faketemp"; outside = mk(tmp_path / "outside" / "precious.txt")
    old = mk(temp / "old.tmp"); new = mk(temp / "new.tmp"); keep = mk(temp / "keep.lock")
    olddir = mk(temp / "olddir" / "f.txt")
    past = time.time() - 72 * 3600
    for p in (old, olddir, olddir.parent, keep): os.utime(p, (past, past))
    link = temp / "link"
    try: link.symlink_to(outside.parent, target_is_directory=True); os.utime(link, (past, past), follow_symlinks=False)
    except OSError: pass
    ctx.settings.set_path("CLEANUP.exclude_patterns", "*.lock")
    svc = CleanupService(ctx, temp_dir=temp)
    plan = svc.plan_temp_cleanup()
    names = {Path(i.path).name for i in plan.items}
    assert names >= {"old.tmp", "olddir"} and "new.tmp" not in names and "keep.lock" not in names
    assert plan.skipped_recent == 1 and plan.skipped_excluded == 1
    assert old.exists()                                   # planning deleted nothing
    res = svc.execute_cleanup(plan, ListReporter())
    assert not old.exists() and not olddir.parent.exists() and new.exists() and keep.exists()
    assert outside.exists()                               # symlink removed, target untouched
    assert res.data["removed"] == len(plan.items)


def test_temp_cleanup_refuses_protected_extra_path(ctx, tmp_path):
    ctx.settings.set_path("CLEANUP.extra_paths", tmp_path.anchor)
    plan = CleanupService(ctx, temp_dir=tmp_path / "t").plan_temp_cleanup()
    assert plan.warnings and not plan.items


def test_large_files_preserve_paths_exclude_review_and_manifest(ctx, tmp_path):
    s = tmp_path / "src"
    (s / "a").mkdir(parents=True); (s / "b").mkdir()
    for p in (s / "a" / "big.bin", s / "b" / "big.bin"): p.write_bytes(b"x" * 2_000_000)
    mk(s / "small.txt")
    svc = CleanupService(ctx)
    plan = svc.plan_large_files(str(s), 1, "move").data["plan"]
    assert len(plan.items) == 2 and len({i["dest"] for i in plan.items}) == 2
    svc.execute_large_files(plan, ListReporter())
    rev = s / "large_files_review"
    assert (rev / "a" / "big.bin").exists() and (rev / "b" / "big.bin").exists() and (rev / "manifest.json").exists()
    assert svc.plan_large_files(str(s), 1, "move").data["plan"].items == []      # second run ignores review folder


def test_disk_usage(ctx, tmp_path):
    base = tmp_path / "du"
    mk(base / "d1" / "f", "x" * 100); mk(base / "d2" / "f", "x" * 10)
    r = CleanupService(ctx).top_space_consumers(str(base), 5, ListReporter())
    assert r.ok and r.data["rows"][0]["path"].endswith("d1") and r.data["rows"][0]["percent"] == 100
