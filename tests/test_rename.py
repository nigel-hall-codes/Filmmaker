r"""End-to-end check of rename, with a local folder in place of Google Drive.

Run: .venv\Scripts\python.exe tests\test_rename.py   (needs rclone on PATH)
"""

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from datetime import date
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
from footage import backup, catalog, describe, names, rename  # noqa: E402
from footage.config import Config  # noqa: E402
from footage.importlog import ImportLog  # noqa: E402

HERE = Path(tempfile.mkdtemp(prefix="rename_test_"))
LIB, DRIVE = HERE / "lib", HERE / "drive"
cfg = Config("OsmoNano", LIB, 0.8, date(2026, 1, 1), {}, str(DRIVE))
A, B, C = "DJI_20261028152335_0214_D", "DJI_20261028152642_0215_D", "DJI_20700411111456_0002_D"


def on_error(func, path, _):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def original(rel: str, data: bytes) -> None:
    p = LIB / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.chmod(p, stat.S_IREAD)  # as ingest leaves them
    log.add(p.name, len(data), hashlib.sha256(data).hexdigest(), rel, None)


def sidecar(cid: str, shot_at: str | None, title: str | None) -> None:
    data = {"clip": cid, "shot_at": shot_at, "folder": "x", "probe": {"duration": 10},
            "frames": {"items": []}, "transcript": {"segments": []},
            "descriptions": {"claude-haiku-5-5": {"title": title, "tags": []}} if title else {}}
    (cfg.pipeline_dir / "sidecars").mkdir(parents=True, exist_ok=True)
    (cfg.pipeline_dir / "sidecars" / f"{cid}.json").write_text(json.dumps(data), encoding="utf-8")


def files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and "_pipeline" not in p.parts}


log = ImportLog(cfg.pipeline_dir / "imports.db")
for ext, data in ((".MP4", b"video A"), (".LRF", b"preview A")):
    original(f"2026/2026-10-28/{A}{ext}", data)
for ext, data in ((".THM", b"thm A"), (".SCR", b"scr A")):
    original(f"2026/2026-10-28/thumbs/{A}{ext}", data)
original(f"2026/2026-10-28/{B}.MP4", b"video B")
original(f"Undated/{C}.MP4", b"video C")
original("Undated/DJI_20700411111654_0003_D.JPG", b"photo")  # never described: keeps its name
log.close()
sidecar(A, "2026-10-28T15:23:35", 'Father & Toddler: "Rainbow" walk?')
sidecar(B, "2026-10-28T15:26:42", "Howe Sound shoreline " + "and rainbow " * 10)
sidecar(C, None, "Toddler waves at the camera")

# Back up two days' worth, then add one file that isn't backed up yet.
assert backup.run(cfg) == 0
(LIB / f"2026/2026-10-28/{B}.LRF").write_bytes(b"preview B, not backed up yet")
before_cloud = files(DRIVE)

print("\n===== dry run")
assert rename.run(cfg, dry_run=True) == 0
assert files(DRIVE) == before_cloud and f"2026/2026-10-28/{A}.MP4" in files(LIB)

print("\n===== rename")
assert rename.run(cfg) == 0
new_a = f"15.23 Father & Toddler Rainbow walk - {A}"
long_title = names.descriptive_stem(B, "2026-10-28T15:26:42", "Howe Sound shoreline " + "and rainbow " * 10)
assert len(long_title) < 100 and long_title.startswith("15.26 Howe Sound shoreline and rainbow") and long_title.endswith(B)
expected_local = {
    f"2026/2026-10-28/{new_a}.MP4", f"2026/2026-10-28/{new_a}.LRF",
    f"2026/2026-10-28/thumbs/{new_a}.THM", f"2026/2026-10-28/thumbs/{new_a}.SCR",
    f"2026/2026-10-28/{long_title}.MP4", f"2026/2026-10-28/{long_title}.LRF",
    f"Undated/Toddler waves at the camera - {C}.MP4", "Undated/DJI_20700411111654_0003_D.JPG",
}
assert files(LIB) == expected_local, files(LIB) ^ expected_local
assert files(DRIVE) == expected_local - {f"2026/2026-10-28/{long_title}.LRF"}, "cloud copies renamed in place"
assert (LIB / f"2026/2026-10-28/{new_a}.MP4").read_bytes() == b"video A"
assert not os.access(LIB / f"2026/2026-10-28/{new_a}.MP4", os.W_OK), "still read-only"
db = sqlite3.connect(cfg.pipeline_dir / "imports.db")
assert db.execute("SELECT library_path FROM imported_files WHERE source_name = ?", (f"{A}.MP4",)).fetchone()[0] \
    == f"2026/2026-10-28/{new_a}.MP4"
db.close()

print("\n===== the rest of the pipeline still knows the clips")
assert {c.stem for c in describe.find_clips(cfg)} == {A, B, C}, "renamed clips would be described again"
assert catalog.search(cfg, "toddler")[0]["original"].endswith(f"{new_a}.MP4")
assert backup.run(cfg) == 0, "backup after rename"
assert files(DRIVE) == expected_local, "backup should only add the one new file, no duplicates"
assert rename.run(cfg) == 0  # nothing left to do

print("\n===== a clash is skipped, not overwritten")
(LIB / "Undated" / f"{C}.MP4").write_bytes(b"someone else's file")
assert rename.run(cfg, camera_names=True, day="Undated") == 1
assert (LIB / "Undated" / f"{C}.MP4").read_bytes() == b"someone else's file"
(LIB / "Undated" / f"{C}.MP4").unlink()

print("\n===== undo: camera names back")
assert rename.run(cfg, camera_names=True) == 0
assert f"2026/2026-10-28/{A}.MP4" in files(LIB) and f"2026/2026-10-28/thumbs/{A}.SCR" in files(LIB)
assert files(DRIVE) == files(LIB), "backup follows the undo too"
assert backup.run(cfg) == 0

shutil.rmtree(HERE, onexc=on_error)
print("\nALL CHECKS PASSED")
